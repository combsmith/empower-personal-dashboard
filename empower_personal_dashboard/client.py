"""
client.py — Client for Empower Personal Dashboard (formerly Personal Capital) API.

Default API:   https://pc-api.empower-retirement.com
Legacy API:    https://home.personalcapital.com (retired; kept for old sessions)
Unified Auth:  https://ira.empower-retirement.com
"""

import json
import logging
import os
import re
import secrets
import shlex
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union
from urllib.parse import parse_qs, urlsplit

import requests

from ._safe_io import PinnedDir, is_link_like_path
from .exceptions import (
    EmpowerError,
    LoginFailedException,
    ReconstructionWindowError,
    RequireTwoFactorException,
    SessionExpiredError,
)
from .models import (
    DashboardBalances,
    DashboardHistories,
    DashboardHoldings,
    DashboardTransactions,
)
from .sanitizers import clean_api_text

LEGACY_BASE_URL = "https://home.personalcapital.com"
MIGRATED_BASE_URL = "https://pc-api.empower-retirement.com"
DEFAULT_BASE_URL = MIGRATED_BASE_URL
UNIFIED_AUTH_BASE_URL = "https://ira.empower-retirement.com"
# Origins a saved session file or cURL import may restore. Both the legacy and
# unified Empower hosts remain allowed so old session files still load (#138, #211).
_SESSION_RESTORABLE_BASE_URLS = frozenset({LEGACY_BASE_URL, MIGRATED_BASE_URL})
_TRUSTED_TOKEN_HOSTS = frozenset({"pc-api.empower-retirement.com", "home.personalcapital.com"})
# Device-recognition cookies that /page/login/goHome may emit as empty values.
_PRESERVED_AUTH_COOKIES = frozenset(
    {"REMEMBER_ME_COOKIE", "PMData", "PM-INDID-TOKEN", "PM-PLAN-TOKEN", "PM-ACCU-TOKEN"}
)
DEFAULT_SESSION_FILE = Path.home() / ".empower_personal_dashboard_session.json"
CSRF_REGEX = re.compile(r"window\.csrf\s*=\s*['\"]([^'\"]+)['\"]")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
}

# Values that mean "off" for a boolean environment variable. Without this, any
# non-empty string (including "0" / "false") would be truthy, so EMPOWER_DEBUG=0
# would silently enable debug logging and expose sensitive auth details.
_FALSY_ENV_VALUES = frozenset({"", "0", "false", "no", "off", "none"})

# Synthetic account names shared by the offline mock generators.
_MOCK_401K_ACCOUNT_NAME = "Horizon 401(k) Retirement Plan"
_MOCK_IRA_ACCOUNT_NAME = "Pinnacle Traditional IRA"


def _env_flag(value: Optional[str]) -> bool:
    """Interpret an environment-variable string as a boolean.

    Unset, empty, and common falsy spellings ("0", "false", "no", "off",
    "none", case-insensitive) are False; every other value is True.
    """
    if value is None:
        return False
    return value.strip().lower() not in _FALSY_ENV_VALUES


def _safe_fs_path(filepath: Union[str, Path], *, description: str, action: str = "write to") -> Path:
    """Resolve and validate a user-supplied filesystem path before any read or write.

    Guards against path traversal from untrusted (e.g. CLI- or LLM-supplied)
    arguments: rejects embedded NUL bytes and refuses to follow a symlink at the
    target or anywhere in its parent chain, either of which could redirect the
    write outside the intended location. Returns the resolved absolute path.
    Mirrors the ``_safe_output_path``/``_prepare_ledger_path`` guards used in
    ``cli.py`` and ``beancount.py``.
    """
    raw = str(filepath)
    if "\x00" in raw:
        raise ValueError(f"{description} must not contain NUL bytes.")
    expanded = Path(filepath).expanduser()
    # Inspect the user-supplied location for a symlink (or Windows junction,
    # which ``is_symlink()`` misses) *before* resolving it: ``Path.resolve()``
    # follows both, so a post-resolve check never sees one.
    if is_link_like_path(expanded):
        raise ValueError(f"Refusing to {action} symlinked {description}: {expanded}")
    # A link anywhere in the parent chain can redirect the write just as a
    # linked leaf can; reject every linked parent before resolving.
    for parent in expanded.parents:
        if is_link_like_path(parent):
            raise ValueError(f"Refusing to {action} {description} inside symlinked directory: {expanded}")
    return expanded.resolve()


class _PrivateFileHandler(logging.FileHandler):
    """``FileHandler`` that creates its log owner-only (0600) and never follows a symlink.

    The detailed log receives (sanitized) API response bodies, so it must not be
    created group/world-readable under a permissive umask (#134), and a log left
    readable by an older version is tightened to owner-only when opened.
    """

    def _open(self):  # type: ignore[override]
        # Pin the parent directory, creating missing components one at a time
        # relative to their already-pinned parent, and open the log relative to
        # it, so with descriptor-relative operations an ancestor swapped for a
        # symlink after validation can redirect neither the file nor the
        # directories created for it (#167). The pathname fallback (no dir_fd)
        # detects a change between operations but keeps a window inside each.
        log_path = Path(self.baseFilename)
        with PinnedDir(log_path.parent, create=True) as log_dir:
            fd = log_dir.open_private_append(log_path.name)
        try:
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        except BaseException:
            os.close(fd)
            raise


def _clean_history_balances(raw_balances: Any) -> Dict[str, float]:
    """Sanitize a raw per-account balances map, dropping textual annotation siblings."""
    clean_balances: Dict[str, float] = {}
    if isinstance(raw_balances, dict):
        for k, v in raw_balances.items():
            if not str(k).endswith("Annotation") and isinstance(v, (int, float)):
                clean_balances[clean_api_text(k)] = float(v)
    return clean_balances


def _normalize_history_entry(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize a single raw history entry into the dashboard payload shape.

    Returns the normalized dict, or None if the entry should be skipped
    (i.e. its sanitized date is empty).
    """
    # Textual history fields may carry upstream mojibake; sanitize the
    # date and account-balance keys before they enter the payload.
    date_str = clean_api_text(entry.get("date"))
    if not date_str:
        return None

    total_assets = entry.get("totalAssets")
    if total_assets is None:
        total_assets = entry.get("aggregateBalance")

    clean_balances = _clean_history_balances(entry.get("balances", {}))

    if total_assets is None and clean_balances:
        # Sum only positive balances: negative entries are liability
        # accounts, and including them would yield net worth rather than
        # total assets (and double-count liabilities in net_worth below).
        total_assets = sum(v for v in clean_balances.values() if v > 0)

    total_assets_val = float(total_assets or 0.0)
    total_liab_val = abs(float(entry.get("totalLiabilities") or 0.0))
    if entry.get("totalLiabilities") is None and clean_balances:
        total_liab_val = sum(-v for v in clean_balances.values() if v < 0)
    net_worth_val = (
        float(entry.get("netWorth"))
        if entry.get("netWorth") is not None
        else (total_assets_val - total_liab_val)
    )

    return {
        "date": date_str,
        "net_worth": net_worth_val,
        "total_assets": total_assets_val,
        "total_liabilities": total_liab_val,
        "balances": clean_balances,
    }


class EmpowerDashboardClient:
    """Client for interacting with Empower Personal Dashboard API."""

    def __init__(
        self,
        session_file: Optional[Union[str, Path]] = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: int = 90,
        mock_mode: bool = False,
        debug: bool = False,
        log_file: Optional[Union[str, Path]] = None,
        password_provider: Optional[Callable[[], Optional[str]]] = None,
        username: Optional[str] = None,
    ):
        # `.expanduser()` so a `~`-prefixed EMPOWER_SESSION_FILE resolves to the
        # home directory rather than a literal "~" folder in the CWD.
        self.session_file = Path(session_file or os.environ.get("EMPOWER_SESSION_FILE", DEFAULT_SESSION_FILE)).expanduser()
        self.base_url = base_url.rstrip("/")
        self.api_endpoint = f"{self.base_url}/api"
        self.timeout = timeout_seconds
        self.mock_mode = mock_mode
        self.debug = debug or _env_flag(os.environ.get("EMPOWER_DEBUG"))
        self.log_file = Path(log_file) if log_file else None
        self.password_provider = password_provider
        self._local = threading.local()
        self._reauth_lock = threading.Lock()
        self._reauth_count: int = 0
        self.session = requests.Session()
        self.csrf: str = ""
        self.device_fingerprint: str = ""
        self._auth_flow: str = "legacy"
        self._multiauth_authenticated: bool = False
        self._empower_accu: str = "MYERIRA"
        self.username: Optional[str] = (
            clean_api_text(username)
            if username
            else clean_api_text(os.environ.get("EMPOWER_USERNAME") or os.environ.get("PERSONAL_CAPITAL_EMAIL") or "") or None
        )
        self.available_challenge_methods: List[Dict[str, Any]] = []

        # Configure logger
        self.logger = logging.getLogger("EmpowerDashboardClient")
        self._setup_logging()

        # Auto-load session if exists and not explicitly in mock mode
        if not self.mock_mode and self.session_file.exists():
            try:
                self.load_session(self.session_file)
            except Exception as e:
                self._log_debug(f"Failed to auto-load session from {self.session_file}: {e}")

    @property
    def _reauthenticating(self) -> bool:
        return bool(getattr(self._local, "reauthenticating", False))

    @_reauthenticating.setter
    def _reauthenticating(self, val: bool) -> None:
        self._local.reauthenticating = val

    def _setup_logging(self) -> None:
        """Configure debug logging handlers."""
        if not self.logger.handlers:
            # Validate the (possibly CLI/LLM-supplied) log path *before* registering
            # any handlers. If validation fails it raises here, leaving the
            # process-wide logger untouched so a later client with a valid
            # `log_file` can still configure it (handlers stay empty). Otherwise a
            # rejected path would leave the console handler attached and the guard
            # above would skip setup for every subsequent client.
            log_path = None
            if self.log_file:
                log_path = _safe_fs_path(self.log_file, description="log file path")

            formatter = logging.Formatter("[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

            # Open the log file before attaching anything: the pinned
            # O_NOFOLLOW open (which also creates missing parent directories)
            # can still fail, e.g. on a symlink planted after the check above,
            # and that must leave the logger untouched for the same reason.
            file_handler = None
            if log_path is not None:
                file_handler = _PrivateFileHandler(log_path, mode="a", encoding="utf-8")
                file_handler.setLevel(logging.DEBUG)
                file_handler.setFormatter(formatter)

            self.logger.setLevel(logging.DEBUG if self.debug else logging.INFO)

            console_handler = logging.StreamHandler(sys.stderr)
            console_handler.setLevel(logging.DEBUG if self.debug else logging.WARNING)
            console_handler.setFormatter(formatter)
            self.logger.addHandler(console_handler)

            if file_handler is not None:
                self.logger.addHandler(file_handler)

    def _log_debug(self, msg: str) -> None:
        if self.debug or self.log_file:
            self.logger.debug(msg)

    def _sanitize_payload(self, data: Any) -> Any:
        """Sanitize secrets from payload before logging."""
        if isinstance(data, dict):
            sanitized = {}
            for k, v in data.items():
                if k.lower() in (
                    "passwd",
                    "password",
                    "code",
                    "pin",
                    "token",
                    "idtoken",
                    "accesstoken",
                    "refreshtoken",
                    "samltoken",
                    "samlresponse",
                    "verificationcode",
                    "deliveryoption",
                    "deliverymask",
                    "originalvalue",
                    "secret",
                    "cvv",
                ):
                    sanitized[k] = "***REDACTED***"
                elif isinstance(v, (dict, list)):
                    sanitized[k] = self._sanitize_payload(v)
                else:
                    sanitized[k] = v
            return sanitized
        elif isinstance(data, list):
            return [self._sanitize_payload(i) for i in data]
        return data

    def _merge_bootstrap_cookies(self, scrape_cookies: Any) -> None:
        """Copy non-empty bootstrap cookies without clobbering saved device cookies."""
        existing_preserved: Set[Tuple[str, str, str]] = {
            (c.name, c.domain, c.path)
            for c in self.session.cookies
            if c.name in _PRESERVED_AUTH_COOKIES and c.value
        }
        for cookie in scrape_cookies:
            if not getattr(cookie, "value", ""):
                continue
            key = (cookie.name, cookie.domain, cookie.path)
            if key in existing_preserved:
                continue
            self.session.cookies.set_cookie(cookie)

    def _get_csrf_from_homepage(self, *, merge_cookies: bool = False) -> Optional[str]:
        """Fetch homepage and extract initial CSRF token from window.csrf.

        When ``self.session.cookies`` is populated, the request runs inside an
        isolated ``requests.Session`` so the landing page cannot clobber an active
        authenticated ``JSESSIONID`` (issue #53). Auth bootstrap callers pass
        ``merge_cookies=True`` so fresh non-empty bootstrap cookies (``JSESSIONID``,
        ``AWSALB``, ``__cflb``, ``__cf_bm``) stay bound to the scraped CSRF token
        without letting empty ``REMEMBER_ME_COOKIE=`` headers wipe saved device
        cookies (#243).
        """
        url = f"{self.base_url}/page/login/goHome" if "empower-retirement" in self.base_url else self.base_url
        self._log_debug(f"Fetching homepage CSRF from {url}...")
        try:
            scrape_cookies = None
            if self.session.cookies:
                with requests.Session() as scrape_session:
                    r = scrape_session.get(url, headers=DEFAULT_HEADERS, timeout=self.timeout)
                    if merge_cookies:
                        scrape_cookies = list(scrape_session.cookies)
            else:
                r = self.session.get(url, headers=DEFAULT_HEADERS, timeout=self.timeout)

            m = CSRF_REGEX.search(r.text)
            if m:
                if scrape_cookies is not None:
                    self._merge_bootstrap_cookies(scrape_cookies)
                token = m.group(1)
                self._log_debug(f"Scraped initial CSRF token from {self.base_url}: {token}")
                return token
        except Exception as e:
            self._log_debug(f"Failed to extract CSRF from {url}: {e}")
        return None

    def _post_headers(self, *, json_body: bool = False, csrf: Optional[str] = None) -> Dict[str, str]:
        """Build same-origin POST headers matching the active API base URL."""
        headers = DEFAULT_HEADERS.copy()
        headers["Origin"] = self.base_url
        headers["Referer"] = (
            f"{self.base_url}/page/login/goHome"
            if "empower-retirement" in self.base_url
            else f"{self.base_url}/"
        )
        if json_body:
            headers["Content-Type"] = "application/json"
        active_csrf = self.csrf if csrf is None else csrf
        if active_csrf:
            headers["X-CSRF"] = active_csrf
        return headers

    def _format_http_error(self, resp: requests.Response, endpoint_label: str = "") -> str:
        """Return a concise, sanitized summary for non-200 HTTP responses."""
        parts = [f"HTTP {resp.status_code}"]
        raw_headers = getattr(resp, "headers", None) or {}
        if not isinstance(raw_headers, dict):
            raw_headers = dict(raw_headers) if hasattr(raw_headers, "items") else {}
        location = raw_headers.get("Location") or raw_headers.get("location")
        if isinstance(location, str) and location.strip():
            parsed = urlsplit(location.strip())
            clean_host = parsed.netloc.rsplit("@", 1)[-1]
            clean_loc = f"{parsed.scheme}://{clean_host}{parsed.path}" if parsed.scheme else parsed.path
            parts.append(f"location={clean_api_text(clean_loc)[:120]}")
        content_type = raw_headers.get("Content-Type") or raw_headers.get("content-type")
        if isinstance(content_type, str) and content_type.strip():
            media_type = content_type.split(";", 1)[0].strip()
            if media_type:
                parts.append(f"content-type={clean_api_text(media_type)[:60]}")
        body_text = resp.text if isinstance(getattr(resp, "text", None), str) else ""
        lower_body = body_text[:2048].lower()
        if any(marker in lower_body for marker in ("attention required!", "just a moment...", "cf-browser-verification", "cloudflare")):
            parts.append("reason=Cloudflare/WAF challenge or block")
        else:
            reason = self._extract_json_error_summary(resp)
            if reason:
                parts.append(f"reason={reason}")
        if endpoint_label:
            parts.append(f"endpoint={endpoint_label}")
        return ", ".join(parts)

    @staticmethod
    def _extract_json_error_summary(resp: requests.Response) -> str:
        """Extract a short sanitized error code/message from a JSON error body."""
        try:
            data = resp.json()
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        err = data.get("error")
        if isinstance(err, dict):
            code = clean_api_text(str(err.get("code") or ""))[:40]
            msg = clean_api_text(str(err.get("message") or ""))[:80]
            if code and msg:
                return f"{code}: {msg}"
            return code or msg
        sp_header = data.get("spHeader")
        if isinstance(sp_header, dict):
            errors = sp_header.get("errors")
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                code = clean_api_text(str(errors[0].get("code") or ""))[:40]
                msg = clean_api_text(str(errors[0].get("message") or ""))[:80]
                if code and msg:
                    return f"{code}: {msg}"
                return code or msg
        return ""

    def post(self, endpoint: str, data: Optional[Dict[str, Any]] = None) -> requests.Response:
        """Execute raw HTTP POST against the API."""
        url = f"{self.api_endpoint}{endpoint}"
        payload = data or {}
        headers = self._post_headers()

        self._log_debug(f"HTTP POST {url}\n{json.dumps({'data': self._sanitize_payload(payload), 'headers': headers}, indent=2)}")

        resp = self.session.post(url, data=payload, headers=headers, timeout=self.timeout)

        try:
            json_preview = json.dumps(self._sanitize_payload(resp.json()), indent=2)
            self._log_debug(f"HTTP {resp.status_code} Response from {endpoint}\n{json_preview}")
        except Exception:
            self._log_debug(f"HTTP {resp.status_code} Non-JSON Response from {endpoint}: {resp.text[:300]}")

        return resp

    def _post_json(
        self,
        endpoint: str,
        payload: Dict[str, Any],
        *,
        csrf: Optional[str] = None,
    ) -> requests.Response:
        """Execute a JSON HTTP POST against the active API endpoint."""
        url = f"{self.api_endpoint}{endpoint}"
        headers = self._post_headers(json_body=True, csrf=csrf)
        self._log_debug(
            f"HTTP POST {url}\n{json.dumps({'json': self._sanitize_payload(payload), 'headers': headers}, indent=2)}"
        )
        resp = self.session.post(url, json=payload, headers=headers, timeout=self.timeout)
        try:
            json_preview = json.dumps(self._sanitize_payload(resp.json()), indent=2)
            self._log_debug(f"HTTP {resp.status_code} Response from {endpoint}\n{json_preview}")
        except Exception:
            self._log_debug(f"HTTP {resp.status_code} Non-JSON Response from {endpoint}: {resp.text[:300]}")
        return resp

    def fetch(self, endpoint: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Execute an authenticated API call and validate success response."""
        payload = {
            "lastServerChangeId": "-1",
            "csrf": self.csrf,
            "apiClient": "WEB",
        }
        if data:
            payload.update(data)

        resp = self.post(endpoint, payload)
        if resp.status_code in (401, 403):
            self._multiauth_authenticated = False
            err_label = "HTTP 401 Unauthorized" if resp.status_code == 401 else "HTTP 403"
            reauth_res = self._attempt_auto_reauth(endpoint, data, err_label, resp.status_code)
            if reauth_res is not None:
                return reauth_res
            msg = (
                f"HTTP 401 Unauthorized from {endpoint}"
                if resp.status_code == 401
                else f"HTTP 403 from {endpoint}"
            )
            raise SessionExpiredError(
                msg,
                status_code=resp.status_code,
                error_code=resp.status_code,
                response_body=resp.text,
            )

        if resp.status_code != 200:
            raise EmpowerError(
                f"HTTP {resp.status_code} error from {endpoint}",
                status_code=resp.status_code,
                response_body=resp.text,
            )

        try:
            res_json = resp.json()
        except Exception as e:
            raise EmpowerError(f"Failed to parse JSON response from {endpoint}: {e}", response_body=resp.text) from e

        sp_header = res_json.get("spHeader", {})
        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]

        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = "Unknown API error"
            err_code = None
            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    err_msg = first_err.get("message", err_msg)
                    err_code = first_err.get("code")

            if err_code in (201, 202, 203) or "session" in err_msg.lower():
                self._multiauth_authenticated = False
                reauth_res = self._attempt_auto_reauth(endpoint, data, err_msg, err_code)
                if reauth_res is not None:
                    return reauth_res
                raise SessionExpiredError(f"Session expired ({err_msg})", status_code=200, error_code=err_code)

            raise EmpowerError(f"API request failed: {err_msg}", status_code=200, error_code=err_code, response_body=resp.text)

        return res_json

    def _attempt_auto_reauth(
        self, endpoint: str, data: Optional[Dict[str, Any]], err_msg: str, err_code: Any
    ) -> Optional[Dict[str, Any]]:
        """Attempt automatic re-authentication when session expires."""
        if getattr(self._local, "reauthenticating", False) or self.password_provider is None:
            return None

        current_count = self._reauth_count
        with self._reauth_lock:
            if self._reauth_count == current_count:
                self._log_debug("Session expired during fetch; attempting automatic re-authentication...")
                try:
                    self.reauthenticate()
                    self._reauth_count += 1
                except RequireTwoFactorException:
                    raise
                except Exception as e:
                    self.logger.warning("Automatic re-authentication failed: %s", e)
                    status = err_code if err_code in (401, 403) else 200
                    raise SessionExpiredError(
                        f"Session expired ({err_msg}); automatic re-authentication failed: {e}",
                        status_code=status,
                        error_code=err_code,
                    ) from e

        self._local.reauthenticating = True
        try:
            return self.fetch(endpoint, data)
        finally:
            self._local.reauthenticating = False

    def _validate_login_response(self, res_json: Any, endpoint_name: str = "login endpoint") -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Validate and extract spHeader and spData from a login response.

        Returns a tuple of (spHeader, spData), raising LoginFailedException if validation fails.
        """
        if not isinstance(res_json, dict):
            raise LoginFailedException(f"Malformed response from {endpoint_name}: expected JSON object")
        sp_header = res_json.get("spHeader", {})
        if not isinstance(sp_header, dict):
            raise LoginFailedException(f"Malformed response from {endpoint_name}: expected spHeader object")
        sp_data = res_json.get("spData", {})
        if not isinstance(sp_data, dict):
            sp_data = {}
        return sp_header, sp_data

    def identify_user(self, username: str) -> Dict[str, Any]:
        """
        Identify user and determine device binding / authentication state.
        Automatically handles unified platform migration (Code 920).
        """
        self._multiauth_authenticated = False
        if self.mock_mode:
            self.username = username
            return {
                "spHeader": {
                    "success": True,
                    "authLevel": "USER_REMEMBERED",
                    "status": "ACTIVE",
                    "deviceName": "Empower CLI Client",
                    "username": username,
                },
                "spData": {
                    "allCredentials": [],
                },
            }

        initial_csrf = self._get_csrf_from_homepage(merge_cookies=True)
        if not initial_csrf:
            initial_csrf = "default-csrf-token"

        payload = {
            "username": username,
            "csrf": initial_csrf,
            "apiClient": "WEB",
            "bindDevice": "false",
            "skipLinkAccount": "false",
            "redirectTo": "",
            "skipFirstUse": "",
            "referrerId": "",
        }

        try:
            resp = self.post("/login/identifyUser", payload)
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach login endpoint: {e}") from e
        if resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach login endpoint ({self._format_http_error(resp, '/login/identifyUser')})",
                status_code=resp.status_code,
            )

        try:
            res_json = resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from login endpoint: {e}") from e
        sp_header, sp_data = self._validate_login_response(res_json, "login endpoint")

        # Handle Account Migration (Error Code 920)
        errors = sp_header.get("errors", [])
        if errors and isinstance(errors, list):
            for err in errors:
                if isinstance(err, dict) and (err.get("code") == 920 or "migrated" in err.get("message", "").lower()):
                    self._log_debug(f"Account migrated detected. Re-routing base endpoint to {MIGRATED_BASE_URL}...")
                    self.base_url = MIGRATED_BASE_URL
                    self.api_endpoint = f"{self.base_url}/api"
                    new_csrf = self._get_csrf_from_homepage(merge_cookies=True) or initial_csrf
                    payload["csrf"] = new_csrf
                    try:
                        resp = self.post("/login/identifyUser", payload)
                        res_json = resp.json()
                    except (requests.RequestException, ValueError) as e:
                        raise LoginFailedException(f"Failed to reach migrated login endpoint: {e}") from e
                    sp_header, sp_data = self._validate_login_response(res_json, "migrated login endpoint")
                    break

        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = "User identification failed"
            err_code = None
            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    err_msg = first_err.get("message", err_msg)
                    err_code = first_err.get("code")
            raise LoginFailedException(f"Login failed (code {err_code}): {err_msg}", error_code=err_code)

        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]

        raw_user = sp_header.get("username") or username
        self.username = clean_api_text(raw_user) if raw_user else None
        # Parse challenge options
        self.available_challenge_methods = sp_data.get("allCredentials", []) or sp_data.get("challengeMethods", [])
        return res_json

    def _ensure_device_fingerprint(self) -> str:
        """Return the stable per-install 32-hex device fingerprint, creating one if unset."""
        if not self.device_fingerprint:
            self.device_fingerprint = secrets.token_hex(16)
        return self.device_fingerprint

    @staticmethod
    def _resolve_redwood_token_endpoint(destination_url: Any) -> str:
        """Validate a MultiAuth destinationUrl without letting it redirect tokens off-host."""
        default_ep = "/credential/authenticateToken"
        if not isinstance(destination_url, str) or not destination_url.strip():
            return default_ep
        parsed = urlsplit(destination_url.strip())
        if parsed.scheme and parsed.scheme.lower() != "https":
            return default_ep
        if parsed.hostname and parsed.hostname.lower() not in _TRUSTED_TOKEN_HOSTS:
            return default_ep
        if parsed.path in ("/api/credential/authenticateToken", "/credential/authenticateToken"):
            return "/credential/authenticateToken"
        return default_ep

    def _fingerprint_payload(self) -> Dict[str, Any]:
        """Return standard MultiAuth device metadata fields for this install."""
        return {
            "deviceFingerPrint": self._ensure_device_fingerprint(),
            "userAgent": DEFAULT_HEADERS["User-Agent"],
            "language": "en-US",
            "hasLiedLanguages": False,
            "hasLiedResolution": False,
            "hasLiedOs": False,
            "hasLiedBrowser": False,
        }

    def _ira_headers(self, *, json_body: bool = False, referer_path: str = "/participant/") -> Dict[str, str]:
        """Build headers for unified Empower REST calls on ira.empower-retirement.com."""
        headers = DEFAULT_HEADERS.copy()
        headers["Origin"] = UNIFIED_AUTH_BASE_URL
        headers["Referer"] = f"{UNIFIED_AUTH_BASE_URL}{referer_path}"
        if json_body:
            headers["Content-Type"] = "application/json"
        for cookie in self.session.cookies:
            domain = (cookie.domain or "").lower()
            if "empower-retirement.com" not in domain or not cookie.value:
                continue
            if cookie.name == "X-CSRF-TOKEN":
                headers["X-CSRF-TOKEN"] = cookie.value
            elif cookie.name == "site_tok":
                headers["site_tok"] = cookie.value
        return headers

    def _exchange_epw_saml_for_pc_session(self, username: Optional[str] = None) -> Dict[str, Any]:
        """Exchange an authenticated ira.empower-retirement.com session for a pc-api session via SAML2."""
        epw_url = f"{UNIFIED_AUTH_BASE_URL}/participant-web-services/rest/home/getEPWToken"
        try:
            epw_resp = self.session.get(
                epw_url,
                headers=self._ira_headers(referer_path="/dashboard/"),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach EPW token endpoint: {e}") from e
        if epw_resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach EPW token endpoint ({self._format_http_error(epw_resp, '/participant-web-services/rest/home/getEPWToken')})",
                status_code=epw_resp.status_code,
            )
        try:
            epw_json = epw_resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from EPW token endpoint: {e}") from e
        epw_data = epw_json.get("data") if isinstance(epw_json, dict) and isinstance(epw_json.get("data"), dict) else {}
        saml_token = epw_data.get("samlToken") or (epw_json.get("samlToken") if isinstance(epw_json, dict) else None)
        if not isinstance(saml_token, str) or not saml_token.strip():
            raise LoginFailedException("EPW token endpoint did not return a samlToken.")

        post_origin = epw_data.get("postOriginUrl")
        if isinstance(post_origin, str) and post_origin.strip():
            candidate = post_origin.strip().rstrip("/")
            if candidate in _SESSION_RESTORABLE_BASE_URLS:
                self.base_url = candidate
                self.api_endpoint = f"{self.base_url}/api"

        saml_endpoint = "/empower/sso/saml2"
        saml_url = f"{self.api_endpoint}{saml_endpoint}"
        saml_payload = {
            "SAMLResponse": saml_token,
            "apiClient": "WEB",
            "lastServerChangeId": "-1",
        }
        saml_headers = self._post_headers(csrf="")
        self._log_debug(
            f"HTTP POST {saml_url}\n{json.dumps({'data': self._sanitize_payload(saml_payload), 'headers': saml_headers}, indent=2)}"
        )
        try:
            saml_resp = self.session.post(
                saml_url,
                data=saml_payload,
                headers=saml_headers,
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach SAML2 SSO endpoint: {e}") from e
        if saml_resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach SAML2 SSO endpoint ({self._format_http_error(saml_resp, saml_endpoint)})",
                status_code=saml_resp.status_code,
            )
        try:
            res_json = saml_resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from SAML2 SSO endpoint: {e}") from e
        sp_header, _ = self._validate_login_response(res_json, "SAML2 SSO endpoint")
        auth_level = sp_header.get("authLevel", "")
        new_csrf = sp_header.get("csrf")
        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = "SAML2 SSO exchange failed"
            err_code = None
            if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                err_msg = errors[0].get("message", err_msg)
                err_code = errors[0].get("code")
            self._multiauth_authenticated = False
            raise LoginFailedException(f"Authentication failed: {err_msg}", error_code=err_code)
        if auth_level != "SESSION_AUTHENTICATED" or not isinstance(new_csrf, str) or not new_csrf.strip():
            self._multiauth_authenticated = False
            raise LoginFailedException(
                f"Authentication failed: SAML2 SSO exchange did not establish an authenticated session (authLevel={auth_level!r})"
            )

        self.csrf = new_csrf
        raw_user = sp_header.get("username") or username or self.username
        self.username = clean_api_text(raw_user) if raw_user else None
        self._auth_flow = "multiauth_empower"
        self._multiauth_authenticated = True
        return res_json

    def _authenticate_multiauth_empower(
        self, auth_json: Dict[str, Any], fp_payload: Dict[str, Any], username: str
    ) -> Dict[str, Any]:
        """Authenticate an EMPOWER unified account on ira.empower-retirement.com and exchange SAML2."""
        ira_url = f"{UNIFIED_AUTH_BASE_URL}/participant-web-services/rest/nonauth/authenticateToken"
        self._empower_accu = str(auth_json.get("accuCode") or "MYERIRA")
        payload = dict(fp_payload)
        payload.update(
            {
                "idToken": auth_json["idToken"],
                "flowName": "mfa",
                "accu": self._empower_accu,
                "requestSrc": "empower_browser",
                "authProvider": "EMPOWER",
            }
        )
        try:
            resp = self.session.post(
                ira_url,
                json=payload,
                headers=self._ira_headers(json_body=True, referer_path="/participant/"),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach unified login endpoint: {e}") from e
        if resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach unified login endpoint ({self._format_http_error(resp, '/participant-web-services/rest/nonauth/authenticateToken')})",
                status_code=resp.status_code,
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from unified login endpoint: {e}") from e
        if not isinstance(data, dict):
            raise LoginFailedException("Malformed response from unified login endpoint: expected JSON object")
        if data.get("status") == "FAIL":
            reason = self._extract_json_error_summary(resp) or "Unified sign-in rejected"
            raise LoginFailedException(f"Authentication failed: {reason}")
        state = str(data.get("state") or "")
        if state in ("", "AUTHENTICATED", "FULLY_AUTHENTICATED"):
            return self._exchange_epw_saml_for_pc_session(username=username)
        if state == "ACTIVATION_CODE_INFO":
            self._auth_flow = "multiauth_empower"
            self.username = clean_api_text(username) if username else self.username
            raise RequireTwoFactorException("Two-factor authentication required for this device.")
        if state == "TOTP_CHECK_DEVICE":
            self._auth_flow = "multiauth_empower"
            self.username = clean_api_text(username) if username else self.username
            raise RequireTwoFactorException(
                "Empower unified login (authProvider=EMPOWER, state=TOTP_CHECK_DEVICE) requires interactive "
                "TOTP MFA in a browser. Sign in at https://www.empower.com/ and import the session with "
                "'empower --import-curl <file>'."
            )
        raise LoginFailedException(
            f"Unified Empower login (authProvider=EMPOWER) returned state={state!r} without a Personal Dashboard "
            "session; sign in in a browser and import the session with 'empower --import-curl <file>'."
        )

    def _request_empower_2fa_challenge(self, mode_upper: str) -> Dict[str, Any]:
        """Fetch MFA delivery options on ira.empower-retirement.com and dispatch an activation code."""
        options_url = f"{UNIFIED_AUTH_BASE_URL}/participant-web-services/rest/partialauth/mfa/deliveryOptions"
        try:
            opt_resp = self.session.get(
                options_url,
                params={"flowName": "mfa"},
                headers=self._ira_headers(referer_path="/participant/"),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise EmpowerError(f"Failed to fetch 2FA delivery options: {e}") from e
        if opt_resp.status_code != 200:
            raise EmpowerError(
                f"Failed to fetch 2FA delivery options ({self._format_http_error(opt_resp, '/participant-web-services/rest/partialauth/mfa/deliveryOptions')})",
                status_code=opt_resp.status_code,
            )
        try:
            opt_json = opt_resp.json()
        except ValueError as e:
            raise EmpowerError(f"Malformed 2FA delivery options response: {e}") from e
        delivery_set = opt_json.get("deliverySet") if isinstance(opt_json, dict) else None
        if not isinstance(delivery_set, list) or not delivery_set:
            raise EmpowerError("No 2FA delivery options returned by Empower.")

        preferred_prefixes = (
            ("sms",) if mode_upper == "SMS" else ("voice",) if mode_upper == "PHONE" else ("email",)
        )
        matched_option = ""
        channels: List[str] = []
        for entry in delivery_set:
            if not isinstance(entry, dict):
                continue
            raw_type = str(entry.get("deliveryType") or "")
            if not raw_type:
                continue
            prefix = raw_type.split(":", 1)[0].strip().lower()
            if prefix and prefix not in channels:
                channels.append(prefix)
            if not matched_option and prefix in preferred_prefixes:
                matched_option = raw_type
        if not matched_option and mode_upper == "PHONE":
            for entry in delivery_set:
                if isinstance(entry, dict):
                    raw_type = str(entry.get("deliveryType") or "")
                    if raw_type.lower().startswith("sms:"):
                        matched_option = raw_type
                        break
        if not matched_option:
            available = ", ".join(channels) if channels else "none"
            raise EmpowerError(
                f"2FA delivery mode {mode_upper} is not available for this account (available: {available})."
            )

        send_url = (
            f"{UNIFIED_AUTH_BASE_URL}/participant-web-services/rest/partialauth/mfa/createAndDeliverActivationCode"
        )
        send_payload = {
            "deliveryOption": matched_option,
            "accu": self._empower_accu or "MYERIRA",
        }
        self._log_debug(
            f"HTTP POST {send_url}\n{json.dumps({'json': self._sanitize_payload(send_payload)}, indent=2)}"
        )
        try:
            send_resp = self.session.post(
                send_url,
                json=send_payload,
                headers=self._ira_headers(json_body=True, referer_path="/participant/"),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise EmpowerError(f"Failed to send 2FA challenge: {e}") from e
        if send_resp.status_code != 200:
            raise EmpowerError(
                f"2FA challenge error ({self._format_http_error(send_resp, '/participant-web-services/rest/partialauth/mfa/createAndDeliverActivationCode')})",
                status_code=send_resp.status_code,
            )
        try:
            send_json = send_resp.json()
        except ValueError:
            send_json = {}
        if isinstance(send_json, dict) and send_json.get("status") == "FAIL":
            reason = self._extract_json_error_summary(send_resp) or "Failed to deliver 2FA code"
            raise EmpowerError(f"2FA challenge error: {reason}")
        return {"spHeader": {"success": True, "csrf": self.csrf}}

    def _submit_empower_2fa_code(self, code: str) -> Dict[str, Any]:
        """Verify an EMPOWER MFA activation code with rememberDevice=True and exchange SAML2."""
        verify_url = f"{UNIFIED_AUTH_BASE_URL}/participant-web-services/rest/partialauth/mfa/verifycode"
        payload = dict(self._fingerprint_payload())
        payload.update(
            {
                "verificationCode": code.strip(),
                "rememberDevice": True,
                "flowName": "mfa",
            }
        )
        self._log_debug(
            f"HTTP POST {verify_url}\n{json.dumps({'json': self._sanitize_payload(payload)}, indent=2)}"
        )
        try:
            verify_resp = self.session.post(
                verify_url,
                json=payload,
                headers=self._ira_headers(json_body=True, referer_path="/participant/"),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to verify 2FA code: {e}") from e
        if verify_resp.status_code != 200:
            raise LoginFailedException(
                f"2FA verification failed ({self._format_http_error(verify_resp, '/participant-web-services/rest/partialauth/mfa/verifycode')})",
                status_code=verify_resp.status_code,
            )
        try:
            verify_json = verify_resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from 2FA verification endpoint: {e}") from e
        if not isinstance(verify_json, dict):
            raise LoginFailedException("Malformed response from 2FA verification endpoint: expected JSON object")
        if verify_json.get("status") == "FAIL" or verify_json.get("errors") is True:
            reason = self._extract_json_error_summary(verify_resp) or "Invalid verification code"
            raise LoginFailedException(f"2FA verification failed: {reason}")
        return self._exchange_epw_saml_for_pc_session(username=self.username)

    def _authenticate_multiauth(self, username: str, password: str) -> Dict[str, Any]:
        """Authenticate via Empower's current MultiAuth endpoint (/api/auth/multiauth/noauth/authenticate)."""
        self._multiauth_authenticated = False
        bootstrap_csrf = self._get_csrf_from_homepage(merge_cookies=True) or ""
        fp_payload = self._fingerprint_payload()
        auth_payload = dict(fp_payload)
        auth_payload.update(
            {
                "userName": username,
                "password": password,
                "flowName": "mfa",
                "accu": "MYERIRA",
                "requestSrc": "empower_browser",
            }
        )
        try:
            auth_resp = self._post_json(
                "/auth/multiauth/noauth/authenticate",
                auth_payload,
                csrf=bootstrap_csrf,
            )
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach login endpoint: {e}") from e

        if auth_resp.status_code == 401:
            reason = self._extract_json_error_summary(auth_resp) or "Invalid credentials"
            raise LoginFailedException(f"Authentication failed: {reason}", status_code=401)
        if auth_resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach login endpoint ({self._format_http_error(auth_resp, '/auth/multiauth/noauth/authenticate')})",
                status_code=auth_resp.status_code,
            )

        try:
            auth_json = auth_resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from login endpoint: {e}") from e
        if not isinstance(auth_json, dict) or auth_json.get("success") is not True or not isinstance(auth_json.get("idToken"), str) or not auth_json["idToken"]:
            reason = self._extract_json_error_summary(auth_resp) or "MultiAuth sign-in rejected"
            raise LoginFailedException(f"Authentication failed: {reason}")

        auth_provider = str(auth_json.get("authProvider") or "").upper()
        if auth_provider == "EMPOWER":
            return self._authenticate_multiauth_empower(auth_json, fp_payload, username)

        token_endpoint = self._resolve_redwood_token_endpoint(auth_json.get("destinationUrl"))
        try:
            tok_resp = self.post(token_endpoint, {"idToken": auth_json["idToken"], "apiClient": "WEB"})
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach token exchange endpoint: {e}") from e
        if tok_resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach token exchange endpoint ({self._format_http_error(tok_resp, token_endpoint)})",
                status_code=tok_resp.status_code,
            )
        try:
            res_json = tok_resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from token exchange endpoint: {e}") from e
        sp_header, sp_data = self._validate_login_response(res_json, "token exchange endpoint")

        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]
        raw_user = sp_header.get("username") or username
        self.username = clean_api_text(raw_user) if raw_user else None

        auth_level = sp_header.get("authLevel", "")
        if sp_header.get("success", False) and auth_level == "SESSION_AUTHENTICATED":
            self._auth_flow = "multiauth"
            self._multiauth_authenticated = True
            return res_json

        errors = sp_header.get("errors", [])
        auth_required = isinstance(errors, list) and any(
            isinstance(err, dict)
            and (err.get("code") == 200 or "authorization required" in str(err.get("message", "")).lower())
            for err in errors
        )
        if self.csrf and (auth_required or (sp_header.get("success", False) and auth_level not in ("", "NONE"))):
            self._auth_flow = "multiauth"
            self.available_challenge_methods = sp_data.get("allCredentials", []) or sp_data.get("challengeMethods", [])
            raise RequireTwoFactorException(
                "Two-factor authentication required for this device.",
                available_methods=self.available_challenge_methods,
            )

        err_msg = "Token exchange failed"
        err_code = None
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            err_msg = errors[0].get("message", err_msg)
            err_code = errors[0].get("code")
        raise LoginFailedException(f"Authentication failed: {err_msg}", error_code=err_code)

    def login(self, username: str, password: Optional[str] = None, *, auth_flow: str = "auto") -> Dict[str, Any]:
        """
        Authenticate user with username and password, or initiate 2FA.
        Uses Empower's MultiAuth endpoint on ``pc-api.empower-retirement.com`` when
        a password is provided, and falls back to the legacy ``identifyUser`` path
        for passwordless probes, legacy hosts, or ``auth_flow="legacy"``.
        """
        use_multiauth = (
            not self.mock_mode
            and bool(password)
            and (auth_flow == "multiauth" or (auth_flow == "auto" and self.base_url.rstrip("/") == MIGRATED_BASE_URL))
        )
        if use_multiauth:
            return self._authenticate_multiauth(username, password or "")

        res_json = self.identify_user(username)
        sp_header = res_json.get("spHeader", {})
        auth_level = sp_header.get("authLevel", "")

        if auth_level in ("MFA_REQUIRED", "USER_IDENTIFIED", "NONE", ""):
            raise RequireTwoFactorException(
                "Two-factor authentication required for this device.",
                available_methods=self.available_challenge_methods,
            )

        if password:
            return self.authenticate_password(password)

        return res_json

    def request_2fa_challenge(self, mode: str = "SMS") -> Dict[str, Any]:
        """Request 2FA code via SMS or Email."""
        mode_upper = mode.upper()
        if mode_upper not in ("SMS", "PHONE", "EMAIL"):
            raise ValueError(f"Unsupported 2FA mode: {mode}. Must be 'SMS', 'PHONE', or 'EMAIL'.")
        if self.mock_mode:
            return {"spHeader": {"success": True, "csrf": "mock-csrf-challenge"}}

        if self._auth_flow == "multiauth_empower":
            return self._request_empower_2fa_challenge(mode_upper)

        is_multiauth = self._auth_flow == "multiauth"
        if mode_upper in ("SMS", "PHONE"):
            endpoint = "/credential/challengeSmsFreemium" if is_multiauth else "/credential/challengeSms"
            challenge_type = "challengeSMS"
        else:
            endpoint = "/credential/challengeEmailFreemium" if is_multiauth else "/credential/challengeEmail"
            challenge_type = "challengeEmail"

        payload = {
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "challengeType": challenge_type,
            "apiClient": "WEB",
            "bindDevice": "false",
            "csrf": self.csrf,
        }

        resp = self.post(endpoint, payload)
        res_json = resp.json()
        sp_header = res_json.get("spHeader", {})

        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = f"Failed to send 2FA challenge via {mode}"
            err_code = None
            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    err_msg = first_err.get("message", err_msg)
                    err_code = first_err.get("code")
            raise EmpowerError(f"2FA challenge error: {err_msg}", error_code=err_code)

        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]

        return res_json

    def submit_2fa_code(self, code: str, mode: str = "SMS") -> Dict[str, Any]:
        """Submit 2FA verification code."""
        mode_upper = mode.upper()
        if mode_upper not in ("SMS", "PHONE", "EMAIL"):
            raise ValueError(f"Unsupported 2FA mode: {mode}. Must be 'SMS', 'PHONE', or 'EMAIL'.")
        if self.mock_mode:
            self.csrf = "mock-csrf-authed"
            return {"spHeader": {"success": True, "csrf": "mock-csrf-authed"}}

        if self._auth_flow == "multiauth_empower":
            return self._submit_empower_2fa_code(code)

        is_multiauth = self._auth_flow == "multiauth"
        if mode_upper in ("SMS", "PHONE"):
            endpoint = "/credential/authenticateSmsFreemium" if is_multiauth else "/credential/authenticateSms"
        else:
            endpoint = (
                "/credential/authenticateEmailByCodeFreemium"
                if is_multiauth
                else "/credential/authenticateEmailByCode"
            )

        payload = {
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "apiClient": "WEB",
            "bindDevice": "true" if is_multiauth else "false",
            "code": code.strip(),
            "csrf": self.csrf,
        }

        resp = self.post(endpoint, payload)
        res_json = resp.json()
        sp_header = res_json.get("spHeader", {})

        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = "Invalid verification code"
            err_code = None
            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    err_msg = first_err.get("message", err_msg)
                    err_code = first_err.get("code")
            raise LoginFailedException(f"2FA verification failed: {err_msg}", error_code=err_code)

        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]
        if is_multiauth:
            self._multiauth_authenticated = True

        return res_json

    def authenticate_password(self, password: str, device_name: str = "Empower CLI Client") -> Dict[str, Any]:
        """Submit account password and bind device for persistent sessions."""
        if (
            not self.mock_mode
            and self._multiauth_authenticated
            and self._auth_flow in ("multiauth", "multiauth_empower")
            and self.csrf
        ):
            return {
                "spHeader": {
                    "success": True,
                    "authLevel": "SESSION_AUTHENTICATED",
                    "status": "ACTIVE",
                    "deviceName": device_name,
                    "username": self.username or "",
                    "csrf": self.csrf,
                },
                "spData": {},
            }
        if self.mock_mode:
            self.csrf = "mock-csrf-token"
            return {
                "spHeader": {
                    "success": True,
                    "authLevel": "SESSION_AUTHENTICATED",
                    "status": "ACTIVE",
                    "deviceName": device_name,
                    "username": self.username or "user@example.com",
                    "csrf": "mock-csrf-token",
                },
                "spData": {},
            }

        payload = {
            "bindDevice": "true",
            "deviceName": device_name,
            "redirectTo": "",
            "skipFirstUse": "",
            "skipLinkAccount": "false",
            "referrerId": "",
            "passwd": password,
            "apiClient": "WEB",
            "csrf": self.csrf,
        }

        try:
            resp = self.post("/credential/authenticatePassword", payload)
        except requests.RequestException as e:
            raise LoginFailedException(f"Failed to reach login endpoint: {e}") from e
        if resp.status_code != 200:
            raise LoginFailedException(
                f"Failed to reach login endpoint ({self._format_http_error(resp, '/credential/authenticatePassword')})",
                status_code=resp.status_code,
            )

        try:
            res_json = resp.json()
        except ValueError as e:
            raise LoginFailedException(f"Malformed response from authentication endpoint: {e}") from e
        sp_header, _ = self._validate_login_response(res_json, "authentication endpoint")

        if not sp_header.get("success", False):
            errors = sp_header.get("errors", [])
            err_msg = "Password authentication failed"
            err_code = None
            if errors and isinstance(errors, list) and len(errors) > 0:
                first_err = errors[0]
                if isinstance(first_err, dict):
                    err_msg = first_err.get("message", err_msg)
                    err_code = first_err.get("code")
            raise LoginFailedException(f"Authentication failed: {err_msg}", error_code=err_code)

        if sp_header.get("csrf"):
            self.csrf = sp_header["csrf"]
        if sp_header.get("username"):
            self.username = clean_api_text(sp_header["username"])

        return res_json

    def _resolve_reauth_password(self, password: Optional[str]) -> Optional[str]:
        if password:
            return password
        if self.password_provider:
            return self.password_provider()
        return None

    def reauthenticate(self, password: Optional[str] = None, username: Optional[str] = None, *, auth_flow: str = "auto") -> Dict[str, Any]:
        """Re-authenticate an existing session using password when device is remembered.

        Uses Empower's MultiAuth flow on ``pc-api.empower-retirement.com`` and keeps
        the legacy ``identifyUser`` flow for legacy hosts or ``auth_flow="legacy"``.
        """
        user = username or self.username or os.environ.get("EMPOWER_USERNAME") or os.environ.get("PERSONAL_CAPITAL_EMAIL")
        if not user:
            raise LoginFailedException("Cannot re-authenticate: username is not known.")
        self.username = clean_api_text(user)

        use_multiauth = (
            not self.mock_mode
            and (auth_flow == "multiauth" or (auth_flow == "auto" and self.base_url.rstrip("/") == MIGRATED_BASE_URL))
        )
        if use_multiauth:
            pw = self._resolve_reauth_password(password)
            if not pw:
                # Preserve legacy behavior: probe whether the current session is still valid
                # before demanding a password when none is configured.
                if self.csrf:
                    try:
                        probe = self.post(
                            "/login/querySession",
                            {"lastServerChangeId": "-1", "csrf": self.csrf, "apiClient": "WEB"},
                        )
                        if probe.status_code == 200:
                            probe_json = probe.json()
                            probe_header, _ = self._validate_login_response(probe_json, "session probe endpoint")
                            if probe_header.get("success") and probe_header.get("authLevel") == "SESSION_AUTHENTICATED":
                                if probe_header.get("csrf"):
                                    self.csrf = probe_header["csrf"]
                                self.save_session(self.session_file)
                                return probe_json
                    except (requests.RequestException, ValueError, LoginFailedException):
                        pass
                raise LoginFailedException("Password required for re-authentication.")
            auth_res = self._authenticate_multiauth(self.username, pw)
            self.save_session(self.session_file)
            return auth_res

        ident_res = self.identify_user(username=self.username)
        sp_header, _ = self._validate_login_response(ident_res, "user identification endpoint")
        auth_level = sp_header.get("authLevel", "")

        if auth_level == "SESSION_AUTHENTICATED":
            self._log_debug("Session is already authenticated.")
            if not self.mock_mode:
                self.save_session(self.session_file)
            return ident_res

        if auth_level in ("MFA_REQUIRED", "USER_IDENTIFIED", "NONE", ""):
            raise RequireTwoFactorException(
                f"Two-factor authentication (2FA) is required (authLevel: {auth_level}). "
                "Interactive login is required: run 'empower --login'."
            )

        pw = self._resolve_reauth_password(password)
        if not pw:
            raise LoginFailedException(f"Password required for {auth_level} re-authentication.")

        auth_res = self.authenticate_password(password=pw)
        if not self.mock_mode:
            self.save_session(self.session_file)
        return auth_res

    @staticmethod
    def _parse_curl_tokens(curl_text: str) -> Tuple[List[str], List[str], List[str], List[str]]:
        """Extract URLs, cookie headers, X-CSRF headers, and body payloads from a cURL snippet."""
        normalized = curl_text.replace("\\\r\n", " ").replace("\\\n", " ").strip()
        try:
            tokens = shlex.split(normalized, posix=True)
        except ValueError as e:
            raise LoginFailedException(f"Could not parse cURL snippet: {e}") from e
        urls: List[str] = []
        cookie_strings: List[str] = []
        csrf_candidates: List[str] = []
        bodies: List[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok == "curl":
                i += 1
                continue
            if tok in ("-b", "--cookie") and i + 1 < len(tokens):
                cookie_strings.append(tokens[i + 1])
                i += 2
                continue
            if tok in ("-H", "--header") and i + 1 < len(tokens):
                hdr = tokens[i + 1]
                if ":" in hdr:
                    hname, hval = hdr.split(":", 1)
                    hname_low = hname.strip().lower()
                    if hname_low == "cookie":
                        cookie_strings.append(hval.strip())
                    elif hname_low == "x-csrf" and hval.strip():
                        csrf_candidates.append(hval.strip())
                i += 2
                continue
            if tok in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form") and i + 1 < len(tokens):
                bodies.append(tokens[i + 1])
                i += 2
                continue
            if tok in ("-X", "--request", "-A", "--user-agent", "-e", "--referer", "-o", "--output", "-m", "--max-time", "--connect-timeout") and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith(("http://", "https://")):
                urls.append(tok)
            i += 1
        return urls, cookie_strings, csrf_candidates, bodies

    @staticmethod
    def _extract_csrf_from_curl_bodies(bodies: List[str]) -> str:
        """Pull csrf value from form-urlencoded, JSON, or multipart -F/--data-binary cURL bodies."""
        for body in bodies:
            stripped = body.strip()
            # Chrome Copy-as-cURL (bash) emits ANSI-C $'...\r\n...' literals; normalize
            # literal \r\n escapes so multipart name="csrf" fields parse cleanly.
            if stripped.startswith("$"):
                stripped = stripped[1:]
            stripped = stripped.replace("\\r\\n", "\n").replace("\\n", "\n").strip()
            if stripped.startswith("{"):
                try:
                    parsed_json = json.loads(stripped)
                    if isinstance(parsed_json, dict) and isinstance(parsed_json.get("csrf"), str) and parsed_json["csrf"].strip():
                        return parsed_json["csrf"].strip()
                except ValueError:
                    pass
            if "csrf" in stripped:
                qs = parse_qs(stripped, keep_blank_values=False)
                vals = qs.get("csrf")
                if vals and vals[0].strip():
                    return vals[0].strip()
                m = re.search(r'(?:name=["\']csrf["\'][\r\n\s]+|^\s*csrf=)([A-Za-z0-9-]+)', stripped, re.MULTILINE)
                if m:
                    return m.group(1)
        return ""

    def import_session_from_curl(self, curl_text: str) -> Dict[str, Any]:
        """Import cookies and CSRF token from a browser DevTools Copy-as-cURL snippet.

        Only trusted Empower origins in ``_SESSION_RESTORABLE_BASE_URLS`` are accepted,
        and secret cookie/token values are never echoed in error messages.
        """
        urls, cookie_strings, csrf_candidates, bodies = self._parse_curl_tokens(curl_text)
        matched_base = ""
        for raw_url in urls:
            parsed = urlsplit(raw_url)
            origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
            if origin in _SESSION_RESTORABLE_BASE_URLS:
                matched_base = origin
                break
        if not matched_base:
            raise LoginFailedException(
                "cURL snippet does not target a trusted Empower Personal Dashboard host."
            )

        parsed_cookies: List[Tuple[str, str]] = []
        for header_val in cookie_strings:
            for item in header_val.split(";"):
                if "=" not in item:
                    continue
                name, value = item.split("=", 1)
                clean_name = name.strip()
                clean_val = value.strip()
                if clean_name and clean_val:
                    parsed_cookies.append((clean_name, clean_val))
        if not parsed_cookies:
            raise LoginFailedException("No cookies found in cURL snippet (-b / Cookie header).")

        csrf = csrf_candidates[0] if csrf_candidates else self._extract_csrf_from_curl_bodies(bodies)
        if not csrf:
            raise LoginFailedException("No CSRF token found in cURL snippet (X-CSRF header or csrf field).")

        host = urlsplit(matched_base).hostname or ""
        self.base_url = matched_base
        self.api_endpoint = f"{self.base_url}/api"
        self.csrf = csrf
        self._multiauth_authenticated = False
        self.session.cookies.clear()
        for name, value in parsed_cookies:
            self.session.cookies.set_cookie(
                requests.cookies.create_cookie(
                    name=name,
                    value=value,
                    domain=host,
                    path="/",
                    secure=True,
                )
            )
        return {"base_url": self.base_url, "cookie_count": len(parsed_cookies)}

    def save_session(self, filepath: Optional[Union[str, Path]] = None) -> Path:
        """
        Atomically save session cookies and CSRF token with private POSIX owner-only permissions (0600).
        """
        # Validate the (possibly CLI/LLM-supplied) session path before creating
        # directories or writing the file, to prevent path traversal.
        target_path = _safe_fs_path(filepath or self.session_file, description="session file path")

        session_data: Dict[str, Any] = {
            "version": 2,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "base_url": self.base_url,
            "csrf": self.csrf,
            "cookies": self._serialize_cookies(),
        }
        if self.device_fingerprint:
            session_data["device_fingerprint"] = self.device_fingerprint
        if self._auth_flow != "legacy":
            session_data["auth_flow"] = self._auth_flow
        if self.username:
            session_data["username"] = self.username

        # Pin the validated directory by fd (refusing symlinks in every
        # component) so a later ancestor rename cannot redirect the temp file or
        # the replace (#132). The temp file is 0600 before any data is written.
        with PinnedDir(target_path.parent, create=True) as session_dir:
            session_dir.write_atomic(
                target_path.name, lambda f: json.dump(session_data, f, indent=2), mode=0o600
            )

        self._log_debug(f"Saved session to {target_path} (base_url: {self.base_url}, csrf: {self.csrf[:8]}...)")
        return target_path

    def _serialize_cookies(self) -> List[Dict[str, Any]]:
        """Serialize the cookie jar preserving full per-cookie attributes.

        ``dict_from_cookiejar`` flattens the jar to ``{name: value}``, discarding
        domain/path/secure/expires and silently overwriting same-name cookies
        scoped to different domains or paths. Emitting one dict per cookie keeps
        every attribute so downstream edge filters and load balancers route and
        scope the cookies correctly after a reload.

        The complete record is preserved, not just ``HttpOnly``: the entire
        ``rest`` map (so sibling REST attributes such as ``SameSite`` survive)
        and the scope flags (``domain_specified`` et al.). ``create_cookie``
        derives those flags from the values, so a host-only cookie — whose
        ``domain`` is nonempty yet ``domain_specified`` is ``False`` — would
        otherwise come back domain-scoped and leak to matching subdomains.
        """
        serialized: List[Dict[str, Any]] = []
        for cookie in self.session.cookies:
            serialized.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": cookie.domain,
                    "domain_specified": bool(cookie.domain_specified),
                    "domain_initial_dot": bool(cookie.domain_initial_dot),
                    "path": cookie.path,
                    "path_specified": bool(cookie.path_specified),
                    "secure": bool(cookie.secure),
                    "expires": cookie.expires,
                    "port": cookie.port,
                    "port_specified": bool(cookie.port_specified),
                    "version": cookie.version,
                    "discard": bool(cookie.discard),
                    "rfc2109": bool(cookie.rfc2109),
                    # The full nonstandard-attribute map (HttpOnly, SameSite, …).
                    "rest": dict(cookie._rest),
                }
            )
        return serialized

    def _load_cookies(self, cookies: Any) -> None:
        """Rehydrate the session cookie jar from a serialized session file.

        The current format (version 2) stores cookies as a list of attribute
        dicts; each is recreated with its full domain/path/secure/expires scope,
        REST attributes, and scope flags. A legacy plain ``{name: value}`` dict
        falls back to ``update()`` so session files written before this change
        keep working.
        """
        if isinstance(cookies, list):
            for entry in cookies:
                if not isinstance(entry, dict) or "name" not in entry:
                    continue
                # Prefer the full REST map; fall back to the earlier
                # ``http_only``-only field so sessions written by prior builds
                # of this format still rehydrate HttpOnly correctly.
                rest = entry.get("rest")
                if not isinstance(rest, dict):
                    rest = {}
                    if entry.get("http_only"):
                        rest["HttpOnly"] = True
                cookie = requests.cookies.create_cookie(
                    name=entry["name"],
                    value=entry.get("value", ""),
                    domain=entry.get("domain", "") or "",
                    path=entry.get("path", "/") or "/",
                    secure=bool(entry.get("secure", False)),
                    expires=entry.get("expires"),
                    port=entry.get("port"),
                    version=entry.get("version", 0),
                    discard=bool(entry.get("discard", False)),
                    rfc2109=bool(entry.get("rfc2109", False)),
                    rest=dict(rest),
                )
                # ``create_cookie`` recomputes the scope flags from the values,
                # which flips a host-only cookie (nonempty domain, but
                # domain_specified False) to domain-scoped. Restore the
                # persisted flags so the cookie keeps its original scope and is
                # not sent to matching subdomains after a reload.
                if "domain_specified" in entry:
                    cookie.domain_specified = bool(entry["domain_specified"])
                if "domain_initial_dot" in entry:
                    cookie.domain_initial_dot = bool(entry["domain_initial_dot"])
                if "path_specified" in entry:
                    cookie.path_specified = bool(entry["path_specified"])
                if "port_specified" in entry:
                    cookie.port_specified = bool(entry["port_specified"])
                self.session.cookies.set_cookie(cookie)
        elif isinstance(cookies, dict):
            # Legacy flattened {name: value} format.
            self.session.cookies.update(cookies)

    def load_session(self, filepath: Optional[Union[str, Path]] = None) -> bool:
        """Load session cookies and CSRF token from saved file."""
        # The session file selects cookies and the auth origin, so refuse a
        # symlinked file or parent exactly as save_session does, and open it
        # with O_NOFOLLOW relative to the pinned directory (#138).
        try:
            target_path = _safe_fs_path(filepath or self.session_file, description="session file path", action="read")
        except ValueError as e:
            self.logger.warning("Ignoring session file: %s", e)
            return False
        if not target_path.exists():
            return False

        try:
            with PinnedDir(target_path.parent) as session_dir, session_dir.open_text(target_path.name) as f:
                data = json.load(f)

            self.csrf = data.get("csrf", "") if isinstance(data.get("csrf"), str) else ""
            self._multiauth_authenticated = False
            raw_fp = data.get("device_fingerprint")
            if isinstance(raw_fp, str) and raw_fp.strip():
                self.device_fingerprint = raw_fp.strip()
            raw_flow = data.get("auth_flow")
            if raw_flow in ("legacy", "multiauth", "multiauth_empower"):
                self._auth_flow = raw_flow
            raw_username = data.get("username")
            if isinstance(raw_username, str) and not self.username:
                self.username = clean_api_text(raw_username)
            stored_base_url = data.get("base_url")
            if stored_base_url and isinstance(stored_base_url, str):
                stored_base_url = stored_base_url.rstrip("/")
                if stored_base_url in _SESSION_RESTORABLE_BASE_URLS:
                    self.base_url = stored_base_url
                    self.api_endpoint = f"{self.base_url}/api"
                elif stored_base_url != self.base_url:
                    self.logger.warning(
                        "Ignoring unrecognized base_url in session file %s; keeping %s",
                        target_path,
                        self.base_url,
                    )

            self._load_cookies(data.get("cookies", {}))
            self._log_debug(f"Loaded session from {target_path} (base_url: {self.base_url}, csrf: {self.csrf[:8]}...)")
            return True
        except Exception as e:
            self._log_debug(f"Failed to load session from {target_path}: {e}")
            return False

    def fetch_balances(self) -> DashboardBalances:
        """Fetch all linked accounts, balances, and net worth totals."""
        if self.mock_mode:
            return self._generate_mock_balances()

        try:
            result = self.fetch("/newaccount/getAccounts")
        except (SessionExpiredError, FileNotFoundError):
            raise
        except Exception as e:
            raise EmpowerError(f"Failed to fetch accounts from dashboard: {e}") from e

        sp_data = result.get("spData", {})
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        net_worth = float(sp_data.get("networth") or sp_data.get("netWorth") or 0.0)
        total_cash = float(sp_data.get("cashAccountsTotal") or sp_data.get("totalCash") or 0.0)
        total_inv = float(sp_data.get("investmentAccountsTotal") or sp_data.get("totalInvestment") or 0.0)
        total_cc = float(sp_data.get("creditCardAccountsTotal") or sp_data.get("totalCreditCard") or 0.0)
        total_loan = float(sp_data.get("loanAccountsTotal") or sp_data.get("totalLoan") or 0.0)
        total_mort = float(sp_data.get("mortgageAccountsTotal") or sp_data.get("totalMortgage") or 0.0)
        total_other_assets = float(sp_data.get("otherAssetAccountsTotal") or sp_data.get("totalOtherAssets") or 0.0)
        total_other_liabilities = float(sp_data.get("otherLiabilitiesAccountsTotal") or sp_data.get("totalOtherLiabilities") or 0.0)

        raw_accounts = sp_data.get("accounts", [])
        normalized_accounts = []
        for acct in raw_accounts:
            normalized_accounts.append({
                "account_id": str(acct.get("accountId", "")),
                "account_name": clean_api_text(acct.get("name") or acct.get("accountName", "Account")),
                "firm_name": clean_api_text(acct.get("firmName", "Unknown Institution")),
                "account_type": acct.get("accountType", "OTHER"),
                "balance": float(acct.get("currentBalance") or acct.get("balance", 0.0)),
                "is_asset": acct.get("isAsset", True),
                "currency": acct.get("currency", "USD"),
                "last_refreshed": acct.get("lastRefreshed"),
                "user_account_id": acct.get("userAccountId"),
            })

        return DashboardBalances(
            as_of_date=today_str,
            net_worth=net_worth,
            total_cash=total_cash,
            total_investment=total_inv,
            total_card_liabilities=total_cc,
            total_loan=total_loan,
            total_mortgage=total_mort,
            total_other_assets=total_other_assets,
            total_other_liabilities=total_other_liabilities,
            accounts=normalized_accounts,
            mode="live",
        )

    def fetch_holdings(self) -> DashboardHoldings:
        """Fetch investment holdings and positions across linked brokerage/investment accounts."""
        if self.mock_mode:
            return self._generate_mock_holdings()

        try:
            result = self.fetch("/invest/getHoldings")
        except (SessionExpiredError, FileNotFoundError):
            raise
        except Exception as e:
            raise EmpowerError(f"Failed to fetch holdings from dashboard: {e}") from e

        sp_data = result.get("spData", {})
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        total_val = float(sp_data.get("holdingsTotalValue") or 0.0)

        raw_holdings = sp_data.get("holdings", [])
        normalized_holdings = []
        for h in raw_holdings:
            cost_basis = h.get("costBasis")
            cost_basis_val = float(cost_basis) if cost_basis is not None else None
            one_day_pct = h.get("oneDayPercentChange")
            one_day_pct_val = float(one_day_pct) if one_day_pct is not None else None
            one_day_val = h.get("oneDayValueChange")
            one_day_val_change = float(one_day_val) if one_day_val is not None else None
            holding_pct = h.get("holdingPercentage")
            holding_pct_val = float(holding_pct) if holding_pct is not None else None

            normalized_holdings.append({
                "user_account_id": h.get("userAccountId"),
                "account_name": clean_api_text(h.get("accountName")),
                "ticker": clean_api_text(h.get("ticker") or h.get("originalTicker") or ""),
                "cusip": clean_api_text(h.get("cusip") or h.get("originalCusip") or ""),
                "description": clean_api_text(h.get("description") or h.get("originalDescription") or h.get("external") or ""),
                "holding_type": clean_api_text(h.get("holdingType") or h.get("type") or "OTHER"),
                "quantity": float(h.get("quantity") or 0.0),
                "price": float(h.get("price") or 0.0),
                "value": float(h.get("value") or 0.0),
                "cost_basis": cost_basis_val,
                "holding_percentage": holding_pct_val,
                "one_day_percent_change": one_day_pct_val,
                "one_day_value_change": one_day_val_change,
            })

        return DashboardHoldings(
            as_of_date=today_str,
            total_value=total_val,
            holdings=normalized_holdings,
            mode="live",
        )

    def fetch_transactions(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        user_account_ids: Optional[Union[str, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]] = None,
        limit: Optional[int] = None,
    ) -> DashboardTransactions:
        """Fetch account transactions for a date range, optionally filtered by account."""
        if self.mock_mode:
            return self._generate_mock_transactions(start_date=start_date, end_date=end_date, limit=limit)

        payload: Dict[str, Union[str, int, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]] = {}
        if start_date:
            payload["startDate"] = start_date
        if end_date:
            payload["endDate"] = end_date
        if user_account_ids is not None:
            payload["userAccountIds"] = self._account_ids_to_payload_list(user_account_ids)

        try:
            result = self.fetch("/transaction/getUserTransactions", data=payload)
        except (SessionExpiredError, FileNotFoundError):
            raise
        except Exception as e:
            raise EmpowerError(f"Failed to fetch transactions from dashboard: {e}") from e

        sp_data = result.get("spData", {})
        resp_start = sp_data.get("startDate") or start_date or ""
        resp_end = sp_data.get("endDate") or end_date or ""
        money_in = float(sp_data.get("moneyIn") or 0.0)
        money_out = float(sp_data.get("moneyOut") or 0.0)
        net_cashflow = float(sp_data.get("netCashflow") or 0.0)

        raw_txs = sp_data.get("transactions", [])
        # Sort in reverse chronological order (newest first)
        raw_txs.sort(key=lambda x: str(x.get("transactionDate", "")), reverse=True)
        is_complete = True
        if limit and limit > 0:
            is_complete = len(raw_txs) <= limit
            raw_txs = raw_txs[:limit]

        normalized_txs = []
        for tx in raw_txs:
            price_val = float(tx.get("price")) if tx.get("price") is not None else None
            qty_val = float(tx.get("quantity")) if tx.get("quantity") is not None else None

            normalized_txs.append({
                "user_transaction_id": str(tx.get("userTransactionId", "")),
                "account_id": str(tx.get("accountId", "")),
                "user_account_id": tx.get("userAccountId"),
                "account_name": clean_api_text(tx.get("accountName")),
                "transaction_date": str(tx.get("transactionDate", "")),
                "description": clean_api_text(tx.get("description") or tx.get("originalDescription")),
                "original_description": clean_api_text(tx.get("originalDescription")),
                "amount": float(tx.get("amount") or 0.0),
                "is_credit": bool(tx.get("isCredit", False)),
                "is_cash_in": bool(tx.get("isCashIn", False)),
                "is_cash_out": bool(tx.get("isCashOut", False)),
                "is_income": bool(tx.get("isIncome", False)),
                "is_spending": bool(tx.get("isSpending", False)),
                "transaction_type": clean_api_text(tx.get("transactionType", "")),
                "investment_type": clean_api_text(tx.get("investmentType")) if tx.get("investmentType") else None,
                "symbol": clean_api_text(tx.get("symbol")) if tx.get("symbol") else None,
                "price": price_val,
                "quantity": qty_val,
                "status": clean_api_text(tx.get("status", "posted")),
                "category_id": tx.get("categoryId"),
                "category": clean_api_text(tx.get("categoryName") or tx.get("category") or ""),
                "category_name": clean_api_text(tx.get("categoryName") or tx.get("category") or ""),
            })

        return DashboardTransactions(
            start_date=resp_start,
            end_date=resp_end,
            total_transactions=len(normalized_txs),
            money_in=money_in,
            money_out=money_out,
            net_cashflow=net_cashflow,
            transactions=normalized_txs,
            mode="live",
            is_complete=is_complete,
        )

    @staticmethod
    def _window_covers_snapshot(tx_end_date: str, as_of_date: str) -> bool:
        """True when the transaction range extends to (or past) the snapshot date.

        Dates are ISO ``YYYY-MM-DD`` so a lexical comparison is chronological. An
        empty endpoint is treated as non-covering so the ambiguity is surfaced
        rather than silently assumed complete.
        """
        tx_end = (tx_end_date or "").strip()
        as_of = (as_of_date or "").strip()
        if not tx_end or not as_of:
            return False
        return tx_end >= as_of

    def reconcile_transaction_window(
        self,
        transactions: DashboardTransactions,
        holdings: DashboardHoldings,
        policy: str = "warn",
        limited: Optional[bool] = None,
        **fetch_kwargs: Any,
    ) -> DashboardTransactions:
        """Guard the Beancount reconstruction window against a short transaction range.

        The growth-curve reconstruction derives every opening lot from
        ``snapshot - net_buys`` over the fetched transaction range. When that
        range ends before ``holdings.as_of_date``, trades after the range are
        omitted and the baseline silently absorbs them, so the reconstructed
        opening lots are wrong.

        ``limited`` records whether ``transactions`` came from a capped fetch
        (``fetch_transactions(limit=...)``). When ``limited`` is ``None``
        (default), it is derived from ``not transactions.is_complete``. A limited
        fetch drops older trades while keeping the full response date bounds, so
        matching bounds are *not* proof of coverage: the window is treated as
        incomplete regardless of its end date, and the ``policy`` below is applied.

        Contract (``policy``):
          - ``"warn"`` (default): log a warning and return ``transactions`` unchanged.
          - ``"error"``: raise :class:`ReconstructionWindowError`.
          - ``"extend"``: re-fetch transactions through ``holdings.as_of_date`` and
            return the widened container. Any ``fetch_kwargs`` (e.g.
            ``user_account_ids``) are forwarded to :meth:`fetch_transactions`,
            except ``start_date``/``end_date`` (driven by this method) and
            ``limit`` (would truncate the widened range and silently drop older
            trades) which are ignored. If the refetched window still ends before
            the snapshot date, :class:`ReconstructionWindowError` is raised rather
            than handing an incomplete window to reconstruction.

        An unknown ``policy`` raises :class:`ValueError`. A window that already
        reaches the snapshot date is returned unchanged. The CLI Beancount export
        path invokes this automatically with the default ``"warn"`` policy when both
        ``transactions`` and ``holdings`` are present; programmatic callers can also
        invoke it directly as an opt-in guard with ``"error"`` or ``"extend"``.
        """
        # Validate the policy up front so a misconfiguration fails the same way
        # for every window, complete or not.
        normalized_policy = (policy or "warn").strip().lower()
        if normalized_policy not in {"warn", "error", "extend"}:
            raise ValueError(
                f"policy must be 'warn', 'error', or 'extend', not {policy!r}"
            )

        is_limited = (
            not getattr(transactions, "is_complete", True)
            if limited is None
            else bool(limited)
        )

        # A limited fetch keeps the full date bounds while dropping older trades,
        # so matching bounds cannot prove coverage; only an unbounded fetch whose
        # window reaches the snapshot date is treated as complete.
        if not is_limited and self._window_covers_snapshot(
            transactions.end_date, holdings.as_of_date
        ):
            return transactions

        if is_limited:
            detail = (
                f"transaction window was fetched with a limit, so its date bounds "
                f"({transactions.start_date!r}..{transactions.end_date!r}) cannot "
                f"prove coverage through holdings as_of_date "
                f"{holdings.as_of_date!r}; reconstructed opening lots would absorb "
                f"trades dropped by the limit"
            )
        else:
            detail = (
                f"transaction window ends {transactions.end_date!r} before holdings "
                f"as_of_date {holdings.as_of_date!r}; reconstructed opening lots would "
                f"absorb omitted post-range trades"
            )
        if normalized_policy == "error":
            raise ReconstructionWindowError(detail)
        if normalized_policy == "extend":
            return self._extend_transaction_window(transactions, holdings, detail, fetch_kwargs)
        # Default: warn and leave the caller's data untouched.
        self.logger.warning("Incomplete reconstruction window: %s", detail)
        return transactions

    def _extend_transaction_window(
        self,
        transactions: DashboardTransactions,
        holdings: DashboardHoldings,
        detail: str,
        fetch_kwargs: Dict[str, Any],
    ) -> DashboardTransactions:
        """Re-fetch transactions through ``holdings.as_of_date`` for the ``extend`` policy."""
        as_of = (holdings.as_of_date or "").strip()
        if not as_of:
            self.logger.warning("Cannot extend reconstruction window: %s", detail)
            return transactions
        self.logger.warning("Extending reconstruction window to %s: %s", as_of, detail)
        # The date range is driven entirely by this method, so drop any
        # caller-supplied ``start_date``/``end_date`` (they would collide with
        # the explicit keywords below) and ``limit`` (it truncates the widened
        # range to the newest N trades, silently dropping older trades).
        extend_kwargs = {
            key: value
            for key, value in fetch_kwargs.items()
            if key not in {"start_date", "end_date", "limit"}
        }
        extended = self.fetch_transactions(
            start_date=transactions.start_date or None,
            end_date=as_of,
            **extend_kwargs,
        )
        # The refetch must not start later than the original window: a later
        # start would drop the earliest trades reconstruction depends on.
        original_start = (transactions.start_date or "").strip()
        extended_start = (extended.start_date or "").strip()
        if original_start and extended_start > original_start:
            raise ReconstructionWindowError(
                f"extended transaction window starts "
                f"{extended.start_date!r} after original start date "
                f"{transactions.start_date!r}"
            )
        if not self._window_covers_snapshot(extended.end_date, as_of):
            raise ReconstructionWindowError(
                f"extended transaction window still ends "
                f"{extended.end_date!r} before holdings as_of_date {as_of!r}"
            )
        return extended

    def fetch_histories(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        user_account_ids: Optional[Union[str, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]] = None,
    ) -> DashboardHistories:
        """Fetch historical daily balance and net worth curve directly from Empower."""
        if self.mock_mode:
            return self._generate_mock_histories(
                start_date=start_date,
                end_date=end_date,
                user_account_ids=user_account_ids,
            )

        payload: Dict[str, Union[str, int, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]] = {}
        if start_date:
            payload["startDate"] = start_date
        if end_date:
            payload["endDate"] = end_date
        if user_account_ids is not None:
            payload["userAccountIds"] = self._account_ids_to_payload_list(user_account_ids)

        try:
            result = self.fetch("/account/getHistories", data=payload)
        except SessionExpiredError:
            raise
        except Exception as e:
            raise EmpowerError(f"Failed to fetch account histories from dashboard: {e}") from e

        # Response normalization is part of this public API's guarded path: a
        # malformed numeric field (e.g. "N/A" in totalAssets) must surface as a
        # domain EmpowerError rather than a raw ValueError, while a genuine
        # SessionExpiredError keeps propagating untouched.
        try:
            sp_data = result.get("spData", {})
            resp_start = clean_api_text(sp_data.get("startDate") or start_date or "")
            resp_end = clean_api_text(sp_data.get("endDate") or end_date or "")
            raw_hist = sp_data.get("histories", [])

            normalized_histories = []
            for entry in raw_hist:
                normalized_entry = _normalize_history_entry(entry)
                if normalized_entry is None:
                    continue
                normalized_histories.append(normalized_entry)

            # When neither the request nor the response supplied the range bounds,
            # derive them from the normalized point dates. The canonical domain
            # schema requires both bounds to carry a ``date`` value, so emitting
            # empty strings would make DashboardHistories.to_dict() invalid and
            # hide the returned range from consumers.
            point_dates = [p["date"] for p in normalized_histories if p.get("date")]
            if not resp_start and point_dates:
                resp_start = min(point_dates)
            if not resp_end and point_dates:
                resp_end = max(point_dates)
            # Empty responses without bounds still need schema-valid dates (format: date).
            if not resp_end:
                resp_end = start_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if not resp_start:
                resp_start = resp_end
            elif resp_start > resp_end:
                resp_end = resp_start
        except SessionExpiredError:
            raise
        except Exception as e:
            raise EmpowerError(f"Failed to normalize account histories from dashboard: {e}") from e

        return DashboardHistories(
            start_date=resp_start,
            end_date=resp_end,
            total_points=len(normalized_histories),
            histories=normalized_histories,
            mode="live",
        )

    # --------------------------------------------------------------------------
    # Synthetic Benchmark Mock Generators (100% PII-Free)
    # --------------------------------------------------------------------------

    def _generate_mock_balances(self) -> DashboardBalances:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        accounts = [
            {
                "account_id": "ACC-INV-001",
                "account_name": _MOCK_401K_ACCOUNT_NAME,
                "firm_name": "Horizon Investments",
                "account_type": "INVESTMENT",
                "balance": 350000.00,
                "is_asset": True,
                "currency": "USD",
                "last_refreshed": f"{today_str}T08:00:00Z",
                "user_account_id": 1001,
            },
            {
                "account_id": "ACC-IRA-002",
                "account_name": _MOCK_IRA_ACCOUNT_NAME,
                "firm_name": "Pinnacle Brokerage",
                "account_type": "INVESTMENT",
                "balance": 125000.00,
                "is_asset": True,
                "currency": "USD",
                "last_refreshed": f"{today_str}T08:00:00Z",
                "user_account_id": 1002,
            },
            {
                "account_id": "ACC-CHK-003",
                "account_name": "Apex Premier Checking",
                "firm_name": "Apex Bank",
                "account_type": "BANK",
                "balance": 24500.00,
                "is_asset": True,
                "currency": "USD",
                "last_refreshed": f"{today_str}T08:00:00Z",
                "user_account_id": 1003,
            },
            {
                "account_id": "ACC-SAV-004",
                "account_name": "Summit High Yield Savings",
                "firm_name": "Summit Federal",
                "account_type": "BANK",
                "balance": 55000.00,
                "is_asset": True,
                "currency": "USD",
                "last_refreshed": f"{today_str}T08:00:00Z",
                "user_account_id": 1004,
            },
            {
                "account_id": "ACC-CRD-005",
                "account_name": "Beacon Preferred Credit Card",
                "firm_name": "Beacon Card Services",
                "account_type": "CREDIT_CARD",
                "balance": 2450.00,
                "is_asset": False,
                "currency": "USD",
                "last_refreshed": f"{today_str}T08:00:00Z",
                "user_account_id": 1005,
            },
        ]

        total_inv = 350000.00 + 125000.00
        total_cash = 24500.00 + 55000.00
        total_cc = 2450.00
        net_worth = (total_inv + total_cash) - total_cc

        return DashboardBalances(
            as_of_date=today_str,
            net_worth=net_worth,
            total_cash=total_cash,
            total_investment=total_inv,
            total_card_liabilities=total_cc,
            total_loan=0.00,
            total_mortgage=0.00,
            accounts=accounts,
            mode="sandbox_mock",
        )

    def _generate_mock_holdings(self) -> DashboardHoldings:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        mock_holdings = [
            {
                "user_account_id": 1001,
                "account_name": _MOCK_401K_ACCOUNT_NAME,
                "ticker": "VTI",
                "cusip": "922908769",
                "description": "Vanguard Total Stock Market ETF",
                "holding_type": "ETF",
                "quantity": 1000.0,
                "price": 275.50,
                "value": 275500.00,
                "cost_basis": 200000.00,
                "holding_percentage": 58.0,
                "one_day_percent_change": 0.45,
                "one_day_value_change": 1239.75,
            },
            {
                "user_account_id": 1001,
                "account_name": _MOCK_401K_ACCOUNT_NAME,
                "ticker": "BND",
                "cusip": "921937835",
                "description": "Vanguard Total Bond Market ETF",
                "holding_type": "ETF",
                "quantity": 1020.0,
                "price": 73.00,
                "value": 74500.00,
                "cost_basis": 75000.00,
                "holding_percentage": 15.7,
                "one_day_percent_change": 0.05,
                "one_day_value_change": 37.25,
            },
            {
                "user_account_id": 1002,
                "account_name": _MOCK_IRA_ACCOUNT_NAME,
                "ticker": "SPY",
                "cusip": "78462F103",
                "description": "SPDR S&P 500 ETF Trust",
                "holding_type": "ETF",
                "quantity": 150.0,
                "price": 575.20,
                "value": 86280.00,
                "cost_basis": 65000.00,
                "holding_percentage": 18.2,
                "one_day_percent_change": 0.52,
                "one_day_value_change": 448.65,
            },
            {
                "user_account_id": 1002,
                "account_name": _MOCK_IRA_ACCOUNT_NAME,
                "ticker": "AAPL",
                "cusip": "037833100",
                "description": "Apple Inc.",
                "holding_type": "Stock",
                "quantity": 172.0,
                "price": 225.40,
                "value": 38768.80,
                "cost_basis": 25000.00,
                "holding_percentage": 8.1,
                "one_day_percent_change": 1.12,
                "one_day_value_change": 434.21,
            },
        ]
        total_val = sum(h["value"] for h in mock_holdings)
        return DashboardHoldings(
            as_of_date=today_str,
            total_value=total_val,
            holdings=mock_holdings,
            mode="sandbox_mock",
        )

    def _generate_mock_transactions(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> DashboardTransactions:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        end = end_date or today_str
        # Generate transaction dates within the requested range using the end_date's
        # month as the reference, so historical snapshots contain historically-dated
        # mock records rather than clamped-to-range records from the current month.
        date_base = end_date or today_str
        date_base = date_base[:7]  # Extract YYYY-MM
        mock_txs = [
            {
                "user_transaction_id": "TXN-001",
                "account_id": "ACC-CHK-003",
                "user_account_id": 1003,
                "account_name": "Apex Premier Checking",
                "transaction_date": f"{date_base}-15",
                "description": "Payroll Direct Deposit",
                "original_description": "ACH DIRECT DEPOSIT PAYROLL",
                "amount": 4500.00,
                "is_credit": True,
                "is_cash_in": True,
                "is_cash_out": False,
                "is_income": True,
                "is_spending": False,
                "transaction_type": "Deposit",
                "investment_type": None,
                "symbol": None,
                "price": None,
                "quantity": None,
                "status": "posted",
                "category_id": 1,
                "category": "Paycheck",
                "category_name": "Paycheck",
            },
            {
                "user_transaction_id": "TXN-002",
                "account_id": "ACC-INV-001",
                "user_account_id": 1001,
                "account_name": _MOCK_401K_ACCOUNT_NAME,
                "transaction_date": f"{date_base}-15",
                "description": "Elective Payroll Contribution",
                "original_description": "PLAN ELECTIVE CONTRIB",
                "amount": 750.00,
                "is_credit": True,
                "is_cash_in": True,
                "is_cash_out": False,
                "is_income": False,
                "is_spending": False,
                "transaction_type": "Contribution",
                "investment_type": "Contribution",
                "symbol": None,
                "price": None,
                "quantity": None,
                "status": "posted",
                "category_id": 80,
                "category": "Retirement Contribution",
                "category_name": "Retirement Contribution",
            },
            {
                "user_transaction_id": "TXN-003",
                "account_id": "ACC-IRA-002",
                "user_account_id": 1002,
                "account_name": _MOCK_IRA_ACCOUNT_NAME,
                "transaction_date": f"{date_base}-10",
                "description": "Dividend Received — SPDR S&P 500 ETF (SPY)",
                "original_description": "DIVIDEND ON SPY",
                "amount": 125.50,
                "is_credit": True,
                "is_cash_in": True,
                "is_cash_out": False,
                "is_income": True,
                "is_spending": False,
                "transaction_type": "Dividend Received",
                "investment_type": "Dividend",
                "symbol": "SPY",
                "price": 0.0,
                "quantity": 125.50,
                "status": "posted",
                "category_id": 69,
                "category": "Dividends",
                "category_name": "Dividends",
            },
            {
                "user_transaction_id": "TXN-004",
                "account_id": "ACC-CRD-005",
                "user_account_id": 1005,
                "account_name": "Beacon Preferred Credit Card",
                "transaction_date": f"{date_base}-05",
                "description": "Neighborhood Grocery Market",
                "original_description": "GROCERY MARKET MAIN ST",
                "amount": 182.40,
                "is_credit": False,
                "is_cash_in": False,
                "is_cash_out": True,
                "is_income": False,
                "is_spending": True,
                "transaction_type": "Purchase",
                "investment_type": None,
                "symbol": None,
                "price": None,
                "quantity": None,
                "status": "posted",
                "category_id": 12,
                "category": "Groceries",
                "category_name": "Groceries",
            },
        ]
        # Keep every record inside the requested [start_date, end_date] range
        # (ISO dates compare lexically), so a historical request cannot yield
        # post-snapshot or pre-window mock records.
        for t in mock_txs:
            tx_date = t["transaction_date"]
            if end_date and tx_date > end_date:
                tx_date = end_date
            if start_date and tx_date < start_date:
                tx_date = start_date
            t["transaction_date"] = tx_date

        dates = [t.get("transaction_date") for t in mock_txs if t.get("transaction_date")]
        start = start_date or (min(dates) if dates else f"{datetime.now(timezone.utc).year}-01-01")

        is_complete = True
        if limit and limit > 0:
            is_complete = len(mock_txs) <= limit
            mock_txs = mock_txs[:limit]

        money_in = sum(t["amount"] for t in mock_txs if t["is_cash_in"])
        money_out = sum(t["amount"] for t in mock_txs if t["is_cash_out"])
        net = money_in - money_out

        return DashboardTransactions(
            start_date=start,
            end_date=end,
            total_transactions=len(mock_txs),
            money_in=money_in,
            money_out=money_out,
            net_cashflow=net,
            transactions=mock_txs,
            mode="sandbox_mock",
            is_complete=is_complete,
        )

    def _generate_mock_histories(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        user_account_ids: Optional[Union[str, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]] = None,
    ) -> DashboardHistories:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        start = start_date or "2024-01-01"
        end = end_date or today_str

        # Emit points at the start, the midpoint, and the end of the requested
        # range so offline callers observe the same [start, end] range semantics
        # as live retrieval (rather than fixed calendar dates in the start year).
        def _midpoint(s: str, e: str) -> str:
            try:
                ds = datetime.strptime(s, "%Y-%m-%d").date()
                de = datetime.strptime(e, "%Y-%m-%d").date()
                if de < ds:
                    de = ds
                return (ds + (de - ds) / 2).strftime("%Y-%m-%d")
            except ValueError:
                return s

        mid = _midpoint(start, end)

        mock_histories = [
            {
                "date": start,
                "net_worth": 485000.0,
                "total_assets": 487500.0,
                "total_liabilities": 2500.0,
                "balances": {
                    "ACC-INV-001": 310000.0,
                    "ACC-IRA-002": 115000.0,
                    "ACC-CHK-003": 20000.0,
                    "ACC-SAV-004": 42500.0,
                    "ACC-CRD-005": -2500.0,
                },
            },
            {
                "date": mid,
                "net_worth": 512000.0,
                "total_assets": 514200.0,
                "total_liabilities": 2200.0,
                "balances": {
                    "ACC-INV-001": 330000.0,
                    "ACC-IRA-002": 120000.0,
                    "ACC-CHK-003": 22000.0,
                    "ACC-SAV-004": 42200.0,
                    "ACC-CRD-005": -2200.0,
                },
            },
            {
                "date": end,
                "net_worth": 552050.0,
                "total_assets": 554500.0,
                "total_liabilities": 2450.0,
                "balances": {
                    "ACC-INV-001": 350000.0,
                    "ACC-IRA-002": 125000.0,
                    "ACC-CHK-003": 24500.0,
                    "ACC-SAV-004": 55000.0,
                    "ACC-CRD-005": -2450.0,
                },
            },
        ]

        # Collapse points that resolve to the same calendar date so a short
        # requested range yields distinct, internally consistent daily
        # snapshots instead of several contradictory values on one date: a
        # one-day request makes start == mid == end, and a two-day request can
        # make start == mid. The last candidate for a date wins, keeping the
        # freshest snapshot for that day.
        collapsed: Dict[str, Dict[str, Union[str, float, Dict[str, float]]]] = {}
        for point in mock_histories:
            collapsed[point["date"]] = point
        mock_histories = list(collapsed.values())

        # Honour an account filter so a scoped history request does not leak
        # every account's balance; recompute aggregates from the kept balances.
        requested_user_ids = self._normalize_account_filter(user_account_ids)
        if requested_user_ids is not None:
            account_id_map = {
                "1001": "ACC-INV-001",
                "1002": "ACC-IRA-002",
                "1003": "ACC-CHK-003",
                "1004": "ACC-SAV-004",
                "1005": "ACC-CRD-005",
            }
            requested_account_ids = {account_id_map.get(uid, uid) for uid in requested_user_ids}
            for point in mock_histories:
                kept = {k: v for k, v in point["balances"].items() if k in requested_account_ids}
                point["balances"] = kept
                point["total_assets"] = sum(v for v in kept.values() if v > 0)
                point["total_liabilities"] = sum(-v for v in kept.values() if v < 0)
                point["net_worth"] = point["total_assets"] - point["total_liabilities"]

        return DashboardHistories(
            start_date=start,
            end_date=end,
            total_points=len(mock_histories),
            histories=mock_histories,
            mode="sandbox_mock",
        )

    @staticmethod
    def _normalize_account_filter(user_account_ids: Optional[Union[str, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]]) -> Optional[Set[str]]:
        """Normalize a userAccountIds filter (list, tuple, or CSV string) to a set of ids.

        Returns None if filter is omitted, empty set if filter is explicitly empty.
        """
        if user_account_ids is None:
            return None
        if isinstance(user_account_ids, str):
            normalized = {part.strip() for part in user_account_ids.split(",") if part.strip()}
            return normalized if normalized else set()
        if isinstance(user_account_ids, (list, tuple, set)):
            normalized = {str(x).strip() for x in user_account_ids if str(x).strip()}
            return normalized if normalized else set()
        return {str(user_account_ids).strip()}

    @staticmethod
    def _account_ids_to_payload_list(
        user_account_ids: Optional[Union[str, List[Union[str, int]], Tuple[Union[str, int], ...], Set[Union[str, int]]]],
    ) -> Optional[List[str]]:
        """Normalize a userAccountIds filter to the array the RPC contract requires.

        The canonical GetHistoriesRequest / GetTransactionsRequest schemas declare
        ``userAccountIds`` as an *array*. A caller may legitimately pass the scalar
        string form (e.g. ``"1001"`` or the CSV ``"1001,1002"``); sending that
        through verbatim would put a scalar — or an unsplit CSV — on the wire where
        an array is expected. Expand every supported form to a list of string ids so
        the live payload matches the contract and the mock's CSV handling.
        """
        if user_account_ids is None:
            return None
        if isinstance(user_account_ids, str):
            return [part.strip() for part in user_account_ids.split(",") if part.strip()]
        if isinstance(user_account_ids, (list, tuple)):
            return [str(x).strip() for x in user_account_ids if str(x).strip()]
        if isinstance(user_account_ids, set):
            return sorted(str(x).strip() for x in user_account_ids if str(x).strip())
        return [str(user_account_ids).strip()]

