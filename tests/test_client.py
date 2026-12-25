"""
test_client.py — Unit tests for EmpowerDashboardClient.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from empower_personal_dashboard.client import EmpowerDashboardClient
from empower_personal_dashboard.exceptions import (
    EmpowerError,
    LoginFailedException,
    RequireTwoFactorException,
    SessionExpiredError,
)
from empower_personal_dashboard.models import (
    DashboardBalances,
    DashboardHoldings,
    DashboardTransactions,
)


class TestClientSessionPersistence(unittest.TestCase):
    def test_save_and_load_session_with_mode_0600(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "test_session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.csrf = "test-csrf-token-abc"
            client.session.cookies.set("JSESSIONID", "cookie-12345")

            saved_path = client.save_session(session_file)
            self.assertTrue(saved_path.exists())

            # Verify POSIX permissions are 0600 (owner read/write only)
            mode = session_file.stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # Load session in new client instance
            new_client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(new_client.load_session(session_file))
            self.assertEqual(new_client.csrf, "test-csrf-token-abc")
            self.assertEqual(new_client.session.cookies.get("JSESSIONID"), "cookie-12345")

    def test_saved_session_contents_match_readme_and_exclude_password(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "contents_session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.csrf = "synthetic-csrf"
            client.username = "synthetic-user@example.invalid"
            client.session.cookies.set("JSESSIONID", "synthetic-cookie")

            client.save_session(session_file)
            data = json.loads(session_file.read_text(encoding="utf-8"))

            for key in ("cookies", "csrf", "base_url", "username"):
                self.assertIn(key, data)
            self.assertNotIn("password", {k.lower() for k in data})
            self.assertNotIn("password", json.dumps(data).lower())

    def test_save_session_rejects_symlinked_target(self):
        # A user-/LLM-supplied session path that is a symlink could redirect the
        # write outside the intended location (path traversal, SonarCloud S2083).
        with tempfile.TemporaryDirectory() as tmpdir:
            real = Path(tmpdir) / "real_session.json"
            real.write_text("{}", encoding="utf-8")
            link = Path(tmpdir) / "link_session.json"
            link.symlink_to(real)
            client = EmpowerDashboardClient(session_file=Path(tmpdir) / "x.json", mock_mode=True)
            with self.assertRaises(ValueError):
                client.save_session(link)

    def test_save_session_rejects_nul_byte_path(self):
        client = EmpowerDashboardClient(mock_mode=True)
        with self.assertRaises(ValueError):
            client.save_session("/tmp/bad\x00name.json")

    def test_setup_logging_rejects_symlinked_log_file(self):
        import logging as _logging

        # `_setup_logging` only configures handlers when none are attached yet;
        # the logger is a process-wide singleton, so clear it to force the guard
        # to run regardless of test ordering.
        logger = _logging.getLogger("EmpowerDashboardClient")
        saved_handlers = logger.handlers[:]
        saved_level = logger.level
        for h in saved_handlers:
            logger.removeHandler(h)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                real = Path(tmpdir) / "real.log"
                real.write_text("", encoding="utf-8")
                link = Path(tmpdir) / "link.log"
                link.symlink_to(real)
                with self.assertRaises(ValueError):
                    EmpowerDashboardClient(log_file=link, mock_mode=True)
        finally:
            for h in logger.handlers[:]:
                logger.removeHandler(h)
            for h in saved_handlers:
                logger.addHandler(h)
            # `_setup_logging` mutates the process-wide logger level; restore it so
            # this test does not alter shared logging state for later tests.
            logger.setLevel(saved_level)

    def test_saved_cookies_are_list_of_attribute_dicts(self):
        # The new on-disk format serializes cookies as a list of attribute
        # dicts (not a flattened {name: value} map), bumping the version to 2.
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.session.cookies.set(
                "JSESSIONID", "abc", domain="pc-api.empower-retirement.com", path="/"
            )

            client.save_session(session_file)
            data = json.loads(session_file.read_text(encoding="utf-8"))

            self.assertEqual(data["version"], 2)
            self.assertIsInstance(data["cookies"], list)
            entry = data["cookies"][0]
            self.assertEqual(entry["name"], "JSESSIONID")
            self.assertEqual(entry["value"], "abc")
            self.assertEqual(entry["domain"], "pc-api.empower-retirement.com")
            self.assertEqual(entry["path"], "/")
            self.assertIn("secure", entry)
            self.assertIn("expires", entry)

    def test_round_trip_preserves_full_cookie_attributes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.session.cookies.set(
                "JSESSIONID",
                "cookie-12345",
                domain="pc-api.empower-retirement.com",
                path="/api",
                secure=True,
                expires=2000000000,
                rest={"HttpOnly": True},
            )

            client.save_session(session_file)

            new_client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(new_client.load_session(session_file))

            loaded = next(iter(new_client.session.cookies))
            self.assertEqual(loaded.name, "JSESSIONID")
            self.assertEqual(loaded.value, "cookie-12345")
            self.assertEqual(loaded.domain, "pc-api.empower-retirement.com")
            self.assertEqual(loaded.path, "/api")
            self.assertTrue(loaded.secure)
            self.assertEqual(loaded.expires, 2000000000)
            self.assertTrue(loaded.has_nonstandard_attr("HttpOnly"))

    def test_round_trip_preserves_host_only_cookie_scope(self):
        # A host-only cookie has a nonempty domain yet domain_specified=False.
        # create_cookie recomputes that flag from the domain, which would flip
        # the cookie to domain-scoped and leak it to matching subdomains. The
        # serializer must persist the scope flags and the loader must restore
        # them so the cookie stays host-only across a round trip.
        import http.cookiejar as cookiejar

        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            host_only = cookiejar.Cookie(
                version=0,
                name="JSESSIONID",
                value="host-only-value",
                port=None,
                port_specified=False,
                domain="pc-api.empower-retirement.com",
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=False,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},
                rfc2109=False,
            )
            client.session.cookies.set_cookie(host_only)
            self.assertFalse(host_only.domain_specified)

            client.save_session(session_file)
            data = json.loads(session_file.read_text(encoding="utf-8"))
            self.assertFalse(data["cookies"][0]["domain_specified"])

            new_client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(new_client.load_session(session_file))

            loaded = next(iter(new_client.session.cookies))
            self.assertEqual(loaded.domain, "pc-api.empower-retirement.com")
            # The cookie stays host-only: domain_specified must survive as
            # False. If it flipped to True the cookie would be treated as
            # domain-scoped and leak to matching subdomains.
            self.assertFalse(loaded.domain_specified)
            # Under a host-strict policy the preserved flag keeps the cookie off
            # subdomain requests, which a domain-flipped cookie would receive.
            import urllib.request

            policy = cookiejar.DefaultCookiePolicy()
            policy.strict_ns_domain = policy.DomainStrictNonDomain
            subdomain_req = urllib.request.Request(
                "https://evil.pc-api.empower-retirement.com/"
            )
            self.assertFalse(policy.return_ok_domain(loaded, subdomain_req))

    def test_round_trip_preserves_non_http_only_rest_attribute(self):
        # A cookie carrying a REST attribute other than HttpOnly (e.g. SameSite)
        # must retain that attribute after a save/load round trip.
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.session.cookies.set(
                "JSESSIONID",
                "cookie-12345",
                domain="pc-api.empower-retirement.com",
                path="/",
                rest={"HttpOnly": True, "SameSite": "Strict"},
            )

            client.save_session(session_file)

            new_client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(new_client.load_session(session_file))

            loaded = next(iter(new_client.session.cookies))
            self.assertTrue(loaded.has_nonstandard_attr("HttpOnly"))
            self.assertEqual(loaded.get_nonstandard_attr("SameSite"), "Strict")

    def test_same_name_cookies_across_domains_are_both_retained(self):
        # dict_from_cookiejar collapsed same-name cookies to one entry; the full
        # serialization must keep both the apex and host-scoped variants.
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            client.session.cookies.set(
                "JSESSIONID", "host-value", domain="pc-api.empower-retirement.com", path="/"
            )
            client.session.cookies.set(
                "JSESSIONID", "apex-value", domain=".empower-retirement.com", path="/"
            )

            client.save_session(session_file)

            new_client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(new_client.load_session(session_file))

            values = {
                c.domain: c.value
                for c in new_client.session.cookies
                if c.name == "JSESSIONID"
            }
            self.assertEqual(values["pc-api.empower-retirement.com"], "host-value")
            self.assertEqual(values[".empower-retirement.com"], "apex-value")

    def test_legacy_plain_dict_cookies_still_load(self):
        # Backward compatibility: a pre-existing session file whose "cookies"
        # field is a flat {name: value} dict must still load via update().
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir) / "session.json"
            legacy = {
                "version": 1,
                "base_url": "https://pc-api.empower-retirement.com",
                "csrf": "legacy-csrf",
                "cookies": {"JSESSIONID": "legacy-cookie"},
            }
            session_file.write_text(json.dumps(legacy), encoding="utf-8")

            client = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            self.assertTrue(client.load_session(session_file))
            self.assertEqual(client.csrf, "legacy-csrf")
            self.assertEqual(client.session.cookies.get("JSESSIONID"), "legacy-cookie")

    def test_load_nonexistent_session_returns_false(self):
        client = EmpowerDashboardClient(session_file=Path("/nonexistent/file.json"), mock_mode=False)
        self.assertFalse(client.load_session())

    def test_session_file_from_env_expands_tilde(self):
        # A `~`-prefixed EMPOWER_SESSION_FILE must resolve to the home directory,
        # not a literal "~" folder under the CWD.
        with patch.dict(
            os.environ,
            {"EMPOWER_SESSION_FILE": "~/.empower_personal_dashboard_session.json"},
            clear=False,
        ):
            client = EmpowerDashboardClient(mock_mode=True)
        expected = Path.home() / ".empower_personal_dashboard_session.json"
        self.assertEqual(client.session_file, expected)
        self.assertNotIn("~", str(client.session_file))

    def test_explicit_session_file_expands_tilde(self):
        client = EmpowerDashboardClient(
            session_file="~/some_session.json", mock_mode=True
        )
        self.assertEqual(client.session_file, Path.home() / "some_session.json")


class TestClientAuthentication(unittest.TestCase):
    def setUp(self):
        from empower_personal_dashboard.client import LEGACY_BASE_URL
        self.client = EmpowerDashboardClient(
            session_file=Path("/tmp/dummy_sess.json"),
            base_url=LEGACY_BASE_URL,
            mock_mode=False,
        )

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_requires_two_factor(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf-token';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-222",
                "authLevel": "USER_IDENTIFIED",
            },
            "spData": {
                "allCredentials": [{"name": "OOB_SMS", "status": "ACTIVE"}],
            },
        }
        mock_post.return_value = mock_post_resp

        with self.assertRaises(RequireTwoFactorException) as ctx:
            self.client.login("user@example.com", "password")

        self.assertEqual(self.client.csrf, "csrf-222")
        self.assertEqual(len(ctx.exception.available_methods), 1)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_auto_routes_on_code_920_migration(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'csrf-111';</html>"
        mock_get.return_value = mock_get_resp

        resp_migrated = MagicMock()
        resp_migrated.status_code = 200
        resp_migrated.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 920, "message": "User has migrated to the new site."}],
            }
        }

        resp_success = MagicMock()
        resp_success.status_code = 200
        resp_success.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "migrated-csrf",
                "authLevel": "USER_IDENTIFIED",
            }
        }
        mock_post.side_effect = [resp_migrated, resp_success]

        with self.assertRaises(RequireTwoFactorException):
            self.client.login("user@example.com", "password")

        self.assertIn("empower-retirement.com", self.client.base_url)

    @patch("empower_personal_dashboard.client.requests.Session")
    def test_get_csrf_from_homepage_uses_isolated_session(self, mock_session_cls):
        # An already-authenticated client carries an active JSESSIONID. Scraping
        # the homepage for a fresh CSRF token must not clobber that cookie with
        # the unauthenticated JSESSIONID the login landing page emits (issue #53).
        authed_jsessionid = "authenticated-jsessionid"
        self.client.session.cookies.set("JSESSIONID", authed_jsessionid)
        # Guard: the active authenticated session must never be used to scrape.
        self.client.session.get = MagicMock(
            side_effect=AssertionError("active session must not be used for CSRF scrape")
        )

        scratch_session = MagicMock()
        scratch_resp = MagicMock()
        scratch_resp.text = "<html>window.csrf = 'scraped-csrf';</html>"
        scratch_session.get.return_value = scratch_resp
        scratch_session.__enter__.return_value = scratch_session
        scratch_session.__exit__.return_value = False
        mock_session_cls.return_value = scratch_session

        token = self.client._get_csrf_from_homepage()

        self.assertEqual(token, "scraped-csrf")
        # A fresh, throwaway session was constructed for the scrape.
        mock_session_cls.assert_called_once_with()
        scratch_session.get.assert_called_once()
        # The active authenticated cookie survived the scrape untouched.
        self.assertEqual(self.client.session.cookies.get("JSESSIONID"), authed_jsessionid)

    @patch("requests.Session.post")
    def test_request_2fa_challenge_sms(self, mock_post):
        self.client.csrf = "csrf-token"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"spHeader": {"success": True}}
        mock_post.return_value = mock_resp

        res = self.client.request_2fa_challenge(mode="SMS")
        self.assertTrue(res["spHeader"]["success"])
        args, kwargs = mock_post.call_args
        self.assertTrue(args[0].endswith("/credential/challengeSms"))

    @patch("requests.Session.post")
    def test_submit_2fa_code(self, mock_post):
        self.client.csrf = "csrf-token"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"spHeader": {"success": True, "csrf": "authed-csrf"}}
        mock_post.return_value = mock_resp

        res = self.client.submit_2fa_code("123456", mode="SMS")
        self.assertTrue(res["spHeader"]["success"])
        self.assertEqual(self.client.csrf, "authed-csrf")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_success_user_remembered(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-user-rem",
                "authLevel": "USER_REMEMBERED",
                "status": "ACTIVE",
                "deviceName": "Empower CLI Client",
                "username": "user@example.com",
            },
            "spData": {
                "allCredentials": [],
            },
        }
        mock_post.return_value = mock_post_resp

        res = self.client.identify_user("user@example.com")
        self.assertEqual(res["spHeader"]["authLevel"], "USER_REMEMBERED")
        self.assertEqual(res["spHeader"]["deviceName"], "Empower CLI Client")
        self.assertEqual(self.client.username, "user@example.com")
        self.assertEqual(self.client.csrf, "csrf-user-rem")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_user_remembered_skips_2fa_and_authenticates_password(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        resp_identify = MagicMock()
        resp_identify.status_code = 200
        resp_identify.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-rem",
                "authLevel": "USER_REMEMBERED",
                "deviceName": "Empower CLI Client",
            },
            "spData": {},
        }

        resp_auth_pw = MagicMock()
        resp_auth_pw.status_code = 200
        resp_auth_pw.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-authed",
                "authLevel": "SESSION_AUTHENTICATED",
            },
            "spData": {},
        }

        mock_post.side_effect = [resp_identify, resp_auth_pw]

        # Should NOT raise RequireTwoFactorException
        res = self.client.login("user@example.com", "password123")
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(self.client.csrf, "csrf-authed")
        self.assertEqual(mock_post.call_count, 2)
        # Verify first call was /login/identifyUser and second was /credential/authenticatePassword
        self.assertTrue(mock_post.call_args_list[0][0][0].endswith("/login/identifyUser"))
        self.assertTrue(mock_post.call_args_list[1][0][0].endswith("/credential/authenticatePassword"))

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_user_remembered_without_password_returns_response(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        resp_identify = MagicMock()
        resp_identify.status_code = 200
        resp_identify.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-rem",
                "authLevel": "USER_REMEMBERED",
                "deviceName": "Empower CLI Client",
            },
            "spData": {},
        }
        mock_post.return_value = resp_identify

        res = self.client.login("user@example.com")
        self.assertEqual(res["spHeader"]["authLevel"], "USER_REMEMBERED")
        self.assertEqual(mock_post.call_count, 1)

    @patch("requests.Session.post")
    def test_fetch_raises_session_expired_on_code_201(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 201, "message": "Session expired"}],
            }
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(SessionExpiredError):
            self.client.fetch("/test/endpoint")

    def test_save_and_load_session_preserves_username(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            sess_path = Path(tmpdir) / "test_session.json"
            self.client.username = "synthetic-user@example.com"
            self.client.csrf = "synthetic-csrf"
            self.client.save_session(sess_path)

            new_client = EmpowerDashboardClient(session_file=sess_path, mock_mode=False)
            self.assertEqual(new_client.username, "synthetic-user@example.com")
            self.assertEqual(new_client.csrf, "synthetic-csrf")

    def test_load_session_with_non_string_username_leaves_username_unset(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            sess_path = Path(tmpdir) / "test_session.json"
            sess_path.write_text(
                json.dumps({"version": 1, "username": 12345, "csrf": "synthetic-csrf"}),
                encoding="utf-8",
            )
            client = EmpowerDashboardClient(session_file=sess_path, mock_mode=False)
            self.assertIsNone(client.username)
            self.assertEqual(client.csrf, "synthetic-csrf")

            # Also verify list/dict values leave username unset
            sess_path.write_text(
                json.dumps({"version": 1, "username": ["invalid", "user"], "csrf": "synthetic-csrf"}),
                encoding="utf-8",
            )
            client = EmpowerDashboardClient(session_file=sess_path, mock_mode=False)
            self.assertIsNone(client.username)

    def test_load_session_sanitizes_mojibake_username(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            sess_path = Path(tmpdir) / "test_session.json"
            sess_path.write_text(
                json.dumps({"version": 1, "username": "user\ufffd@example.com", "csrf": "synthetic-csrf"}),
                encoding="utf-8",
            )
            client = EmpowerDashboardClient(session_file=sess_path, mock_mode=False)
            self.assertEqual(client.username, "user@example.com")


    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_mfa_required(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-mfa",
                "authLevel": "MFA_REQUIRED",
            },
            "spData": {
                "allCredentials": [{"type": "SMS"}],
            },
        }
        mock_post.return_value = mock_post_resp

        res = self.client.identify_user("user@example.com")
        self.assertEqual(res["spHeader"]["authLevel"], "MFA_REQUIRED")
        self.assertEqual(self.client.username, "user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_session_authenticated(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-sess",
                "authLevel": "SESSION_AUTHENTICATED",
                "username": "existing@example.com",
            },
            "spData": {},
        }
        mock_post.return_value = mock_post_resp

        res = self.client.identify_user("user@example.com")
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(self.client.username, "existing@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_mfa_required_raises_exception(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-mfa",
                "authLevel": "MFA_REQUIRED",
            },
            "spData": {
                "allCredentials": [{"type": "SMS"}],
            },
        }
        mock_post.return_value = mock_post_resp

        with self.assertRaises(RequireTwoFactorException):
            self.client.login("user@example.com", "password123")

    def test_request_2fa_challenge_mock_mode(self):
        mock_client = EmpowerDashboardClient(session_file=Path("/tmp/dummy.json"), mock_mode=True)
        res = mock_client.request_2fa_challenge(mode="SMS")
        self.assertTrue(res["spHeader"]["success"])

    def test_identify_user_mock_mode(self):
        mock_client = EmpowerDashboardClient(session_file=Path("/tmp/dummy.json"), mock_mode=True)
        res = mock_client.identify_user("user@example.com")
        self.assertEqual(res["spHeader"]["authLevel"], "USER_REMEMBERED")
        self.assertEqual(mock_client.username, "user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_sets_username_from_response(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-test",
                "authLevel": "USER_IDENTIFIED",
                "username": "response-user@example.com",
            },
            "spData": {},
        }
        mock_post.return_value = mock_post_resp

        res = self.client.identify_user("input-user@example.com")
        self.assertEqual(self.client.username, "response-user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_sanitizes_mojibake_username(self, mock_post, mock_get):
        mock_get_resp = MagicMock()
        mock_get_resp.text = "<html>window.csrf = 'init-csrf';</html>"
        mock_get.return_value = mock_get_resp

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-test",
                "authLevel": "USER_IDENTIFIED",
                "username": "user\ufffd@example.com",
            },
            "spData": {},
        }
        mock_post.return_value = mock_post_resp

        self.client.identify_user("user\ufffd@example.com")
        self.assertEqual(self.client.username, "user@example.com")

    @patch("requests.Session.post")
    def test_authenticate_password_sanitizes_mojibake_username(self, mock_post):
        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "csrf": "csrf-pw",
                "authLevel": "SESSION_AUTHENTICATED",
                "username": "user\ufffd@example.com",
            },
            "spData": {},
        }
        mock_post.return_value = mock_post_resp

        self.client.authenticate_password("test-pass")
        self.assertEqual(self.client.username, "user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_http_error_raises_login_failed(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.identify_user("user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_invalid_json_raises_login_failed(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = ValueError("Invalid JSON")
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.identify_user("user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_non_dict_json_raises_login_failed(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = ["not", "a", "dict"]
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.identify_user("user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_non_dict_spheader_raises_login_failed(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"spHeader": "not a dict"}
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.identify_user("user@example.com")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_spheader_error_raises_login_failed(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 101, "message": "Invalid user account"}],
            }
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException) as ctx:
            self.client.identify_user("user@example.com")
        self.assertEqual(ctx.exception.error_code, 101)

    @patch("requests.Session.post")
    def test_authenticate_password_error_raises_login_failed(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 102, "message": "Incorrect password"}],
            }
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException) as ctx:
            self.client.authenticate_password("wrong-password")
        self.assertEqual(ctx.exception.error_code, 102)

    @patch("requests.Session.post")
    def test_authenticate_password_non_dict_json_raises_login_failed(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = ["not", "a", "dict"]
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.authenticate_password("test-password")

    @patch("requests.Session.post")
    def test_authenticate_password_non_dict_spheader_raises_login_failed(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"spHeader": "not a dict"}
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException):
            self.client.authenticate_password("test-password")

    @patch("requests.Session.post")
    def test_request_2fa_challenge_error_raises_empower_error(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 103, "message": "SMS delivery limit reached"}],
            }
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(EmpowerError) as ctx:
            self.client.request_2fa_challenge("SMS")
        self.assertEqual(ctx.exception.error_code, 103)

    @patch("requests.Session.post")
    def test_submit_2fa_code_error_raises_login_failed(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "errors": [{"code": 104, "message": "Code expired"}],
            }
        }
        mock_post.return_value = mock_resp

        with self.assertRaises(LoginFailedException) as ctx:
            self.client.submit_2fa_code("000000", mode="SMS")
        self.assertEqual(ctx.exception.error_code, 104)


class TestClientDataParsing(unittest.TestCase):
    def setUp(self):
        from empower_personal_dashboard.client import LEGACY_BASE_URL
        self.client = EmpowerDashboardClient(
            session_file=Path("/tmp/dummy_sess.json"),
            base_url=LEGACY_BASE_URL,
            mock_mode=False,
        )
        self.client.csrf = "authed-csrf"

    @patch("requests.Session.post")
    def test_fetch_balances_parses_accounts(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "networth": 250000.0,
                "totalCash": 50000.0,
                "totalInvestment": 200000.0,
                "totalCreditCard": 0.0,
                "totalLoan": 0.0,
                "totalMortgage": 0.0,
                "accounts": [
                    {
                        "accountId": "ACC-1",
                        "name": "Checking Account",
                        "firmName": "Summit Bank",
                        "accountType": "BANK",
                        "currentBalance": 50000.0,
                        "isAsset": True,
                    }
                ],
            },
        }
        mock_post.return_value = mock_resp

        bals = self.client.fetch_balances()
        self.assertIsInstance(bals, DashboardBalances)
        self.assertEqual(bals.net_worth, 250000.0)
        self.assertEqual(len(bals.accounts), 1)
        self.assertEqual(bals.accounts[0]["firm_name"], "Summit Bank")

    @patch("requests.Session.post")
    def test_fetch_holdings_sanitizes_descriptions(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "holdingsTotalValue": 100000.0,
                "holdings": [
                    {
                        "userAccountId": 101,
                        "accountName": "Brokerage",
                        "ticker": "SPY",
                        "description": "SPDR\ufffd S&P 500 ETF Trust",
                        "holdingType": "ETF",
                        "quantity": 100.0,
                        "price": 500.0,
                        "value": 50000.0,
                        "holdingPercentage": 50.0,
                    }
                ],
            },
        }
        mock_post.return_value = mock_resp

        holdings = self.client.fetch_holdings()
        self.assertIsInstance(holdings, DashboardHoldings)
        self.assertEqual(holdings.total_value, 100000.0)
        h0 = holdings.holdings[0]
        self.assertEqual(h0["description"], "SPDR S&P 500 ETF Trust")
        self.assertNotIn("\ufffd", h0["description"])

    @patch("requests.Session.post")
    def test_fetch_transactions_sorts_descending(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2026-09-01",
                "endDate": "2026-09-30",
                "moneyIn": 1000.0,
                "moneyOut": 200.0,
                "netCashflow": 800.0,
                "transactions": [
                    {"transactionDate": "2026-09-05", "description": "Earlier"},
                    {"transactionDate": "2026-09-25", "description": "Later"},
                ],
            },
        }
        mock_post.return_value = mock_resp

        txs = self.client.fetch_transactions()
        self.assertIsInstance(txs, DashboardTransactions)
        self.assertEqual(txs.total_transactions, 2)
        # Ensure newest is first
        self.assertEqual(txs.transactions[0]["transaction_date"], "2026-09-25")
        self.assertEqual(txs.transactions[1]["transaction_date"], "2026-09-05")

    @patch("requests.Session.post")
    def test_fetch_transactions_omits_start_date_when_none(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2018-05-12",
                "endDate": "2026-10-02",
                "moneyIn": 0.0,
                "moneyOut": 0.0,
                "netCashflow": 0.0,
                "transactions": [],
            },
        }
        mock_post.return_value = mock_resp

        txs = self.client.fetch_transactions(start_date=None)
        _, kwargs = mock_post.call_args
        payload = kwargs["data"]
        self.assertNotIn("startDate", payload)
        self.assertEqual(txs.start_date, "2018-05-12")

    @patch("requests.Session.post")
    def test_fetch_histories_live_mocked(self, mock_post):
        from empower_personal_dashboard.models import DashboardHistories

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2024-01-01",
                "endDate": "2024-01-31",
                "histories": [
                    {
                        "date": "2024-01-01",
                        "totalAssets": 150000.0,
                        "totalLiabilities": 5000.0,
                        "netWorth": 145000.0,
                        "balances": {
                            "ACC-INV-001": 120000.0,
                            "ACC-CHK-002": 30000.0,
                            "ACC-CRD-003": -5000.0,
                        },
                    },
                    {
                        "date": "2024-01-15",
                        "totalAssets": 155000.0,
                        "totalLiabilities": 4500.0,
                        "netWorth": 150500.0,
                        "balances": {
                            "ACC-INV-001": 124000.0,
                            "ACC-CHK-002": 31000.0,
                            "ACC-CRD-003": -4500.0,
                        },
                    },
                ],
            },
        }
        mock_post.return_value = mock_resp

        histories = self.client.fetch_histories(start_date="2024-01-01", end_date="2024-01-31")
        self.assertIsInstance(histories, DashboardHistories)
        self.assertEqual(histories.total_points, 2)
        self.assertEqual(histories.histories[0]["date"], "2024-01-01")
        self.assertEqual(histories.histories[0]["net_worth"], 145000.0)
        self.assertEqual(histories.histories[1]["balances"]["ACC-INV-001"], 124000.0)

        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["data"]["startDate"], "2024-01-01")
        self.assertEqual(kwargs["data"]["endDate"], "2024-01-31")

    @patch("requests.Session.post")
    def test_fetch_histories_normalizes_scalar_account_filter_to_array(self, mock_post):
        # GetHistoriesRequest.userAccountIds is an array in the contract. A scalar
        # string (incl. CSV) filter must be expanded to a list on the wire.
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {"startDate": "2024-01-01", "endDate": "2024-01-31", "histories": []},
        }
        mock_post.return_value = mock_resp

        self.client.fetch_histories(
            start_date="2024-01-01", end_date="2024-01-31", user_account_ids="1001"
        )
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["data"]["userAccountIds"], ["1001"])

        self.client.fetch_histories(
            start_date="2024-01-01", end_date="2024-01-31", user_account_ids="1001,1002"
        )
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["data"]["userAccountIds"], ["1001", "1002"])

    @patch("requests.Session.post")
    def test_fetch_transactions_normalizes_scalar_account_filter_to_array(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {"startDate": "2024-01-01", "endDate": "2024-01-31", "transactions": []},
        }
        mock_post.return_value = mock_resp

        self.client.fetch_transactions(user_account_ids="1001,1002")
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["data"]["userAccountIds"], ["1001", "1002"])

    @patch("requests.Session.post")
    def test_fetch_histories_derives_bounds_from_points_when_absent(self, mock_post):
        # When neither the request nor the response supplies startDate/endDate,
        # the range bounds are derived from the returned point dates so the
        # canonical schema's required date bounds are never empty strings.
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                # startDate / endDate omitted by upstream.
                "histories": [
                    {"date": "2024-03-02", "netWorth": 100.0},
                    {"date": "2024-01-01", "netWorth": 90.0},
                    {"date": "2024-06-15", "netWorth": 110.0},
                ],
            },
        }
        mock_post.return_value = mock_resp

        histories = self.client.fetch_histories()
        self.assertEqual(histories.start_date, "2024-01-01")
        self.assertEqual(histories.end_date, "2024-06-15")
        exported = histories.to_dict()
        self.assertEqual(exported["start_date"], "2024-01-01")
        self.assertEqual(exported["end_date"], "2024-06-15")

    @patch("requests.Session.post")
    def test_fetch_histories_total_assets_fallback_excludes_liabilities(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2024-01-01",
                "endDate": "2024-01-01",
                "histories": [
                    {
                        # totalAssets and netWorth omitted -> both are derived.
                        "date": "2024-01-01",
                        "balances": {"ACC-1": 100000.0, "ACC-CARD": -5000.0},
                    }
                ],
            },
        }
        mock_post.return_value = mock_resp

        histories = self.client.fetch_histories(start_date="2024-01-01", end_date="2024-01-01")
        point = histories.histories[0]
        # Only positive balances count as assets; the negative card is a liability.
        self.assertEqual(point["total_assets"], 100000.0)
        self.assertEqual(point["total_liabilities"], 5000.0)
        # net_worth = total_assets - total_liabilities
        self.assertEqual(point["net_worth"], 95000.0)

    @patch("requests.Session.post")
    def test_fetch_histories_normalizes_liabilities_to_absolute(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2024-01-01",
                "endDate": "2024-01-01",
                "histories": [
                    {
                        "date": "2024-01-01",
                        "totalAssets": 150000.0,
                        "totalLiabilities": -5000.0,
                        "balances": {},
                    }
                ],
            },
        }
        mock_post.return_value = mock_resp

        histories = self.client.fetch_histories(start_date="2024-01-01", end_date="2024-01-01")
        point = histories.histories[0]
        self.assertEqual(point["total_liabilities"], 5000.0)
        self.assertEqual(point["net_worth"], 145000.0)

    @patch("requests.Session.post")
    def test_fetch_histories_sanitizes_mojibake_date_and_keys(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2024-01-01",
                "endDate": "2024-01-01",
                "histories": [
                    {
                        "date": "2024-01-01�",
                        "totalAssets": 100000.0,
                        "balances": {"ACC�-1": 100000.0},
                    }
                ],
            },
        }
        mock_post.return_value = mock_resp

        histories = self.client.fetch_histories(start_date="2024-01-01", end_date="2024-01-01")
        point = histories.histories[0]
        # The U+FFFD replacement character is stripped from the date and keys.
        self.assertEqual(point["date"], "2024-01-01")
        self.assertNotIn("�", point["date"])
        self.assertIn("ACC-1", point["balances"])
        self.assertTrue(all("�" not in k for k in point["balances"]))

    @patch("requests.Session.post")
    def test_fetch_histories_wraps_malformed_numeric_in_empower_error(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {
                "startDate": "2024-01-01",
                "endDate": "2024-01-01",
                "histories": [
                    {"date": "2024-01-01", "totalAssets": "N/A"}
                ],
            },
        }
        mock_post.return_value = mock_resp

        # A non-numeric totalAssets must surface as the domain EmpowerError
        # rather than a raw ValueError leaking from normalization.
        with self.assertRaises(EmpowerError):
            self.client.fetch_histories(start_date="2024-01-01", end_date="2024-01-01")

    @patch("requests.Session.post")
    def test_fetch_histories_empty_response_has_valid_bounds(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"spHeader": {"success": True}, "spData": {"histories": []}}
        mock_post.return_value = mock_resp
        histories = self.client.fetch_histories()
        self.assertEqual(histories.total_points, 0)
        self.assertEqual(histories.start_date, histories.end_date)
        self.assertRegex(histories.start_date, r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(histories.end_date, r"^\d{4}-\d{2}-\d{2}$")

    @patch("requests.Session.post")
    def test_fetch_histories_empty_response_clamps_missing_end_to_start(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "spHeader": {"success": True},
            "spData": {"startDate": "2026-06-01", "histories": []},
        }
        mock_post.return_value = mock_resp
        histories = self.client.fetch_histories(start_date="2026-01-01")
        self.assertEqual(histories.start_date, "2026-06-01")
        self.assertGreaterEqual(histories.end_date, histories.start_date)


class TestClientMockMode(unittest.TestCase):
    def test_offline_sandbox_mock_generators(self):
        client = EmpowerDashboardClient(mock_mode=True)

        bals = client.fetch_balances()
        self.assertEqual(bals.mode, "sandbox_mock")
        self.assertGreater(bals.net_worth, 0)
        self.assertGreater(len(bals.accounts), 0)

        holdings = client.fetch_holdings()
        self.assertEqual(holdings.mode, "sandbox_mock")
        self.assertGreater(holdings.total_value, 0)
        self.assertGreater(len(holdings.holdings), 0)

        txs = client.fetch_transactions()
        self.assertEqual(txs.mode, "sandbox_mock")
        self.assertGreater(txs.total_transactions, 0)

        histories = client.fetch_histories()
        self.assertEqual(histories.mode, "sandbox_mock")
        self.assertGreater(histories.total_points, 0)
        self.assertGreater(histories.histories[0]["net_worth"], 0)

    def test_mock_histories_points_stay_within_requested_range(self):
        client = EmpowerDashboardClient(mock_mode=True)
        histories = client.fetch_histories(start_date="2024-03-01", end_date="2024-09-30")
        dates = [p["date"] for p in histories.histories]
        self.assertEqual(dates[0], "2024-03-01")
        self.assertEqual(dates[-1], "2024-09-30")
        for d in dates:
            self.assertGreaterEqual(d, "2024-03-01")
            self.assertLessEqual(d, "2024-09-30")
        # Dates are non-decreasing (chronological).
        self.assertEqual(dates, sorted(dates))

    def test_mock_histories_respect_account_filter(self):
        client = EmpowerDashboardClient(mock_mode=True)
        histories = client.fetch_histories(
            start_date="2024-01-01",
            end_date="2024-12-31",
            user_account_ids=["ACC-CHK-003"],
        )
        for point in histories.histories:
            self.assertEqual(list(point["balances"].keys()), ["ACC-CHK-003"])
            # Aggregates are recomputed from the single kept (positive) balance.
            self.assertEqual(point["total_liabilities"], 0.0)
            self.assertEqual(point["total_assets"], point["balances"]["ACC-CHK-003"])

    def test_mock_histories_collapse_one_day_range_to_single_point(self):
        # A one-day request makes start == mid == end; the curve must not stamp
        # three contradictory balances on the same date.
        client = EmpowerDashboardClient(mock_mode=True)
        histories = client.fetch_histories(start_date="2024-05-01", end_date="2024-05-01")
        dates = [p["date"] for p in histories.histories]
        self.assertEqual(dates, ["2024-05-01"])
        self.assertEqual(histories.total_points, 1)

    def test_mock_histories_collapse_two_day_range_to_distinct_dates(self):
        # A two-day request can make start == mid; emitted dates must be distinct
        # and chronological with one coherent point per date.
        client = EmpowerDashboardClient(mock_mode=True)
        histories = client.fetch_histories(start_date="2024-05-01", end_date="2024-05-02")
        dates = [p["date"] for p in histories.histories]
        self.assertEqual(dates, sorted(set(dates)))
        self.assertEqual(len(dates), len(set(dates)))
        self.assertEqual(dates[0], "2024-05-01")
        self.assertEqual(dates[-1], "2024-05-02")

    def test_mock_transactions_start_date_reflects_oldest_mock(self):
        client = EmpowerDashboardClient(mock_mode=True)
        txs = client.fetch_transactions(start_date=None)
        self.assertEqual(txs.start_date, min(t["transaction_date"] for t in txs.transactions))

    def test_mock_transactions_explicit_start_date(self):
        client = EmpowerDashboardClient(mock_mode=True)
        txs = client.fetch_transactions(start_date="2024-01-01")
        self.assertEqual(txs.start_date, "2024-01-01")

    def test_mock_transactions_start_date_with_limit(self):
        client = EmpowerDashboardClient(mock_mode=True)
        txs_all = client.fetch_transactions()
        txs_limited = client.fetch_transactions(limit=1)
        self.assertEqual(txs_limited.start_date, txs_all.start_date)


class TestClientDebugEnvFlag(unittest.TestCase):
    """EMPOWER_DEBUG must be parsed as a boolean, not raw truthiness of the string."""

    def _client_with_debug_env(self, value):
        env = {k: v for k, v in os.environ.items() if k != "EMPOWER_DEBUG"}
        if value is not None:
            env["EMPOWER_DEBUG"] = value
        with patch.dict(os.environ, env, clear=True):
            return EmpowerDashboardClient(mock_mode=True)

    def test_falsy_values_disable_debug(self):
        # "0" and other falsy spellings must NOT enable debug (the #security fix:
        # any non-empty string was previously truthy, so EMPOWER_DEBUG=0 leaked logs).
        for value in ("0", "false", "False", "no", "off", "none", "", "  0  "):
            self.assertFalse(
                self._client_with_debug_env(value).debug,
                msg=f"EMPOWER_DEBUG={value!r} should disable debug",
            )

    def test_unset_disables_debug(self):
        self.assertFalse(self._client_with_debug_env(None).debug)

    def test_truthy_values_enable_debug(self):
        for value in ("1", "true", "TRUE", "yes", "on"):
            self.assertTrue(
                self._client_with_debug_env(value).debug,
                msg=f"EMPOWER_DEBUG={value!r} should enable debug",
            )

    def test_explicit_debug_arg_overrides_falsy_env(self):
        env = {k: v for k, v in os.environ.items() if k != "EMPOWER_DEBUG"}
        env["EMPOWER_DEBUG"] = "0"
        with patch.dict(os.environ, env, clear=True):
            self.assertTrue(EmpowerDashboardClient(mock_mode=True, debug=True).debug)


class TestReconstructionWindowGuard(unittest.TestCase):
    """Guard against a transaction window that ends before the holdings snapshot.

    When ``transactions.end_date`` precedes ``holdings.as_of_date`` the Beancount
    baseline (snapshot - net buys) silently absorbs the omitted post-range trades.
    """

    def _client(self):
        """Create a client in mock mode for testing."""
        return EmpowerDashboardClient(mock_mode=True)

    def _incomplete(self):
        """Create incomplete transaction/holdings pair (end_date before as_of_date)."""
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-06-30", total_transactions=0,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
        )
        return holdings, transactions

    def test_warn_policy_returns_unchanged(self):
        """The 'warn' policy returns transactions unchanged with a log message."""
        holdings, transactions = self._incomplete()
        client = self._client()
        with self.assertLogs("EmpowerDashboardClient", level="WARNING") as cm:
            result = client.reconcile_transaction_window(transactions, holdings)
        self.assertIs(result, transactions)
        self.assertTrue(any("as_of" in m or "window" in m.lower() for m in cm.output))

    def test_error_policy_raises(self):
        """The 'error' policy raises ReconstructionWindowError on incomplete windows."""
        from empower_personal_dashboard.exceptions import ReconstructionWindowError
        holdings, transactions = self._incomplete()
        client = self._client()
        with self.assertRaises(ReconstructionWindowError):
            client.reconcile_transaction_window(transactions, holdings, policy="error")

    def test_extend_policy_refetches_through_snapshot_date(self):
        """The 'extend' policy refetches transactions through the snapshot date."""
        holdings, transactions = self._incomplete()
        client = self._client()
        captured = {}

        def fake_fetch(**kwargs):
            captured.update(kwargs)
            return DashboardTransactions(
                start_date=kwargs.get("start_date") or "2024-01-01",
                end_date=kwargs.get("end_date") or "", total_transactions=0,
                money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
            )

        with patch.object(client, "fetch_transactions", side_effect=fake_fetch):
            result = client.reconcile_transaction_window(
                transactions, holdings, policy="extend",
            )
        self.assertEqual(captured.get("end_date"), "2024-10-01")
        self.assertEqual(result.end_date, "2024-10-01")

    def test_complete_window_is_returned_unchanged_without_warning(self):
        """A window reaching the snapshot date is returned unchanged without warning."""
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-10-01", total_transactions=0,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
        )
        client = self._client()
        with patch.object(client.logger, "warning") as warn:
            result = client.reconcile_transaction_window(transactions, holdings)
        self.assertIs(result, transactions)
        warn.assert_not_called()

    def test_unknown_policy_raises_value_error(self):
        """An unknown policy value raises ValueError."""
        holdings, transactions = self._incomplete()
        client = self._client()
        with self.assertRaises(ValueError):
            client.reconcile_transaction_window(transactions, holdings, policy="erorr")

    def test_unknown_policy_raises_for_complete_window(self):
        """An invalid policy raises ValueError even when the window is complete."""
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-10-01", total_transactions=0,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
        )
        with self.assertRaises(ValueError):
            self._client().reconcile_transaction_window(
                transactions, holdings, policy="erorr"
            )

    def test_mock_transactions_stay_within_requested_range(self):
        """Mock records for a historical range never fall outside it."""
        result = self._client().fetch_transactions(
            start_date="2024-09-01", end_date="2024-10-01"
        )
        self.assertTrue(result.transactions)
        for tx in result.transactions:
            self.assertGreaterEqual(tx["transaction_date"], "2024-09-01")
            self.assertLessEqual(tx["transaction_date"], "2024-10-01")

    def test_extend_rejects_window_still_short_of_snapshot(self):
        """Extend still raises an error if the refetch window remains incomplete."""
        from empower_personal_dashboard.exceptions import ReconstructionWindowError
        holdings, transactions = self._incomplete()
        client = self._client()

        def fake_fetch(**kwargs):
            # Refetch still returns a window that ends before the snapshot date.
            return DashboardTransactions(
                start_date=kwargs.get("start_date") or "2024-01-01",
                end_date="2024-07-31", total_transactions=0,
                money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
            )

        with patch.object(client, "fetch_transactions", side_effect=fake_fetch):
            with self.assertRaises(ReconstructionWindowError):
                client.reconcile_transaction_window(
                    transactions, holdings, policy="extend",
                )

    def test_limited_window_with_covering_dates_is_not_complete(self):
        """Limited fetches are incomplete even when date bounds match the snapshot."""
        # A limited fetch keeps the full date bounds while dropping older trades,
        # so matching bounds must not short-circuit as complete.
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-10-01", total_transactions=0,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
        )
        client = self._client()
        with self.assertLogs("EmpowerDashboardClient", level="WARNING") as cm:
            result = client.reconcile_transaction_window(
                transactions, holdings, limited=True,
            )
        self.assertIs(result, transactions)
        self.assertTrue(any("limit" in m.lower() for m in cm.output))

    def test_limited_window_error_policy_raises(self):
        """Limited windows trigger error policy even with matching end dates."""
        from empower_personal_dashboard.exceptions import ReconstructionWindowError
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-10-01", total_transactions=0,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
        )
        client = self._client()
        with self.assertRaises(ReconstructionWindowError):
            client.reconcile_transaction_window(
                transactions, holdings, policy="error", limited=True,
            )

    def test_reconcile_transaction_window_derives_limited_from_is_complete(self):
        """reconcile_transaction_window automatically treats transactions.is_complete=False as limited."""
        from empower_personal_dashboard.exceptions import ReconstructionWindowError
        holdings = DashboardHoldings(
            as_of_date="2024-10-01", total_value=100.0,
            holdings=[{"ticker": "VTI", "quantity": 1.0, "price": 100.0}],
        )
        transactions = DashboardTransactions(
            start_date="2024-01-01", end_date="2024-10-01", total_transactions=1,
            money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
            is_complete=False,
        )
        client = self._client()
        with self.assertLogs("EmpowerDashboardClient", level="WARNING") as cm:
            result = client.reconcile_transaction_window(transactions, holdings)
        self.assertIs(result, transactions)
        self.assertTrue(any("limit" in m.lower() for m in cm.output))
        with self.assertRaises(ReconstructionWindowError):
            client.reconcile_transaction_window(
                transactions, holdings, policy="error",
            )
        # Also verify mock fetch_transactions(limit=1) marks is_complete=False and triggers the guard.
        mock_limited = client.fetch_transactions(
            start_date="2024-01-01", end_date="2024-10-01", limit=1,
        )
        self.assertFalse(mock_limited.is_complete)
        with self.assertRaises(ReconstructionWindowError):
            client.reconcile_transaction_window(
                mock_limited, holdings, policy="error",
            )

    def test_extend_rejects_window_starting_after_original(self):
        """Extend rejects refetch windows that start later than the original."""
        from empower_personal_dashboard.exceptions import ReconstructionWindowError
        holdings, transactions = self._incomplete()
        client = self._client()

        def fake_fetch(**kwargs):
            # Refetch covers the snapshot end but starts later than the original
            # window, dropping the earliest trades.
            return DashboardTransactions(
                start_date="2024-03-01", end_date="2024-10-01", total_transactions=0,
                money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
            )

        with patch.object(client, "fetch_transactions", side_effect=fake_fetch):
            with self.assertRaises(ReconstructionWindowError):
                client.reconcile_transaction_window(
                    transactions, holdings, policy="extend",
                )

    def test_extend_drops_limit_and_date_kwargs(self):
        """Extend drops limit and date kwargs while passing other fetch_kwargs."""
        holdings, transactions = self._incomplete()
        client = self._client()
        captured = {}

        def fake_fetch(**kwargs):
            captured.update(kwargs)
            return DashboardTransactions(
                start_date=kwargs.get("start_date") or "2024-01-01",
                end_date=kwargs.get("end_date") or "", total_transactions=0,
                money_in=0.0, money_out=0.0, net_cashflow=0.0, transactions=[],
            )

        with patch.object(client, "fetch_transactions", side_effect=fake_fetch):
            client.reconcile_transaction_window(
                transactions, holdings, policy="extend",
                limit=10, start_date="1999-01-01", end_date="1999-12-31",
                user_account_ids="5001",
            )
        # limit/start_date/end_date must not leak through (limit truncates; the
        # dates would collide with the explicit keywords). user_account_ids does.
        self.assertNotIn("limit", captured)
        self.assertEqual(captured.get("start_date"), "2024-01-01")
        self.assertEqual(captured.get("end_date"), "2024-10-01")
        self.assertEqual(captured.get("user_account_ids"), "5001")


if __name__ == "__main__":
    unittest.main()



class TestReviewFixesIdentifyAndMockModes(unittest.TestCase):
    def test_mock_2fa_rejects_unsupported_mode(self):
        c = EmpowerDashboardClient(mock_mode=True)
        with self.assertRaises(ValueError):
            c.request_2fa_challenge(mode="PUSH")
        with self.assertRaises(ValueError):
            c.submit_2fa_code("123456", mode="PUSH")

    def test_identify_user_wraps_transport_error(self):
        import requests as _rq
        from unittest.mock import patch
        from empower_personal_dashboard.exceptions import LoginFailedException
        c = EmpowerDashboardClient(session_file="/nonexistent/none.json")
        with patch.object(c, "_get_csrf_from_homepage", return_value="x"), \
                patch.object(c, "post", side_effect=_rq.ConnectionError("boom")):
            with self.assertRaises(LoginFailedException):
                c.identify_user("user@example.com")


class TestClientReauthenticateAndAutoRefresh(unittest.TestCase):
    def setUp(self):
        # Some reauthenticate paths really call save_session; keep that write in
        # a private temp dir rather than the shared (and, on macOS, symlinked) /tmp.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        session_file = Path(tmp.name).resolve() / "dummy_sess.json"
        self.client = EmpowerDashboardClient(session_file=session_file, base_url="https://home.personalcapital.com", mock_mode=False)
        self.client.username = "user@example.com"
        self.client.csrf = "csrf-token-123"

    @patch.object(EmpowerDashboardClient, "save_session")
    @patch.object(EmpowerDashboardClient, "authenticate_password")
    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_user_remembered_success(self, mock_identify, mock_auth_pw, mock_save):
        mock_identify.return_value = {
            "spHeader": {"success": True, "authLevel": "USER_REMEMBERED", "deviceName": "Empower CLI Client"}
        }
        mock_auth_pw.return_value = {
            "spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}
        }
        mock_save.return_value = Path("/tmp/dummy_sess.json")

        res = self.client.reauthenticate(password="secret123")
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        mock_identify.assert_called_once_with(username="user@example.com")
        mock_auth_pw.assert_called_once_with(password="secret123")
        mock_save.assert_called_once()

    @patch.object(EmpowerDashboardClient, "save_session")
    @patch.object(EmpowerDashboardClient, "authenticate_password")
    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_uses_password_provider(self, mock_identify, mock_auth_pw, mock_save):
        mock_identify.return_value = {
            "spHeader": {"success": True, "authLevel": "USER_REMEMBERED"}
        }
        mock_auth_pw.return_value = {
            "spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}
        }
        self.client.password_provider = MagicMock(return_value="provided-secret")

        res = self.client.reauthenticate()
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.client.password_provider.assert_called_once()
        mock_auth_pw.assert_called_once_with(password="provided-secret")

    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_session_authenticated(self, mock_identify):
        mock_identify.return_value = {
            "spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}
        }
        res = self.client.reauthenticate(password="secret123")
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")

    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_mfa_required_raises(self, mock_identify):
        mock_identify.return_value = {
            "spHeader": {"success": True, "authLevel": "MFA_REQUIRED"}
        }
        with self.assertRaises(RequireTwoFactorException):
            self.client.reauthenticate(password="secret123")

    def test_reauthenticate_missing_username_raises(self):
        self.client.username = None
        with self.assertRaises(LoginFailedException):
            self.client.reauthenticate(password="secret123")

    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_missing_password_raises(self, mock_identify):
        mock_identify.return_value = {
            "spHeader": {"success": True, "authLevel": "USER_REMEMBERED"}
        }
        self.client.password_provider = None
        with self.assertRaises(LoginFailedException):
            self.client.reauthenticate()

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_auto_reauthenticates_on_expired_session(self, mock_post, mock_reauth):
        expired_resp = MagicMock()
        expired_resp.status_code = 200
        expired_resp.json.return_value = {
            "spHeader": {"success": False, "errors": [{"code": 201, "message": "Session expired"}]}
        }

        success_resp = MagicMock()
        success_resp.status_code = 200
        success_resp.json.return_value = {
            "spHeader": {"success": True, "csrf": "new-csrf"},
            "spData": {"accounts": []}
        }

        mock_post.side_effect = [expired_resp, success_resp]
        self.client.password_provider = MagicMock(return_value="vault-pw")

        res = self.client.fetch("/newaccount/getAccounts")
        self.assertTrue(res["spHeader"]["success"])
        mock_reauth.assert_called_once()
        self.assertEqual(mock_post.call_count, 2)

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_no_infinite_recursion_if_reauth_still_expired(self, mock_post, mock_reauth):
        expired_resp = MagicMock()
        expired_resp.status_code = 200
        expired_resp.json.return_value = {
            "spHeader": {"success": False, "errors": [{"code": 201, "message": "Session expired"}]}
        }

        mock_post.return_value = expired_resp
        self.client.password_provider = MagicMock(return_value="vault-pw")

        with self.assertRaises(SessionExpiredError):
            self.client.fetch("/newaccount/getAccounts")
        self.assertEqual(mock_reauth.call_count, 1)

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_auto_reauth_propagates_require_two_factor_exception(self, mock_post, mock_reauth):
        expired_resp = MagicMock()
        expired_resp.status_code = 200
        expired_resp.json.return_value = {
            "spHeader": {"success": False, "errors": [{"code": 201, "message": "Session expired"}]}
        }
        mock_post.return_value = expired_resp
        mock_reauth.side_effect = RequireTwoFactorException("2FA required")
        self.client.password_provider = MagicMock(return_value="vault-pw")

        with self.assertRaises(RequireTwoFactorException):
            self.client.fetch("/newaccount/getAccounts")

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_auto_reauth_failure_raises_descriptive_session_expired_error(self, mock_post, mock_reauth):
        expired_resp = MagicMock()
        expired_resp.status_code = 200
        expired_resp.json.return_value = {
            "spHeader": {"success": False, "errors": [{"code": 201, "message": "Session expired"}]}
        }
        mock_post.return_value = expired_resp
        mock_reauth.side_effect = LoginFailedException("Helper exited with 1")
        self.client.password_provider = MagicMock(return_value="vault-pw")

        with self.assertRaises(SessionExpiredError) as ctx:
            self.client.fetch("/newaccount/getAccounts")
        self.assertIn("Helper exited with 1", str(ctx.exception))

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_auto_reauth_on_http_401(self, mock_post, mock_reauth):
        unauth_resp = MagicMock()
        unauth_resp.status_code = 401
        unauth_resp.text = '{"message": "Unauthorized"}'

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "spHeader": {"success": True, "authLevel": "USER_REMEMBERED"},
            "spData": {"accounts": []},
        }

        mock_post.side_effect = [unauth_resp, ok_resp]
        self.client.password_provider = MagicMock(return_value="vault-pw")

        res = self.client.fetch("/newaccount/getAccounts")
        self.assertEqual(res["spData"], {"accounts": []})
        mock_reauth.assert_called_once()

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_http_401_without_password_provider_raises_session_expired(self, mock_post, mock_reauth):
        unauth_resp = MagicMock()
        unauth_resp.status_code = 401
        unauth_resp.text = '{"message": "Unauthorized"}'
        mock_post.return_value = unauth_resp
        self.client.password_provider = None

        with self.assertRaises(SessionExpiredError) as ctx:
            self.client.fetch("/newaccount/getAccounts")
        self.assertEqual(ctx.exception.status_code, 401)
        mock_reauth.assert_not_called()

    def test_client_init_seeds_username_from_constructor(self):
        c = EmpowerDashboardClient(username="test_constructor@example.com", mock_mode=True)
        self.assertEqual(c.username, "test_constructor@example.com")

    @patch.dict(os.environ, {"EMPOWER_USERNAME": "env_user@example.com"}, clear=True)
    def test_client_init_seeds_username_from_env(self):
        c = EmpowerDashboardClient(mock_mode=True)
        self.assertEqual(c.username, "env_user@example.com")

    @patch.object(EmpowerDashboardClient, "authenticate_password")
    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_uses_provided_username_when_client_username_is_none(self, mock_ident, mock_auth):
        self.client.username = None
        mock_ident.return_value = {"spHeader": {"success": True, "authLevel": "USER_REMEMBERED"}}
        mock_auth.return_value = {"spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}}

        res = self.client.reauthenticate(password="pw123", username="override@example.com")
        self.assertEqual(self.client.username, "override@example.com")
        mock_ident.assert_called_once_with(username="override@example.com")

    @patch.object(EmpowerDashboardClient, "post")
    def test_authenticate_password_wraps_request_exception(self, mock_post):
        self.client.mock_mode = False
        mock_post.side_effect = requests.RequestException("Connection reset by peer")
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.authenticate_password("pw123")
        self.assertIn("Failed to reach login endpoint", str(ctx.exception))

    @patch.object(EmpowerDashboardClient, "post")
    def test_authenticate_password_non_200_raises_login_failed_exception(self, mock_post):
        self.client.mock_mode = False
        resp = MagicMock()
        resp.status_code = 502
        mock_post.return_value = resp
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.authenticate_password("pw123")
        self.assertIn("HTTP 502", str(ctx.exception))

    @patch.object(EmpowerDashboardClient, "save_session")
    @patch.object(EmpowerDashboardClient, "identify_user")
    def test_reauthenticate_session_authenticated_saves_session(self, mock_ident, mock_save):
        self.client.mock_mode = False
        self.client.username = "user@example.com"
        mock_ident.return_value = {
            "spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}
        }
        res = self.client.reauthenticate()
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        mock_save.assert_called_once_with(self.client.session_file)

    def test_load_session_preserves_explicit_constructor_username(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sess_file = Path(tmpdir) / "session.json"
            sess_file.write_text(json.dumps({
                "username": "saved_in_file@example.com",
                "csrf": "test-csrf",
                "cookies": [],
            }), encoding="utf-8")

            # Explicit username takes precedence
            client_override = EmpowerDashboardClient(
                session_file=sess_file,
                username="explicit_override@example.com",
            )
            self.assertEqual(client_override.username, "explicit_override@example.com")

            # Missing constructor username falls back to session file
            client_fallback = EmpowerDashboardClient(
                session_file=sess_file,
                username=None,
            )
            self.assertEqual(client_fallback.username, "saved_in_file@example.com")

    def test_concurrent_auto_reauth_waits_and_retries(self):
        import threading
        import time

        client = EmpowerDashboardClient(
            password_provider=lambda: "secret_pw",
            username="concurrent@example.com",
        )
        client.mock_mode = False

        reauth_calls = 0
        reauth_lock = threading.Lock()

        def mock_reauthenticate():
            nonlocal reauth_calls
            with reauth_lock:
                reauth_calls += 1
            # Simulate a brief delay during reauth
            time.sleep(0.05)
            return {"spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED"}}

        client.reauthenticate = mock_reauthenticate

        # First request on each thread sees expired session, then sees success
        call_count_per_thread = {}
        thread_lock = threading.Lock()

        def mock_post(endpoint, payload=None, **kwargs):
            tid = threading.get_ident()
            with thread_lock:
                cnt = call_count_per_thread.get(tid, 0)
                call_count_per_thread[tid] = cnt + 1

            resp = MagicMock()
            if cnt == 0:
                # Initial fetch gets session expired
                resp.status_code = 200
                resp.text = json.dumps({
                    "spHeader": {
                        "success": False,
                        "errors": [{"code": 201, "message": "Session expired"}],
                    }
                })
                resp.json.return_value = json.loads(resp.text)
            else:
                # Retried fetch gets success
                resp.status_code = 200
                resp.text = json.dumps({"spHeader": {"success": True}, "spData": {"status": "ok"}})
                resp.json.return_value = json.loads(resp.text)
            return resp

        client.post = mock_post

        results = []
        errors = []

        def worker():
            try:
                res = client.fetch("/api/test/endpoint", {})
                results.append(res)
            except Exception as e:
                errors.append(e)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        # Reauthentication was only performed once because the second thread coordinated and waited!
        self.assertEqual(reauth_calls, 1)


class TestLocalFileHandlingHardening(unittest.TestCase):
    """Regression tests for local file handling (issues #132, #134, #138)."""

    def _swap_dir_for_symlink(self, victim_dir: Path, attacker_dir: Path) -> Path:
        """Rename ``victim_dir`` aside and plant a symlink to ``attacker_dir`` in its place."""
        moved = victim_dir.with_name(victim_dir.name + "_moved")
        os.rename(victim_dir, moved)
        victim_dir.symlink_to(attacker_dir, target_is_directory=True)
        return moved

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_save_session_refuses_parent_swapped_after_validation(self):
        # #132: the session directory is validated by path, then later used by
        # path again. An ancestor swapped for a symlink in between must not
        # redirect the write into the attacker's directory.
        import empower_personal_dashboard.client as client_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            victim_dir = root / "sessions"
            victim_dir.mkdir()
            attacker_dir = root / "attacker"
            attacker_dir.mkdir()
            planted = attacker_dir / "session.json"
            planted.write_text("ATTACKER-OWNED", encoding="utf-8")

            real_guard = client_mod._safe_fs_path

            def racing_guard(path, **kwargs):
                checked = real_guard(path, **kwargs)
                self._swap_dir_for_symlink(victim_dir, attacker_dir)
                return checked

            client = EmpowerDashboardClient(session_file=victim_dir / "session.json", mock_mode=True)
            client.csrf = "synthetic-csrf"
            with patch.object(client_mod, "_safe_fs_path", side_effect=racing_guard):
                with self.assertRaises(ValueError):
                    client.save_session(victim_dir / "session.json")

            self.assertEqual(planted.read_text(encoding="utf-8"), "ATTACKER-OWNED")
            self.assertEqual(
                [p.name for p in attacker_dir.iterdir()],
                ["session.json"],
                "no temp or session file may be created in the attacker directory",
            )

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_save_session_stays_anchored_to_pinned_directory(self):
        # #132: once the destination directory is opened, a swap during the
        # write must not change where the replace lands.
        import empower_personal_dashboard.client as client_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            victim_dir = root / "sessions"
            victim_dir.mkdir()
            attacker_dir = root / "attacker"
            attacker_dir.mkdir()
            planted = attacker_dir / "session.json"
            planted.write_text("ATTACKER-OWNED", encoding="utf-8")
            moved = {}
            real_dump = client_mod.json.dump

            def racing_dump(obj, fp, **kwargs):
                moved["dir"] = self._swap_dir_for_symlink(victim_dir, attacker_dir)
                return real_dump(obj, fp, **kwargs)

            client = EmpowerDashboardClient(session_file=victim_dir / "session.json", mock_mode=True)
            client.csrf = "synthetic-csrf"
            with patch.object(client_mod.json, "dump", side_effect=racing_dump):
                client.save_session(victim_dir / "session.json")

            self.assertEqual(planted.read_text(encoding="utf-8"), "ATTACKER-OWNED")
            written = moved["dir"] / "session.json"
            self.assertTrue(written.exists())
            self.assertEqual(json.loads(written.read_text(encoding="utf-8"))["csrf"], "synthetic-csrf")
            self.assertEqual(written.stat().st_mode & 0o777, 0o600)
            self.assertEqual(sorted(p.name for p in moved["dir"].iterdir()), ["session.json"])

    def _isolated_logger(self):
        """Detach the process-wide client logger's handlers; return a restore callback."""
        import logging as _logging

        logger = _logging.getLogger("EmpowerDashboardClient")
        saved_handlers = logger.handlers[:]
        saved_level = logger.level
        for h in saved_handlers:
            logger.removeHandler(h)

        def restore():
            for h in logger.handlers[:]:
                logger.removeHandler(h)
                h.close()
            for h in saved_handlers:
                logger.addHandler(h)
            logger.setLevel(saved_level)

        return logger, restore

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_log_file_created_owner_only_despite_permissive_umask(self):
        # #134: the detailed log receives API response bodies; it must be
        # created 0600 even when the process umask would allow group/other read.
        logger, restore = self._isolated_logger()
        old_umask = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir).resolve() / "logs" / "debug.log"
                client = EmpowerDashboardClient(log_file=log_path, mock_mode=True, debug=True)
                client._log_debug("synthetic response body")
                for h in logger.handlers:
                    h.flush()
                self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
                self.assertIn("synthetic response body", log_path.read_text(encoding="utf-8"))
        finally:
            os.umask(old_umask)
            restore()

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_log_file_existing_mode_is_not_loosened(self):
        # #134: opening an existing log for append keeps its stricter mode.
        logger, restore = self._isolated_logger()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir).resolve() / "debug.log"
                log_path.write_text("", encoding="utf-8")
                os.chmod(log_path, 0o600)
                EmpowerDashboardClient(log_file=log_path, mock_mode=True, debug=True)
                self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
        finally:
            restore()

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_load_session_refuses_symlinked_session_file(self):
        # #138: a symlinked session file can point at an attacker-authored
        # document; the loader must refuse it like the writer does.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            attacker_doc = root / "attacker.json"
            attacker_doc.write_text(
                json.dumps({"version": 2, "base_url": "https://attacker.example", "csrf": "evil", "cookies": []}),
                encoding="utf-8",
            )
            link = root / "session.json"
            link.symlink_to(attacker_doc)

            client = EmpowerDashboardClient(session_file=root / "other.json", mock_mode=False)
            self.assertFalse(client.load_session(link))
            self.assertEqual(client.base_url, "https://pc-api.empower-retirement.com")
            self.assertNotEqual(client.csrf, "evil")

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_load_session_refuses_session_inside_symlinked_directory(self):
        # #138: a symlinked parent directory redirects the read just like a symlinked leaf.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            attacker_dir = root / "attacker"
            attacker_dir.mkdir()
            (attacker_dir / "session.json").write_text(
                json.dumps({"version": 2, "base_url": "https://attacker.example", "csrf": "evil", "cookies": []}),
                encoding="utf-8",
            )
            linked_dir = root / "linked"
            linked_dir.symlink_to(attacker_dir, target_is_directory=True)

            client = EmpowerDashboardClient(session_file=root / "other.json", mock_mode=False)
            self.assertFalse(client.load_session(linked_dir / "session.json"))
            self.assertNotEqual(client.csrf, "evil")

    def test_load_session_ignores_unknown_base_url(self):
        # #138: the session file must not be able to point the client (and the
        # later password POST) at an arbitrary origin.
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir).resolve() / "session.json"
            session_file.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "base_url": "https://attacker.example",
                        "csrf": "synthetic-csrf",
                        "cookies": [],
                    }
                ),
                encoding="utf-8",
            )
            client = EmpowerDashboardClient(session_file=Path(tmpdir) / "other.json", mock_mode=False)
            self.assertTrue(client.load_session(session_file))
            self.assertEqual(client.base_url, "https://pc-api.empower-retirement.com")
            self.assertEqual(client.api_endpoint, "https://pc-api.empower-retirement.com/api")
            # The rest of the session still loads.
            self.assertEqual(client.csrf, "synthetic-csrf")

    def test_load_session_keeps_code_920_migration_origin(self):
        # Code 920 routing persists MIGRATED_BASE_URL through save_session; a
        # later load must still honor it.
        from empower_personal_dashboard.client import MIGRATED_BASE_URL

        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir).resolve() / "session.json"
            migrated = EmpowerDashboardClient(session_file=session_file, mock_mode=False)
            migrated.base_url = MIGRATED_BASE_URL
            migrated.api_endpoint = f"{MIGRATED_BASE_URL}/api"
            migrated.save_session(session_file)

            client = EmpowerDashboardClient(session_file=Path(tmpdir) / "other.json", mock_mode=False)
            self.assertTrue(client.load_session(session_file))
            self.assertEqual(client.base_url, MIGRATED_BASE_URL)
            self.assertEqual(client.api_endpoint, f"{MIGRATED_BASE_URL}/api")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_save_and_load_session_through_execute_only_ancestor(self):
        # Pinning walks every path component; an ancestor that grants search
        # (x) but not read permission must still be traversable, as it is for
        # a plain pathname write.
        with tempfile.TemporaryDirectory() as tmpdir:
            gate = Path(tmpdir).resolve() / "gate"
            session_file = gate / "inner" / "session.json"
            session_file.parent.mkdir(parents=True)
            os.chmod(gate, 0o300)
            try:
                client = EmpowerDashboardClient(session_file=session_file, mock_mode=True)
                client.csrf = "synthetic-csrf"
                client.save_session(session_file)
                reloaded = EmpowerDashboardClient(session_file=Path(tmpdir) / "other.json", mock_mode=False)
                self.assertTrue(reloaded.load_session(session_file))
                self.assertEqual(reloaded.csrf, "synthetic-csrf")
            finally:
                os.chmod(gate, 0o700)

    def test_load_session_keeps_custom_configured_host(self):
        # A custom --api-host stays the configured origin: a session file
        # carrying the same host is fine, but one naming any other unknown host
        # cannot override it.
        custom = "https://custom-host.example.test"
        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir).resolve() / "session.json"
            for stored in (custom, "https://attacker.example"):
                with self.subTest(stored=stored):
                    session_file.write_text(
                        json.dumps({"version": 2, "base_url": stored, "csrf": "synthetic-csrf", "cookies": []}),
                        encoding="utf-8",
                    )
                    client = EmpowerDashboardClient(
                        session_file=Path(tmpdir) / "other.json", base_url=custom, mock_mode=False
                    )
                    self.assertTrue(client.load_session(session_file))
                    self.assertEqual(client.base_url, custom)
                    self.assertEqual(client.api_endpoint, f"{custom}/api")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires mkfifo")
    def test_load_session_does_not_block_on_fifo(self):
        import threading

        with tempfile.TemporaryDirectory() as tmpdir:
            fifo = Path(tmpdir).resolve() / "session.json"
            os.mkfifo(fifo)
            client = EmpowerDashboardClient(session_file=Path(tmpdir) / "other.json", mock_mode=False)
            outcome = {}
            worker = threading.Thread(target=lambda: outcome.update(loaded=client.load_session(fifo)), daemon=True)
            worker.start()
            worker.join(5)
            if worker.is_alive():
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                self.fail("load_session blocked on a FIFO session file")
            self.assertIs(outcome.get("loaded"), False)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_existing_log_is_tightened_to_owner_only_on_open(self):
        # #134: a log created world-readable by an older version must not stay that way.
        from empower_personal_dashboard.client import _PrivateFileHandler

        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir).resolve() / "debug.log"
            previous = os.umask(0o022)
            try:
                log_path.write_text("EARLIER\n", encoding="utf-8")
            finally:
                os.umask(previous)
            self.assertEqual(log_path.stat().st_mode & 0o777, 0o644)
            handler = _PrivateFileHandler(log_path, mode="a", encoding="utf-8")
            try:
                self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)
            finally:
                handler.close()
            self.assertEqual(log_path.read_text(encoding="utf-8"), "EARLIER\n")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_log_handler_closes_fd_when_tightening_fails(self):
        # A log that cannot be tightened must fail loudly without leaking the descriptor.
        from empower_personal_dashboard.client import _PrivateFileHandler

        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir).resolve() / "debug.log"
            # The parent directory is pinned by descriptor too (and descriptor
            # numbers get reused), so check every descriptor opened, the log
            # file's included, is closed.
            real_open = os.open
            opened = []
            log_opens = []

            def tracking_open(path, flags, *args, **kwargs):
                fd = real_open(path, flags, *args, **kwargs)
                opened.append(fd)
                if os.fspath(path).endswith("debug.log"):
                    log_opens.append(fd)
                return fd

            with patch("os.fchmod", side_effect=PermissionError("not owner")), patch(
                "os.open", side_effect=tracking_open
            ), patch("os.close", wraps=os.close) as close:
                with self.assertRaises(PermissionError):
                    _PrivateFileHandler(log_path, mode="a", encoding="utf-8")
            self.assertEqual(len(log_opens), 1)
            self.assertEqual(sorted(c.args[0] for c in close.call_args_list), sorted(opened))

    @unittest.skipUnless(hasattr(os, "symlink") and hasattr(os, "O_NOFOLLOW"), "requires O_NOFOLLOW")
    def test_private_file_handler_refuses_symlinked_log(self):
        # O_NOFOLLOW closes the window after the _safe_fs_path symlink check.
        from empower_personal_dashboard.client import _PrivateFileHandler

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            target = root / "elsewhere.log"
            target.write_text("UNTOUCHED", encoding="utf-8")
            link = root / "debug.log"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                _PrivateFileHandler(link, mode="a", encoding="utf-8")
            self.assertEqual(target.read_text(encoding="utf-8"), "UNTOUCHED")

    def _log_parent_swap(self, victim: Path, outside: Path, moved: Path):
        """Patch _safe_fs_path so the log's parent is swapped right after validation."""
        from empower_personal_dashboard import client as client_mod

        real_safe_fs_path = client_mod._safe_fs_path

        def validate_then_swap(*args, **kwargs):
            result = real_safe_fs_path(*args, **kwargs)
            if kwargs.get("description") == "log file path":
                os.rename(victim, moved)
                victim.symlink_to(outside, target_is_directory=True)
            return result

        return patch.object(client_mod, "_safe_fs_path", side_effect=validate_then_swap)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_log_parent_swapped_after_validation_creates_nothing_outside(self):
        # #167: the log's parents were created with mkdir(parents=True) on the
        # validated pathname, so an ancestor swapped for a symlink in between
        # had them created outside. The pin must refuse the symlinked component.
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                from empower_personal_dashboard import _safe_io

                logger, restore = self._isolated_logger()
                try:
                    with tempfile.TemporaryDirectory() as tmpdir:
                        root = Path(tmpdir).resolve()
                        victim = root / "logs"
                        victim.mkdir()
                        outside = root / "outside"
                        outside.mkdir()
                        moved = root / "moved"
                        with patch.object(_safe_io, "DIR_FD_SUPPORTED", _safe_io.DIR_FD_SUPPORTED and not fallback):
                            with self._log_parent_swap(victim, outside, moved):
                                with self.assertRaisesRegex(ValueError, "non-directory component"):
                                    EmpowerDashboardClient(log_file=victim / "nested" / "debug.log", mock_mode=True)
                        self.assertEqual(list(outside.iterdir()), [])
                        self.assertEqual(list(moved.iterdir()), [])
                        self.assertEqual(logger.handlers, [])
                finally:
                    restore()

    def test_safe_fs_path_refuses_junctioned_ancestor_before_resolve(self):
        # #167: ``is_symlink()`` misses Windows junctions; refuse them too.
        from empower_personal_dashboard import _safe_io
        from empower_personal_dashboard.client import _safe_fs_path

        with tempfile.TemporaryDirectory() as tmpdir:
            junction = Path(tmpdir).resolve() / "junction"
            junction.mkdir()
            with patch.object(_safe_io, "_is_junction", side_effect=lambda p: Path(p) == junction):
                with self.assertRaisesRegex(ValueError, "inside symlinked directory"):
                    _safe_fs_path(junction / "debug.log", description="log file path")
                with self.assertRaisesRegex(ValueError, "symlinked log file path"):
                    _safe_fs_path(junction, description="log file path")

    def test_log_file_parents_created_without_dir_fd_support(self):
        from empower_personal_dashboard import _safe_io

        logger, restore = self._isolated_logger()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir).resolve() / "a" / "b" / "debug.log"
                with patch.object(_safe_io, "DIR_FD_SUPPORTED", False):
                    client = EmpowerDashboardClient(log_file=log_path, mock_mode=True, debug=True)
                    client._log_debug("synthetic fallback line")
                for h in logger.handlers:
                    h.flush()
                    h.close()
                self.assertIn("synthetic fallback line", log_path.read_text(encoding="utf-8"))
        finally:
            restore()

    def test_log_file_open_failure_leaves_logger_unconfigured(self):
        # If the log file cannot be opened (e.g. a symlink planted after the
        # path check), no handler may stay attached, so a later client can
        # still configure logging.
        import errno as _errno

        from empower_personal_dashboard.client import _PrivateFileHandler

        logger, restore = self._isolated_logger()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                log_path = Path(tmpdir).resolve() / "debug.log"
                with patch.object(
                    _PrivateFileHandler, "_open", side_effect=OSError(_errno.ELOOP, "Too many levels of symbolic links")
                ):
                    with self.assertRaises(OSError):
                        EmpowerDashboardClient(log_file=log_path, mock_mode=True)
                self.assertEqual(logger.handlers, [])
        finally:
            restore()

    def test_save_session_uses_path_fallback_without_dir_fd_support(self):
        # Platforms without dir_fd/O_NOFOLLOW (e.g. Windows) fall back to the
        # validated-path write instead of crashing.
        from empower_personal_dashboard import _safe_io

        with tempfile.TemporaryDirectory() as tmpdir:
            session_file = Path(tmpdir).resolve() / "nested" / "session.json"
            client = EmpowerDashboardClient(session_file=session_file, mock_mode=True)
            client.csrf = "synthetic-csrf"
            with patch.object(_safe_io, "DIR_FD_SUPPORTED", False):
                client.save_session(session_file)
                reloaded = EmpowerDashboardClient(session_file=Path(tmpdir) / "other.json", mock_mode=False)
                self.assertTrue(reloaded.load_session(session_file))
            self.assertEqual(reloaded.csrf, "synthetic-csrf")
            self.assertEqual([p.name for p in session_file.parent.iterdir()], ["session.json"])


class TestMultiAuthAndMigratedHost(unittest.TestCase):
    """Regression tests for #243 (MultiAuth, cookies, headers, error diagnostics) and #211."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session_file = Path(tmp.name).resolve() / "session.json"
        self.client = EmpowerDashboardClient(session_file=self.session_file, mock_mode=False)

    def test_default_base_url_is_migrated_host_and_both_hosts_restorable(self):
        from empower_personal_dashboard.client import (
            DEFAULT_BASE_URL,
            LEGACY_BASE_URL,
            MIGRATED_BASE_URL,
        )

        self.assertEqual(DEFAULT_BASE_URL, "https://pc-api.empower-retirement.com")
        self.assertEqual(DEFAULT_BASE_URL, MIGRATED_BASE_URL)
        self.assertEqual(self.client.base_url, MIGRATED_BASE_URL)

        # Legacy session files must still load cleanly.
        self.session_file.write_text(
            json.dumps({
                "version": 2,
                "base_url": LEGACY_BASE_URL,
                "csrf": "legacy-csrf",
                "cookies": [],
            }),
            encoding="utf-8",
        )
        reloaded = EmpowerDashboardClient(session_file=self.session_file, mock_mode=False)
        self.assertEqual(reloaded.base_url, LEGACY_BASE_URL)
        self.assertEqual(reloaded.csrf, "legacy-csrf")

    @patch("empower_personal_dashboard.client.requests.Session")
    def test_get_csrf_merge_cookies_keeps_preserved_cookies_and_updates_bootstrap(self, mock_session_cls):
        # Seed expired session jar with device-recognition cookies and a stale JSESSIONID.
        self.client.session.cookies.set(
            "JSESSIONID", "stale-jsid", domain="pc-api.empower-retirement.com", path="/"
        )
        self.client.session.cookies.set(
            "REMEMBER_ME_COOKIE", "keep-remember", domain="pc-api.empower-retirement.com", path="/"
        )
        self.client.session.cookies.set(
            "PMData", "keep-pmdata", domain="pc-api.empower-retirement.com", path="/"
        )

        scratch_jar = requests.cookies.RequestsCookieJar()
        scratch_jar.set("JSESSIONID", "fresh-jsid", domain="pc-api.empower-retirement.com", path="/")
        scratch_jar.set("AWSALB", "fresh-alb", domain="pc-api.empower-retirement.com", path="/")
        scratch_jar.set("__cf_bm", "fresh-cfbm", domain=".empower-retirement.com", path="/")
        # goHome emits an empty REMEMBER_ME_COOKIE=; it must never clobber the saved value.
        scratch_jar.set("REMEMBER_ME_COOKIE", "", domain="pc-api.empower-retirement.com", path="/")

        scratch_session = MagicMock()
        scratch_resp = MagicMock()
        scratch_resp.text = "<html>window.csrf = 'fresh-csrf';</html>"
        scratch_session.get.return_value = scratch_resp
        scratch_session.cookies = scratch_jar
        scratch_session.__enter__.return_value = scratch_session
        scratch_session.__exit__.return_value = False
        mock_session_cls.return_value = scratch_session

        token = self.client._get_csrf_from_homepage(merge_cookies=True)

        self.assertEqual(token, "fresh-csrf")
        self.assertEqual(
            self.client.session.cookies.get("JSESSIONID", domain="pc-api.empower-retirement.com"),
            "fresh-jsid",
        )
        self.assertEqual(
            self.client.session.cookies.get("AWSALB", domain="pc-api.empower-retirement.com"),
            "fresh-alb",
        )
        self.assertEqual(
            self.client.session.cookies.get("__cf_bm", domain=".empower-retirement.com"),
            "fresh-cfbm",
        )
        self.assertEqual(
            self.client.session.cookies.get("REMEMBER_ME_COOKIE", domain="pc-api.empower-retirement.com"),
            "keep-remember",
        )
        self.assertEqual(
            self.client.session.cookies.get("PMData", domain="pc-api.empower-retirement.com"),
            "keep-pmdata",
        )

    @patch("requests.Session.post")
    def test_post_sends_same_origin_headers_and_current_ua(self, mock_post):
        from empower_personal_dashboard.client import DEFAULT_HEADERS

        self.assertNotIn("Chrome/128.", DEFAULT_HEADERS["User-Agent"])
        mock_resp = MagicMock(status_code=200, text="{}")
        mock_resp.json.return_value = {}
        mock_post.return_value = mock_resp

        self.client.csrf = "csrf-abc"
        self.client.post("/login/querySession", {"csrf": "csrf-abc"})

        sent_headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(sent_headers["Origin"], "https://pc-api.empower-retirement.com")
        self.assertEqual(
            sent_headers["Referer"],
            "https://pc-api.empower-retirement.com/page/login/goHome",
        )
        self.assertEqual(sent_headers["X-CSRF"], "csrf-abc")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_identify_user_surfaces_http_403_cloudflare_and_redirect_diagnostics(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'csrf';</html>")
        cf_resp = MagicMock(
            status_code=403,
            headers={"Content-Type": "text/html; charset=UTF-8"},
            text="<html><title>Attention Required! | Cloudflare</title></html>",
        )
        mock_post.return_value = cf_resp

        with self.assertRaises(LoginFailedException) as ctx:
            self.client.identify_user("user@example.com")
        msg = str(ctx.exception)
        self.assertIn("403", msg)
        self.assertIn("text/html", msg)
        self.assertIn("Cloudflare", msg)

        redir_resp = MagicMock(
            status_code=301,
            headers={
                "Content-Type": "text/html",
                "Location": "https://user:pw@www.empower.com/landing?token=secret-should-strip",
            },
            text="",
        )
        mock_post.return_value = redir_resp
        with self.assertRaises(LoginFailedException) as ctx2:
            self.client.identify_user("user@example.com")
        msg2 = str(ctx2.exception)
        self.assertIn("301", msg2)
        self.assertIn("https://www.empower.com/landing", msg2)
        self.assertNotIn("secret-should-strip", msg2)
        self.assertNotIn("user:pw@", msg2)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_multiauth_redwood_success_and_persists_device_fingerprint(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_resp.json.return_value = {
            "success": True,
            "idToken": "token-sample",
            "authProvider": "REDWOOD",
            "accuCode": "MYERIRA",
        }
        tok_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        tok_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "authLevel": "SESSION_AUTHENTICATED",
                "csrf": "authed-csrf-999",
                "username": "user@example.com",
            },
            "spData": {},
        }
        mock_post.side_effect = [auth_resp, tok_resp]

        res = self.client.login("user@example.com", "synthetic-password")

        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(self.client.csrf, "authed-csrf-999")
        self.assertTrue(self.client.device_fingerprint)
        self.assertEqual(len(self.client.device_fingerprint), 32)
        first_call_url = mock_post.call_args_list[0][0][0]
        second_call_url = mock_post.call_args_list[1][0][0]
        self.assertTrue(first_call_url.endswith("/api/auth/multiauth/noauth/authenticate"))
        self.assertTrue(second_call_url.endswith("/api/credential/authenticateToken"))
        sent_json = mock_post.call_args_list[0].kwargs["json"]
        self.assertEqual(sent_json["accu"], "MYERIRA")
        self.assertEqual(sent_json["flowName"], "mfa")
        self.assertEqual(sent_json["requestSrc"], "empower_browser")

        self.client.save_session(self.session_file)
        reloaded = EmpowerDashboardClient(session_file=self.session_file, mock_mode=False)
        self.assertEqual(reloaded.device_fingerprint, self.client.device_fingerprint)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_multiauth_redwood_mfa_routes_to_freemium_endpoints(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_resp.json.return_value = {
            "success": True,
            "idToken": "token-mfa",
            "authProvider": "REDWOOD",
            # Untrusted destination host must be ignored in favor of self.base_url.
            "destinationUrl": "https://evil.example/steal-token",
        }
        tok_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        tok_resp.json.return_value = {
            "spHeader": {
                "success": False,
                "csrf": "mfa-csrf",
                "errors": [{"code": 200, "message": "Authorization required"}],
            },
            "spData": {},
        }
        chall_resp = MagicMock(status_code=200, json=lambda: {"spHeader": {"success": True, "csrf": "mfa-csrf"}})
        verify_resp = MagicMock(
            status_code=200,
            json=lambda: {"spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED", "csrf": "bound-csrf"}},
        )
        mock_post.side_effect = [auth_resp, tok_resp, chall_resp, verify_resp]

        with self.assertRaises(RequireTwoFactorException):
            self.client.login("user@example.com", "synthetic-password")

        self.assertTrue(
            mock_post.call_args_list[1][0][0].startswith("https://pc-api.empower-retirement.com/api/credential/authenticateToken")
        )
        self.client.request_2fa_challenge(mode="SMS")
        self.assertTrue(mock_post.call_args_list[2][0][0].endswith("/credential/challengeSmsFreemium"))
        self.client.submit_2fa_code("123456", mode="SMS")
        self.assertTrue(mock_post.call_args_list[3][0][0].endswith("/credential/authenticateSmsFreemium"))
        self.assertEqual(mock_post.call_args_list[3].kwargs["data"]["bindDevice"], "true")
        self.assertEqual(self.client.csrf, "bound-csrf")

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_multiauth_empower_provider_requires_cli_mfa_and_totp_guides_import(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_resp.json.return_value = {
            "success": True,
            "idToken": "token-empower",
            "authProvider": "EMPOWER",
            "accuCode": "MYERIRA",
        }
        ira_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_resp.json.return_value = {"state": "ACTIVATION_CODE_INFO"}
        mock_post.side_effect = [auth_resp, ira_resp]

        with self.assertRaises(RequireTwoFactorException) as ctx:
            self.client.login("user@example.com", "synthetic-password")
        self.assertNotIn("import-curl", str(ctx.exception))
        self.assertEqual(self.client._auth_flow, "multiauth_empower")
        self.assertEqual(self.client.username, "user@example.com")
        self.assertIn("ira.empower-retirement.com", mock_post.call_args_list[1][0][0])

        ira_totp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_totp.json.return_value = {"state": "TOTP_CHECK_DEVICE"}
        mock_post.side_effect = [auth_resp, ira_totp]
        with self.assertRaises(RequireTwoFactorException) as ctx_totp:
            self.client.login("user@example.com", "synthetic-password")
        self.assertIn("--import-curl", str(ctx_totp.exception))

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_multiauth_bad_password_uses_lockout_compatible_message(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        bad_resp = MagicMock(
            status_code=401,
            headers={"Content-Type": "application/json"},
            text='{"status":"FAIL","error":{"code":"error.passcode.incorrect","message":"Unauthorized"}}',
        )
        bad_resp.json.return_value = {
            "status": "FAIL",
            "error": {"code": "error.passcode.incorrect", "message": "Unauthorized"},
        }
        mock_post.return_value = bad_resp

        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "wrong-pass")
        self.assertTrue(str(ctx.exception).startswith("Authentication failed:"))

    def test_import_session_from_curl_validates_origin_and_extracts_auth(self):
        curl_snippet = (
            "curl 'https://pc-api.empower-retirement.com/api/login/querySession' "
            "-H 'Origin: https://pc-api.empower-retirement.com' "
            "-b 'JSESSIONID=sess-123; PMData=pm-456; __cf_bm=cf-789' "
            "--data-raw 'csrf=csrf-tok-abc&apiClient=WEB&lastServerChangeId=-1'"
        )
        meta = self.client.import_session_from_curl(curl_snippet)
        self.assertEqual(meta["base_url"], "https://pc-api.empower-retirement.com")
        self.assertEqual(meta["cookie_count"], 3)
        self.assertEqual(self.client.csrf, "csrf-tok-abc")
        self.assertEqual(
            self.client.session.cookies.get("JSESSIONID", domain="pc-api.empower-retirement.com"),
            "sess-123",
        )

        # Multipart Copy-as-cURL with X-CSRF header also parses cleanly.
        multipart_snippet = (
            "curl 'https://pc-api.empower-retirement.com/api/newaccount/getAccounts' "
            "-H 'Cookie: JSESSIONID=mp-1; AWSALB=alb-2' "
            "-H 'X-CSRF: header-csrf-xyz'"
        )
        self.client.import_session_from_curl(multipart_snippet)
        self.assertEqual(self.client.csrf, "header-csrf-xyz")

        # Untrusted hosts must be rejected without mutating cookies or leaking secrets.
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.import_session_from_curl(
                "curl 'https://attacker.example/api/login/querySession' "
                "-b 'JSESSIONID=evil-secret' --data-raw 'csrf=evil-csrf'"
            )
        self.assertNotIn("evil-secret", str(ctx.exception))

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_reauthenticate_multiauth_uses_password_provider_and_saves_session(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_resp.json.return_value = {
            "success": True,
            "idToken": "token-reauth",
            "authProvider": "REDWOOD",
        }
        tok_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        tok_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "authLevel": "SESSION_AUTHENTICATED",
                "csrf": "reauth-csrf",
                "username": "user@example.com",
            },
            "spData": {},
        }
        mock_post.side_effect = [auth_resp, tok_resp]
        self.client.username = "user@example.com"
        self.client.password_provider = MagicMock(return_value="provided-pw")

        res = self.client.reauthenticate()
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.client.password_provider.assert_called_once()
        saved = json.loads(self.session_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["csrf"], "reauth-csrf")
        self.assertEqual(saved["device_fingerprint"], self.client.device_fingerprint)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_multiauth_edge_cases_and_error_paths(self, mock_post, mock_get):
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")

        # Network failure on MultiAuth endpoint
        mock_post.side_effect = requests.ConnectionError("boom")
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("boom", str(ctx.exception))

        # Non-200 HTTP error (503) with spHeader JSON error summary
        err_503 = MagicMock(status_code=503, headers={"Content-Type": "application/json"}, text="{}")
        err_503.json.return_value = {"spHeader": {"errors": [{"code": 503, "message": "Unavailable"}]}}
        mock_post.side_effect = [err_503]
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("503", str(ctx.exception))
        self.assertIn("Unavailable", str(ctx.exception))

        # Malformed JSON on MultiAuth endpoint
        bad_json = MagicMock(status_code=200, headers={"Content-Type": "application/json"}, text="not-json")
        bad_json.json.side_effect = ValueError("bad json")
        mock_post.side_effect = [bad_json]
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("Malformed", str(ctx.exception))

        # success=False response
        rejected = MagicMock(status_code=200, headers={"Content-Type": "application/json"}, text="{}")
        rejected.json.return_value = {"success": False, "error": {"code": "denied", "message": "Blocked"}}
        mock_post.side_effect = [rejected]
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("Authentication failed:", str(ctx.exception))

        # REDWOOD token exchange network/HTTP/JSON/failure errors
        auth_ok = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_ok.json.return_value = {
            "success": True,
            "idToken": "token-ok",
            "authProvider": "REDWOOD",
            "destinationUrl": "https://pc-api.empower-retirement.com/api/credential/authenticateToken",
        }
        mock_post.side_effect = [auth_ok, requests.Timeout("timed out")]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        tok_500 = MagicMock(status_code=500, headers={"Content-Type": "text/plain"}, text="err")
        tok_500.json.side_effect = ValueError("no json")
        mock_post.side_effect = [auth_ok, tok_500]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        tok_bad_json = MagicMock(status_code=200, headers={"Content-Type": "application/json"}, text="bad")
        tok_bad_json.json.side_effect = ValueError("bad")
        mock_post.side_effect = [auth_ok, tok_bad_json]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        tok_fail = MagicMock(status_code=200, headers={"Content-Type": "application/json"}, text="{}")
        tok_fail.json.return_value = {
            "spHeader": {"success": False, "errors": [{"code": 401, "message": "Token expired"}]}
        }
        mock_post.side_effect = [auth_ok, tok_fail]
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("Token expired", str(ctx.exception))

        # EMPOWER provider error paths: network, HTTP 500, malformed JSON, unexpected state
        emp_ok = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        emp_ok.json.return_value = {"success": True, "idToken": "token-emp", "authProvider": "EMPOWER"}
        mock_post.side_effect = [emp_ok, requests.ConnectionError("net")]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        ira_500 = MagicMock(status_code=500, headers={"Content-Type": "text/html"}, text="err")
        mock_post.side_effect = [emp_ok, ira_500]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        ira_bad_json = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_bad_json.json.side_effect = ValueError("bad")
        mock_post.side_effect = [emp_ok, ira_bad_json]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        ira_unknown = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_unknown.json.return_value = {"state": "OTHER_STATE"}
        mock_post.side_effect = [emp_ok, ira_unknown]
        with self.assertRaises(LoginFailedException) as ctx:
            self.client.login("user@example.com", "pw")
        self.assertIn("OTHER_STATE", str(ctx.exception))

        # Email 2FA routing under multiauth
        self.client._auth_flow = "multiauth"
        self.client.csrf = "mfa-csrf"
        email_ok = MagicMock(status_code=200, json=lambda: {"spHeader": {"success": True, "csrf": "mfa-csrf-2"}})
        mock_post.side_effect = [email_ok, email_ok]
        self.client.request_2fa_challenge(mode="EMAIL")
        self.assertTrue(mock_post.call_args_list[-1][0][0].endswith("/credential/challengeEmailFreemium"))
        self.client.submit_2fa_code("654321", mode="EMAIL")
        self.assertTrue(mock_post.call_args_list[-1][0][0].endswith("/credential/authenticateEmailByCodeFreemium"))

        # reauthenticate missing password on MultiAuth
        self.client.username = "user@example.com"
        self.client.csrf = ""
        self.client.password_provider = None
        with self.assertRaises(LoginFailedException):
            self.client.reauthenticate()

        # destinationUrl scheme validation
        self.assertEqual(
            self.client._resolve_redwood_token_endpoint("http://pc-api.empower-retirement.com/api/credential/authenticateToken"),
            "/credential/authenticateToken",
        )
        self.assertEqual(
            self.client._resolve_redwood_token_endpoint("https://pc-api.empower-retirement.com/api/other"),
            "/credential/authenticateToken",
        )

    def test_import_session_from_curl_multipart_json_and_errors(self):
        # Multipart body without "csrf=" must still extract CSRF token.
        multipart = (
            "curl 'https://pc-api.empower-retirement.com/api/newaccount/getAccounts' \\\n"
            "-X POST -A 'TestAgent' "
            "-b 'JSESSIONID=mp-sess' "
            "--data-binary $'------b\\r\\nContent-Disposition: form-data; name=\"csrf\"\\r\\n\\r\\nmp-csrf-99\\r\\n------b--'"
        )
        self.client.import_session_from_curl(multipart)
        self.assertEqual(self.client.csrf, "mp-csrf-99")

        # JSON body csrf extraction
        json_curl = (
            "curl 'https://pc-api.empower-retirement.com/api/newaccount/getAccounts' "
            "-b 'JSESSIONID=json-sess' "
            "--data-raw '{\"csrf\": \"json-csrf-77\"}'"
        )
        self.client.import_session_from_curl(json_curl)
        self.assertEqual(self.client.csrf, "json-csrf-77")

        # Unbalanced quote error
        with self.assertRaises(LoginFailedException):
            self.client.import_session_from_curl("curl 'unterminated")

        # Missing cookies
        with self.assertRaises(LoginFailedException):
            self.client.import_session_from_curl(
                "curl 'https://pc-api.empower-retirement.com/api/login/querySession' -H 'X-CSRF: abc'"
            )

        # Missing CSRF
        with self.assertRaises(LoginFailedException):
            self.client.import_session_from_curl(
                "curl 'https://pc-api.empower-retirement.com/api/login/querySession' -b 'JSESSIONID=abc'"
            )

    @patch("empower_personal_dashboard.client.requests.Session")
    def test_get_csrf_merge_cookies_skips_merge_when_no_csrf_found(self, mock_session_cls):
        self.client.session.cookies.set(
            "JSESSIONID", "keep-active", domain="pc-api.empower-retirement.com", path="/"
        )
        scratch_jar = requests.cookies.RequestsCookieJar()
        scratch_jar.set("JSESSIONID", "anon-redirect", domain="pc-api.empower-retirement.com", path="/")
        scratch_session = MagicMock()
        scratch_session.get.return_value = MagicMock(text="<html>redirected marketing page</html>")
        scratch_session.cookies = scratch_jar
        scratch_session.__enter__.return_value = scratch_session
        scratch_session.__exit__.return_value = False
        mock_session_cls.return_value = scratch_session

        self.assertIsNone(self.client._get_csrf_from_homepage(merge_cookies=True))
        self.assertEqual(
            self.client.session.cookies.get("JSESSIONID", domain="pc-api.empower-retirement.com"),
            "keep-active",
        )

    def test_sanitize_payload_redacts_tokens_and_auth_flow_roundtrips(self):
        sanitized = self.client._sanitize_payload({
            "password": "pw-value",
            "idToken": "tok-value",
            "accessToken": "acc-value",
            "refreshToken": "ref-value",
            "samlToken": "saml-value",
            "safe": "ok",
        })
        for key in ("password", "idToken", "accessToken", "refreshToken", "samlToken"):
            self.assertEqual(sanitized[key], "***REDACTED***")
        self.assertEqual(sanitized["safe"], "ok")

        self.client._auth_flow = "multiauth"
        self.client.save_session(self.session_file)
        reloaded = EmpowerDashboardClient(session_file=self.session_file, mock_mode=False)
        self.assertEqual(reloaded._auth_flow, "multiauth")

    @patch("requests.Session.post")
    def test_reauthenticate_multiauth_without_password_probes_query_session(self, mock_post):
        self.client.username = "user@example.com"
        self.client.csrf = "active-csrf"
        self.client.password_provider = None
        probe_resp = MagicMock(status_code=200)
        probe_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "authLevel": "SESSION_AUTHENTICATED",
                "csrf": "rotated-csrf",
            }
        }
        mock_post.return_value = probe_resp

        res = self.client.reauthenticate()
        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(self.client.csrf, "rotated-csrf")
        self.assertTrue(mock_post.call_args.args[0].endswith("/login/querySession"))

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_login_multiauth_empower_remembered_exchanges_epw_saml2(self, mock_post, mock_get):
        boot_resp = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        epw_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        epw_resp.json.return_value = {
            "data": {
                "samlToken": "saml-sample",
                "postOriginUrl": "https://evil.example",
            }
        }
        mock_get.side_effect = [boot_resp, epw_resp]

        auth_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_resp.json.return_value = {
            "success": True,
            "idToken": "token-emp",
            "authProvider": "EMPOWER",
            "accuCode": "MYERIRA",
        }
        ira_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_resp.json.return_value = {"state": "AUTHENTICATED"}
        saml_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        saml_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "authLevel": "SESSION_AUTHENTICATED",
                "csrf": "saml-csrf",
                "username": "user@example.com",
            },
            "spData": {},
        }
        mock_post.side_effect = [auth_resp, ira_resp, saml_resp]

        res = self.client.login("user@example.com", "synthetic-password")

        self.assertEqual(res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(self.client.csrf, "saml-csrf")
        self.assertEqual(self.client._auth_flow, "multiauth_empower")
        self.assertEqual(self.client.base_url, "https://pc-api.empower-retirement.com")
        self.assertTrue(mock_get.call_args_list[1][0][0].endswith("/participant-web-services/rest/home/getEPWToken"))
        saml_call = mock_post.call_args_list[2]
        self.assertEqual(saml_call[0][0], "https://pc-api.empower-retirement.com/api/empower/sso/saml2")
        self.assertEqual(
            saml_call.kwargs["data"],
            {"SAMLResponse": "saml-sample", "apiClient": "WEB", "lastServerChangeId": "-1"},
        )
        self.assertNotIn("X-CSRF", saml_call.kwargs["headers"])

        # Round-trip auth_flow="multiauth_empower" through session save/load
        self.client.save_session(self.session_file)
        reloaded = EmpowerDashboardClient(session_file=self.session_file, mock_mode=False)
        self.assertEqual(reloaded._auth_flow, "multiauth_empower")

        # Subsequent authenticate_password() call is idempotent without network POST
        mock_post.reset_mock()
        pw_res = self.client.authenticate_password("synthetic-password")
        self.assertEqual(pw_res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        mock_post.assert_not_called()

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_empower_provider_cli_mfa_sms_phone_and_unavailable_channel(self, mock_post, mock_get):
        self.client._auth_flow = "multiauth_empower"
        self.client._empower_accu = "MYERIRA"
        self.client.username = "user@example.com"
        self.client.session.cookies.set(
            "X-CSRF-TOKEN", "ira-csrf-tok", domain="ira.empower-retirement.com", path="/"
        )
        self.client.session.cookies.set(
            "site_tok", "ira-site-tok", domain="ira.empower-retirement.com", path="/"
        )

        delivery_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        delivery_resp.json.return_value = {
            "deliverySet": [
                {"deliveryType": "sms:+1******0100", "deliveryMask": "***0100"},
                {"deliveryType": "voice:+1******0100", "deliveryMask": "***0100"},
            ]
        }
        epw_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        epw_resp.json.return_value = {
            "data": {
                "samlToken": "saml-sample",
                "postOriginUrl": "https://pc-api.empower-retirement.com",
            }
        }
        mock_get.side_effect = [delivery_resp, delivery_resp, delivery_resp, epw_resp]

        send_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        send_resp.json.return_value = {"status": "SUCCESS"}
        verify_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        verify_resp.json.return_value = {"errors": False, "state": "AUTHENTICATED"}
        saml_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        saml_resp.json.return_value = {
            "spHeader": {
                "success": True,
                "authLevel": "SESSION_AUTHENTICATED",
                "csrf": "post-mfa-csrf",
                "username": "user@example.com",
            },
            "spData": {},
        }
        mock_post.side_effect = [send_resp, send_resp, verify_resp, saml_resp]

        # Unavailable EMAIL channel raises EmpowerError naming only channels, never masked phone numbers
        with self.assertRaises(EmpowerError) as ctx:
            self.client.request_2fa_challenge(mode="EMAIL")
        self.assertIn("sms", str(ctx.exception))
        self.assertIn("voice", str(ctx.exception))
        self.assertNotIn("0100", str(ctx.exception))

        # SMS channel selects sms:... and forwards ira X-CSRF-TOKEN / site_tok headers
        res_sms = self.client.request_2fa_challenge(mode="SMS")
        self.assertTrue(res_sms["spHeader"]["success"])
        sms_call = mock_post.call_args_list[0]
        self.assertTrue(sms_call[0][0].endswith("/participant-web-services/rest/partialauth/mfa/createAndDeliverActivationCode"))
        self.assertEqual(sms_call.kwargs["json"], {"deliveryOption": "sms:+1******0100", "accu": "MYERIRA"})
        self.assertEqual(sms_call.kwargs["headers"]["X-CSRF-TOKEN"], "ira-csrf-tok")
        self.assertEqual(sms_call.kwargs["headers"]["site_tok"], "ira-site-tok")

        # PHONE channel selects voice:...
        self.client.request_2fa_challenge(mode="PHONE")
        self.assertEqual(
            mock_post.call_args_list[1].kwargs["json"],
            {"deliveryOption": "voice:+1******0100", "accu": "MYERIRA"},
        )

        # submit_2fa_code verifies with rememberDevice=True then exchanges SAML2
        res_sub = self.client.submit_2fa_code("123456", mode="SMS")
        self.assertEqual(res_sub["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        verify_call = mock_post.call_args_list[2]
        self.assertTrue(verify_call[0][0].endswith("/participant-web-services/rest/partialauth/mfa/verifycode"))
        self.assertEqual(verify_call.kwargs["json"]["verificationCode"], "123456")
        self.assertTrue(verify_call.kwargs["json"]["rememberDevice"])
        self.assertEqual(verify_call.kwargs["json"]["flowName"], "mfa")
        self.assertEqual(self.client.csrf, "post-mfa-csrf")
        self.assertTrue(self.client._multiauth_authenticated)

        # Subsequent authenticate_password() returns idempotently without POSTing
        before_count = mock_post.call_count
        pw_res = self.client.authenticate_password("synthetic-password")
        self.assertEqual(pw_res["spHeader"]["authLevel"], "SESSION_AUTHENTICATED")
        self.assertEqual(mock_post.call_count, before_count)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_empower_provider_error_paths_and_phone_fallback(self, mock_post, mock_get):
        self.client._auth_flow = "multiauth_empower"
        self.client._empower_accu = "MYERIRA"

        # deliveryOptions HTTP 500
        mock_get.return_value = MagicMock(status_code=500, headers={"Content-Type": "text/plain"}, text="err")
        with self.assertRaises(EmpowerError):
            self.client.request_2fa_challenge(mode="SMS")

        # deliveryOptions malformed JSON
        bad_deliv = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        bad_deliv.json.side_effect = ValueError("bad json")
        mock_get.return_value = bad_deliv
        with self.assertRaises(EmpowerError):
            self.client.request_2fa_challenge(mode="SMS")

        # deliveryOptions empty deliverySet
        empty_deliv = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        empty_deliv.json.return_value = {"deliverySet": []}
        mock_get.return_value = empty_deliv
        with self.assertRaises(EmpowerError):
            self.client.request_2fa_challenge(mode="SMS")

        # PHONE falls back to sms:... when no voice option is present; send fails with HTTP 500 and FAIL
        sms_only = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        sms_only.json.return_value = {"deliverySet": [{"deliveryType": "sms:+1******0100"}]}
        mock_get.return_value = sms_only
        mock_post.return_value = MagicMock(status_code=500, headers={"Content-Type": "text/plain"}, text="err")
        with self.assertRaises(EmpowerError):
            self.client.request_2fa_challenge(mode="PHONE")
        self.assertEqual(
            mock_post.call_args.kwargs["json"],
            {"deliveryOption": "sms:+1******0100", "accu": "MYERIRA"},
        )

        send_fail = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        send_fail.json.return_value = {"status": "FAIL", "error": {"code": "mfa_err", "message": "Denied"}}
        mock_post.return_value = send_fail
        with self.assertRaises(EmpowerError):
            self.client.request_2fa_challenge(mode="SMS")

        # verifycode HTTP 400, status FAIL, and errors=True
        mock_post.return_value = MagicMock(status_code=400, headers={"Content-Type": "text/plain"}, text="bad")
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        v_fail = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        v_fail.json.return_value = {"status": "FAIL", "error": {"code": "bad_code", "message": "Invalid"}}
        mock_post.return_value = v_fail
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        v_errs = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        v_errs.json.return_value = {"errors": True}
        mock_post.return_value = v_errs
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        # SAML2 exchange error paths: getEPWToken HTTP 500, malformed JSON, missing samlToken
        v_ok = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        v_ok.json.return_value = {"errors": False}
        mock_post.return_value = v_ok
        mock_get.return_value = MagicMock(status_code=500, headers={"Content-Type": "text/plain"}, text="err")
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        bad_epw = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        bad_epw.json.side_effect = ValueError("bad json")
        mock_get.return_value = bad_epw
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        no_tok_epw = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        no_tok_epw.json.return_value = {"data": {}}
        mock_get.return_value = no_tok_epw
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        # /empower/sso/saml2 HTTP 500, malformed JSON, spHeader.success=False
        good_epw = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        good_epw.json.return_value = {"data": {"samlToken": "saml-sample"}}
        mock_get.return_value = good_epw

        mock_post.side_effect = [v_ok, MagicMock(status_code=500, headers={"Content-Type": "text/plain"}, text="err")]
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        bad_saml_json = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        bad_saml_json.json.side_effect = ValueError("bad json")
        mock_post.side_effect = [v_ok, bad_saml_json]
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        fail_saml = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        fail_saml.json.return_value = {"spHeader": {"success": False, "errors": [{"code": 401, "message": "Rejected"}]}}
        mock_post.side_effect = [v_ok, fail_saml]
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        # Non-auth authenticateToken status=FAIL
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_emp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_emp.json.return_value = {"success": True, "idToken": "token-emp", "authProvider": "EMPOWER"}
        ira_fail = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_fail.json.return_value = {"status": "FAIL", "error": {"code": "err", "message": "Denied"}}
        mock_post.side_effect = [auth_emp, ira_fail]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

    def test_sanitize_and_preserve_empower_mfa_secrets_and_cookies(self):
        sanitized = self.client._sanitize_payload({
            "verificationCode": "123456",
            "SAMLResponse": "saml-sample",
            "deliveryOption": "sms:+1******0100",
            "deliveryMask": "***0100",
            "originalValue": "+15555550100",
            "safe": "ok",
        })
        for key in ("verificationCode", "SAMLResponse", "deliveryOption", "deliveryMask", "originalValue"):
            self.assertEqual(sanitized[key], "***REDACTED***")
        self.assertEqual(sanitized["safe"], "ok")

        for name in ("PM-INDID-TOKEN", "PM-PLAN-TOKEN", "PM-ACCU-TOKEN"):
            self.client.session.cookies.set(name, f"keep-{name}", domain="ira.empower-retirement.com", path="/")
        scratch = requests.cookies.RequestsCookieJar()
        for name in ("PM-INDID-TOKEN", "PM-PLAN-TOKEN", "PM-ACCU-TOKEN"):
            scratch.set(name, "overwrite-attempt", domain="ira.empower-retirement.com", path="/")
        self.client._merge_bootstrap_cookies(scratch)
        for name in ("PM-INDID-TOKEN", "PM-PLAN-TOKEN", "PM-ACCU-TOKEN"):
            self.assertEqual(
                self.client.session.cookies.get(name, domain="ira.empower-retirement.com"),
                f"keep-{name}",
            )

    @patch.object(EmpowerDashboardClient, "reauthenticate")
    @patch.object(EmpowerDashboardClient, "post")
    def test_fetch_http_403_triggers_reauth_or_raises_session_expired(self, mock_post, mock_reauth):
        forbidden = MagicMock(status_code=403, text="Forbidden")
        self.client.password_provider = None
        mock_post.return_value = forbidden
        with self.assertRaises(SessionExpiredError) as ctx:
            self.client.fetch("/newaccount/getAccounts")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.error_code, 403)
        mock_reauth.assert_not_called()

        ok_resp = MagicMock(status_code=200, text="{}")
        ok_resp.json.return_value = {"spHeader": {"success": True, "csrf": "new-csrf"}, "spData": {}}
        mock_post.side_effect = [forbidden, ok_resp]
        self.client.password_provider = MagicMock(return_value="pw")
        res = self.client.fetch("/newaccount/getAccounts")
        self.assertTrue(res["spHeader"]["success"])
        mock_reauth.assert_called_once()

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_saml2_rejects_non_authenticated_or_missing_csrf_and_resets_flag(self, mock_post, mock_get):
        epw_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        epw_resp.json.return_value = {"data": {"samlToken": "saml-sample"}}
        mock_get.return_value = epw_resp

        for sp_header in (
            {"success": True, "authLevel": "MFA_REQUIRED", "csrf": "c1"},
            {"success": True, "authLevel": "SESSION_AUTHENTICATED", "csrf": ""},
        ):
            self.client._multiauth_authenticated = True
            bad_saml = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
            bad_saml.json.return_value = {"spHeader": sp_header}
            mock_post.return_value = bad_saml
            with self.assertRaises(LoginFailedException):
                self.client._exchange_epw_saml_for_pc_session(username="user@example.com")
            self.assertFalse(self.client._multiauth_authenticated)

        # Non-dict JSON guards on authenticateToken and verifycode
        mock_get.return_value = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        auth_emp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_emp.json.return_value = {"success": True, "idToken": "token-emp", "authProvider": "EMPOWER"}
        list_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        list_resp.json.return_value = ["unexpected"]
        mock_post.side_effect = [auth_emp, list_resp]
        with self.assertRaises(LoginFailedException):
            self.client.login("user@example.com", "pw")

        self.client._auth_flow = "multiauth_empower"
        mock_post.side_effect = [list_resp]
        with self.assertRaises(LoginFailedException):
            self.client.submit_2fa_code("123456", mode="SMS")

        # TOTP_CHECK_DEVICE sets auth_flow=multiauth_empower
        self.client._auth_flow = "legacy"
        totp_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        totp_resp.json.return_value = {"state": "TOTP_CHECK_DEVICE"}
        mock_post.side_effect = [auth_emp, totp_resp]
        with self.assertRaises(RequireTwoFactorException):
            self.client.login("user@example.com", "pw")
        self.assertEqual(self.client._auth_flow, "multiauth_empower")

        # Stale _multiauth_authenticated flag cleared on 403/load_session/identify_user
        self.client._multiauth_authenticated = True
        self.client.password_provider = None
        mock_post.side_effect = [MagicMock(status_code=403, text="Forbidden")]
        with self.assertRaises(SessionExpiredError):
            self.client.fetch("/newaccount/getAccounts")
        self.assertFalse(self.client._multiauth_authenticated)

        self.client._multiauth_authenticated = True
        self.client.save_session(self.session_file)
        self.client.load_session(self.session_file)
        self.assertFalse(self.client._multiauth_authenticated)

        self.client._multiauth_authenticated = True
        self.client.mock_mode = True
        self.client.identify_user("other@example.com")
        self.assertFalse(self.client._multiauth_authenticated)

    @patch("requests.Session.get")
    @patch("requests.Session.post")
    def test_persistent_403_and_reloaded_empower_session_recovery(self, mock_post, mock_get):
        # Reload a saved multiauth_empower session and recover end-to-end from 403 via getEPWToken + SAML2
        self.session_file.write_text(
            json.dumps({
                "version": 2,
                "base_url": "https://pc-api.empower-retirement.com",
                "csrf": "stale-csrf",
                "auth_flow": "multiauth_empower",
                "username": "user@example.com",
                "cookies": [{"name": "PM-INDID-TOKEN", "value": "dev-tok", "domain": "ira.empower-retirement.com", "path": "/"}],
            }),
            encoding="utf-8",
        )
        reloaded = EmpowerDashboardClient(
            session_file=self.session_file,
            mock_mode=False,
            password_provider=lambda: "pw",
        )
        boot_resp = MagicMock(text="<html>window.csrf = 'boot-csrf';</html>")
        epw_resp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        epw_resp.json.return_value = {"data": {"samlToken": "saml-sample"}}
        mock_get.side_effect = [boot_resp, epw_resp]

        forbidden = MagicMock(status_code=403, text="Forbidden")
        auth_emp = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        auth_emp.json.return_value = {"success": True, "idToken": "token-emp", "authProvider": "EMPOWER"}
        ira_ok = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_ok.json.return_value = {"state": "AUTHENTICATED"}
        saml_ok = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        saml_ok.json.return_value = {
            "spHeader": {"success": True, "authLevel": "SESSION_AUTHENTICATED", "csrf": "fresh-csrf"}
        }
        acct_ok = MagicMock(status_code=200, text="{}")
        acct_ok.json.return_value = {"spHeader": {"success": True, "csrf": "fresh-csrf"}, "spData": {"accounts": []}}
        mock_post.side_effect = [forbidden, auth_emp, ira_ok, saml_ok, acct_ok]

        res = reloaded.fetch("/newaccount/getAccounts")
        self.assertTrue(res["spHeader"]["success"])
        self.assertEqual(reloaded.csrf, "fresh-csrf")
        self.assertEqual(mock_post.call_args_list[4].kwargs["data"]["csrf"], "fresh-csrf")

        # Persistent 403 after successful re-auth stops after exactly one reauthenticate()
        with patch.object(reloaded, "reauthenticate") as mock_reauth:
            mock_post.side_effect = [forbidden, forbidden]
            with self.assertRaises(SessionExpiredError) as ctx:
                reloaded.fetch("/newaccount/getAccounts")
            self.assertEqual(ctx.exception.status_code, 403)
            mock_reauth.assert_called_once()

        # Re-auth hitting ACTIVATION_CODE_INFO propagates RequireTwoFactorException
        mock_get.side_effect = [boot_resp]
        ira_mfa = MagicMock(status_code=200, headers={"Content-Type": "application/json"})
        ira_mfa.json.return_value = {"state": "ACTIVATION_CODE_INFO"}
        mock_post.side_effect = [forbidden, auth_emp, ira_mfa]
        with self.assertRaises(RequireTwoFactorException):
            reloaded.fetch("/newaccount/getAccounts")


if __name__ == "__main__":
    unittest.main()



