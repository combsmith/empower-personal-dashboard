"""Model Context Protocol (MCP) server for Empower Personal Dashboard.

Exposes aggregated financial data (net worth, balances, holdings, transactions)
to AI agents (Claude Desktop, Antigravity CLI, Cursor, Windsurf) over stdio or SSE.

Security Model:
    Out-of-band authentication: The user authenticates once via `empower --login`
    in their local terminal. The MCP server runs headlessly using the persisted
    session token (~/.empower_personal_dashboard_session.json, mode 0600).
    Passwords and 2FA SMS/Email codes are NEVER accepted or routed through the LLM context.

    Client authentication (HTTP/SSE): every connected MCP client acts with the owner's
    Empower session. The SSE transport therefore binds to loopback by default and refuses
    to start on any other address unless a bearer token is configured via
    EMPOWER_MCP_AUTH_TOKEN, which is then checked on every HTTP request.
"""

from __future__ import annotations

import argparse
import hmac
import inspect
import ipaddress
import json
import logging
import os
import sys
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from empower_personal_dashboard._safe_io import PinnedDir, is_link_like_path
from empower_personal_dashboard.cli import (
    format_currency,
    render_balances_markdown,
    render_balances_table,
    render_holdings_markdown,
    render_holdings_table,
    render_transactions_markdown,
    render_transactions_table,
    write_balances_csv,
    write_holdings_csv,
    write_transactions_csv,
)
from empower_personal_dashboard.client import EmpowerDashboardClient
from empower_personal_dashboard.credentials import resolve_password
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
from empower_personal_dashboard.sanitizers import terminal_safe_text

logger = logging.getLogger("empower_personal_dashboard.mcp")

_AUTH_REQUIRED_MESSAGE = (
    "Empower session has expired or is not initialized. "
    "Please run 'empower --login' in your local terminal to re-authenticate."
)
_AUTH_REQUIRED_BEANCOUNT_COMMENT = (
    ";; ERROR [AUTH_REQUIRED]: Empower session has expired or is not initialized.\n"
    ";; Please run 'empower --login' in your local terminal to re-authenticate.\n"
)

# Compatibility import across MCP SDK versions (mcp 2.x MCPServer vs mcp 1.x FastMCP)
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError:
        FastMCP = None  # type: ignore[assignment,misc]


def _mask_account_identifier(ident: Any) -> str:
    """Mask sensitive account numbers or identifiers to only show last 4 characters."""
    if not ident:
        return ""
    s = str(ident).strip()
    if len(s) <= 4:
        return s
    return f"****{s[-4:]}"


def _sanitize_account_dict(acct: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize account record for safe presentation to LLMs."""
    clean = dict(acct)
    if "account_number" in clean and clean["account_number"]:
        clean["account_number"] = _mask_account_identifier(clean["account_number"])
    return clean


# Upper bound on distinct cached transaction windows; each entry can hold a full history snapshot.
_TRANSACTION_CACHE_MAX_ENTRIES = 16

_TransactionCacheKey = Tuple[Optional[str], Optional[str], Optional[int]]


class _DataCache:
    """Thread-safe, lightweight in-memory TTL cache to prevent aggressive upstream polling.

    Transaction windows are bounded: expired entries are dropped and at most
    ``max_transaction_entries`` windows are kept, evicting the least recently used.
    """

    def __init__(self, ttl_seconds: int = 300, max_transaction_entries: int = _TRANSACTION_CACHE_MAX_ENTRIES) -> None:
        """Initialize the cache with TTL and max transaction entry bounds.

        Args:
            ttl_seconds: Time-to-live for cached entries in seconds.
            max_transaction_entries: Maximum number of transaction cache windows to retain.
        """
        self.ttl = ttl_seconds
        self.max_transaction_entries = max(1, int(max_transaction_entries))
        self.balances: Optional[tuple[float, DashboardBalances]] = None
        self.holdings: Optional[tuple[float, DashboardHoldings]] = None
        self._transactions_lock = threading.Lock()
        self.transactions: OrderedDict[_TransactionCacheKey, tuple[float, DashboardTransactions]] = OrderedDict()

    @staticmethod
    def transactions_key(
        start_date: Optional[str], end_date: Optional[str], limit: Optional[int]
    ) -> _TransactionCacheKey:
        """Build a canonical cache key; None/zero/negative limits all mean an untruncated fetch."""
        return (start_date, end_date, limit if limit and limit > 0 else None)

    def get_balances(self) -> Optional[DashboardBalances]:
        if self.balances and (time.time() - self.balances[0] < self.ttl):
            return self.balances[1]
        return None

    def set_balances(self, data: DashboardBalances) -> None:
        self.balances = (time.time(), data)

    def get_holdings(self) -> Optional[DashboardHoldings]:
        if self.holdings and (time.time() - self.holdings[0] < self.ttl):
            return self.holdings[1]
        return None

    def set_holdings(self, data: DashboardHoldings) -> None:
        self.holdings = (time.time(), data)

    def get_transactions(self, key: _TransactionCacheKey) -> Optional[DashboardTransactions]:
        """Retrieve cached transactions and update recency; delete expired entries.

        Args:
            key: Canonical (start_date, end_date, limit) tuple.

        Returns:
            DashboardTransactions if cached and not expired, None otherwise.
        """
        with self._transactions_lock:
            entry = self.transactions.get(key)
            if entry is None:
                return None
            ts, data = entry
            if time.time() - ts < self.ttl:
                self.transactions.move_to_end(key)
                return data
            del self.transactions[key]
            return None

    def set_transactions(self, key: _TransactionCacheKey, data: DashboardTransactions) -> None:
        """Store transactions under canonical key, removing expired and LRU entries.

        Scans and removes all expired entries, then evicts oldest entry if at capacity.

        Args:
            key: Canonical (start_date, end_date, limit) tuple.
            data: DashboardTransactions to cache.
        """
        with self._transactions_lock:
            now = time.time()
            for stale_key in [k for k, (ts, _) in self.transactions.items() if now - ts >= self.ttl]:
                del self.transactions[stale_key]
            self.transactions[key] = (now, data)
            self.transactions.move_to_end(key)
            while len(self.transactions) > self.max_transaction_entries:
                self.transactions.popitem(last=False)

    def clear_transactions(self) -> None:
        """Remove all cached transaction windows."""
        with self._transactions_lock:
            self.transactions.clear()


def create_mcp_server(
    client: Optional[EmpowerDashboardClient] = None,
    cache_ttl_seconds: int = 300,
) -> Any:
    """Create and configure the FastMCP server instance.

    Args:
        client: Optional pre-configured EmpowerDashboardClient (useful for testing).
        cache_ttl_seconds: Time-to-live for in-memory balance/holding caches (default: 5 min).

    Returns:
        Configured FastMCP / MCPServer instance.
    """
    if FastMCP is None:
        raise ImportError(
            "The 'mcp' package is required to create the MCP server. "
            "Install it via: pip install 'empower-personal-dashboard[mcp]'"
        )

    server = FastMCP(
        "Empower Personal Dashboard",
        instructions=(
            "You have access to the user's aggregated financial data from Empower Personal Dashboard "
            "(formerly Personal Capital). Use these tools to query balances, net worth, investment holdings, "
            "and transactions. Never reveal or request master account passwords."
        ),
    )

    # Initialize client and cache
    empower_client: Optional[EmpowerDashboardClient] = None

    def _default_mcp_password_provider() -> Optional[str]:
        """Resolve the password for the configured Empower user via keyring or helper."""
        username = empower_client.username if empower_client is not None else None
        if not username:
            username = os.environ.get("EMPOWER_USERNAME") or os.environ.get("PERSONAL_CAPITAL_EMAIL")
        return resolve_password(
            username=username,
            credential_helper=os.environ.get("EMPOWER_CREDENTIAL_HELPER"),
        )

    empower_client = client or EmpowerDashboardClient(password_provider=_default_mcp_password_provider)
    if empower_client.password_provider is None:
        empower_client.password_provider = _default_mcp_password_provider

    cache = _DataCache(ttl_seconds=cache_ttl_seconds)

    last_session_mtime: float = 0.0
    if not empower_client.mock_mode and empower_client.session_file.exists():
        try:
            last_session_mtime = empower_client.session_file.stat().st_mtime
        except Exception:
            pass

    def _ensure_session_fresh() -> None:
        """Reload the persisted session file and clear caches when its mtime advances."""
        nonlocal last_session_mtime
        if empower_client.mock_mode:
            return
        session_file = empower_client.session_file
        if session_file.exists():
            try:
                mtime = session_file.stat().st_mtime
                if mtime > last_session_mtime:
                    empower_client.load_session(session_file)
                    last_session_mtime = mtime
                    # Invalidate in-memory caches since session re-authenticated
                    cache.balances = None
                    cache.holdings = None
                    cache.clear_transactions()
            except Exception as e:
                logger.warning(f"Failed to refresh session from {session_file}: {e}")

    def _is_missing_session_error(exc: FileNotFoundError) -> bool:
        """Return True when a FileNotFoundError refers to the configured session file."""
        session_file = getattr(empower_client, "session_file", None)
        if exc.filename and session_file is not None:
            return Path(exc.filename).expanduser().resolve() == Path(session_file).expanduser().resolve()
        return bool(session_file is not None and str(session_file) in str(exc))

    def _fetch_balances_cached() -> DashboardBalances:
        """Return cached balances or fetch fresh balances from the client."""
        _ensure_session_fresh()
        cached = cache.get_balances()
        if cached:
            return cached
        try:
            fresh = empower_client.fetch_balances()
        except (SessionExpiredError, RequireTwoFactorException, FileNotFoundError) as exc:
            if isinstance(exc, FileNotFoundError) and not _is_missing_session_error(exc):
                raise
            _ensure_session_fresh()
            cache.balances = None
            if isinstance(exc, FileNotFoundError):
                raise SessionExpiredError(str(exc)) from exc
            raise
        cache.set_balances(fresh)
        return fresh

    def _fetch_holdings_cached() -> DashboardHoldings:
        """Return cached holdings or fetch fresh holdings from the client."""
        _ensure_session_fresh()
        cached = cache.get_holdings()
        if cached:
            return cached
        try:
            fresh = empower_client.fetch_holdings()
        except (SessionExpiredError, RequireTwoFactorException, FileNotFoundError) as exc:
            if isinstance(exc, FileNotFoundError) and not _is_missing_session_error(exc):
                raise
            _ensure_session_fresh()
            cache.holdings = None
            if isinstance(exc, FileNotFoundError):
                raise SessionExpiredError(str(exc)) from exc
            raise
        cache.set_holdings(fresh)
        return fresh

    def _fetch_transactions_cached(
        start_date: Optional[str],
        end_date: Optional[str],
        limit: Optional[int] = None,
    ) -> DashboardTransactions:
        """Return cached transactions for the query window or fetch fresh transactions."""
        _ensure_session_fresh()
        key = _DataCache.transactions_key(start_date, end_date, limit)
        cached = cache.get_transactions(key)
        if cached:
            return cached
        try:
            fresh = empower_client.fetch_transactions(start_date=start_date, end_date=end_date, limit=limit)
        except (SessionExpiredError, RequireTwoFactorException, FileNotFoundError) as exc:
            if isinstance(exc, FileNotFoundError) and not _is_missing_session_error(exc):
                raise
            _ensure_session_fresh()
            cache.clear_transactions()
            if isinstance(exc, FileNotFoundError):
                raise SessionExpiredError(str(exc)) from exc
            raise
        cache.set_transactions(key, fresh)
        return fresh

    # -------------------------------------------------------------------------
    # Tools
    # -------------------------------------------------------------------------

    @server.tool()
    def get_net_worth_summary(format: str = "json") -> Dict[str, Any]:
        """Get an ultra-lightweight summary of current net worth and totals by asset class.

        Designed to minimize context window consumption (~100 tokens).

        Args:
            format: Output format ('json', 'markdown', or 'table'). Default: 'json'.

        Returns:
            Dict containing net_worth, total_cash, total_investment, total_credit,
            total_mortgage, total_loan, total_other_assets, total_other_liabilities,
            and total linked account count. If format is 'markdown' or 'table',
            includes a formatted string under 'formatted_output'.
        """
        try:
            balances = _fetch_balances_cached()
            res: Dict[str, Any] = {
                "status": "success",
                "net_worth": balances.net_worth,
                "total_cash": balances.total_cash,
                "total_investment": balances.total_investment,
                "total_credit": balances.total_card_liabilities,
                "total_credit_card": balances.total_card_liabilities,
                "total_mortgage": balances.total_mortgage,
                "total_loan": balances.total_loan,
                "total_other_assets": balances.total_other_assets,
                "total_other_liabilities": balances.total_other_liabilities,
                "accounts_count": len(balances.accounts),
            }
            fmt = format.lower()
            if fmt == "markdown":
                res["formatted_output"] = (
                    f"### Empower Net Worth Summary ({terminal_safe_text(balances.as_of_date)})\n\n"
                    f"- **Net Worth**: **{format_currency(balances.net_worth)}**\n"
                    f"- **Total Investments**: {format_currency(balances.total_investment)}\n"
                    f"- **Total Cash / Banking**: {format_currency(balances.total_cash)}\n"
                    f"- **Real Estate & Physical Assets**: {format_currency(balances.total_other_assets)}\n"
                    f"- **Credit Card Liabilities**: -{format_currency(balances.total_card_liabilities)}\n"
                    f"- **Mortgages & Loans**: -{format_currency(balances.total_mortgage + balances.total_loan)}\n"
                    f"- **Linked Accounts**: {len(balances.accounts)}"
                )
            elif fmt == "table":
                lines = [
                    f"### Empower Net Worth Summary ({terminal_safe_text(balances.as_of_date)})",
                    "",
                    "| Category | Amount |",
                    "| :--- | ---: |",
                    f"| Net Worth | **{format_currency(balances.net_worth)}** |",
                    f"| Total Investments | {format_currency(balances.total_investment)} |",
                    f"| Total Cash / Banking | {format_currency(balances.total_cash)} |",
                    f"| Real Estate & Physical Assets | {format_currency(balances.total_other_assets)} |",
                    f"| Credit Card Liabilities | -{format_currency(balances.total_card_liabilities)} |",
                    f"| Mortgages & Loans | -{format_currency(balances.total_mortgage + balances.total_loan)} |",
                    f"| Linked Accounts | {len(balances.accounts)} |",
                ]
                res["formatted_output"] = "\n".join(lines)
            return res
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "error",
                "error_code": "AUTH_REQUIRED",
                "message": _AUTH_REQUIRED_MESSAGE,
            }
        except EmpowerError as e:
            return {"status": "error", "error_code": "API_ERROR", "message": str(e)}
        except Exception as e:
            logger.exception("Unexpected error in get_net_worth_summary")
            return {"status": "error", "error_code": "INTERNAL_ERROR", "message": str(e)}

    @server.tool()
    def get_balances(
        account_types: Optional[List[str]] = None,
        include_inactive: bool = False,
        format: str = "json",
    ) -> Dict[str, Any]:
        """Get account balances grouped by type (CASH, INVESTMENT, CREDIT, MORTGAGE, LOAN).

        Account numbers are masked by default to protect personal identifiers.

        Args:
            account_types: Optional list of account types to filter by (e.g. ['CASH', 'INVESTMENT']).
            include_inactive: Whether to include closed or zero-balance inactive accounts (default: False).
            format: Output format ('json', 'markdown', or 'table'). Default: 'json'.

        Returns:
            Dict containing net worth, totals by type, accounts count, and sanitized accounts list.
            If format is 'markdown' or 'table', includes formatted table string under 'formatted_output'.
        """
        try:
            balances = _fetch_balances_cached()

            acct_filter: set[str] = set()
            if account_types:
                for t in account_types:
                    t_up = t.strip().upper()
                    if t_up in ("CASH", "BANK", "CHECKING", "SAVINGS"):
                        acct_filter.update(["BANK", "CASH", "CHECKING", "SAVINGS"])
                    elif t_up in ("CREDIT", "CREDIT_CARD", "CREDITCARD"):
                        acct_filter.update(["CREDIT", "CREDIT_CARD"])
                    elif t_up in ("INVESTMENT", "INVESTMENTS", "BROKERAGE", "IRA", "401K"):
                        acct_filter.update(["INVESTMENT", "INVESTMENTS"])
                    elif t_up in ("MORTGAGE", "MORTGAGES"):
                        acct_filter.update(["MORTGAGE", "MORTGAGES"])
                    elif t_up in ("LOAN", "LOANS"):
                        acct_filter.update(["LOAN", "LOANS"])
                    else:
                        acct_filter.add(t_up)

            filtered: List[Dict[str, Any]] = []
            for a in balances.accounts:
                acct_type = str(a.get("account_type", "")).upper()
                if acct_filter and acct_type not in acct_filter:
                    continue
                if not include_inactive and a.get("is_closed"):
                    continue
                filtered.append(_sanitize_account_dict(a))

            if account_types is not None:
                cash_total = sum(a.get("balance", 0.0) for a in filtered if str(a.get("account_type", "")).upper() in ("BANK", "CASH", "CHECKING", "SAVINGS"))
                inv_total = sum(a.get("balance", 0.0) for a in filtered if str(a.get("account_type", "")).upper() in ("INVESTMENT", "INVESTMENTS"))
                cc_total = sum(a.get("balance", 0.0) for a in filtered if str(a.get("account_type", "")).upper() in ("CREDIT", "CREDIT_CARD"))
                mort_total = sum(a.get("balance", 0.0) for a in filtered if str(a.get("account_type", "")).upper() in ("MORTGAGE", "MORTGAGES"))
                loan_total = sum(a.get("balance", 0.0) for a in filtered if str(a.get("account_type", "")).upper() in ("LOAN", "LOANS"))
                other_assets_total = sum(a.get("balance", 0.0) for a in filtered if a.get("is_asset", True) and str(a.get("account_type", "")).upper() not in ("BANK", "CASH", "CHECKING", "SAVINGS", "INVESTMENT", "INVESTMENTS"))
                other_liab_total = sum(a.get("balance", 0.0) for a in filtered if not a.get("is_asset", True) and str(a.get("account_type", "")).upper() not in ("CREDIT", "CREDIT_CARD", "MORTGAGE", "MORTGAGES", "LOAN", "LOANS"))
                totals_by_type = {
                    "cash": round(cash_total, 2),
                    "investment": round(inv_total, 2),
                    "credit": round(cc_total, 2),
                    "credit_card": round(cc_total, 2),
                    "mortgage": round(mort_total, 2),
                    "loan": round(loan_total, 2),
                    "other_assets": round(other_assets_total, 2),
                    "other_liabilities": round(other_liab_total, 2),
                }
            else:
                totals_by_type = {
                    "cash": balances.total_cash,
                    "investment": balances.total_investment,
                    "credit": balances.total_card_liabilities,
                    "credit_card": balances.total_card_liabilities,
                    "mortgage": balances.total_mortgage,
                    "loan": balances.total_loan,
                    "other_assets": balances.total_other_assets,
                    "other_liabilities": balances.total_other_liabilities,
                }

            filtered_balances = DashboardBalances(
                as_of_date=balances.as_of_date,
                net_worth=balances.net_worth,
                total_cash=totals_by_type["cash"],
                total_investment=totals_by_type["investment"],
                total_card_liabilities=totals_by_type["credit_card"],
                total_loan=totals_by_type["loan"],
                total_mortgage=totals_by_type["mortgage"],
                total_other_assets=totals_by_type["other_assets"],
                total_other_liabilities=totals_by_type["other_liabilities"],
                accounts=filtered,
                mode=balances.mode,
            )

            res = {
                "status": "success",
                "net_worth": balances.net_worth,
                "totals_by_type": totals_by_type,
                "accounts_count": len(filtered),
                "accounts": filtered,
            }
            if format.lower() == "markdown":
                res["formatted_output"] = render_balances_markdown(filtered_balances)
            elif format.lower() == "table":
                res["formatted_output"] = render_balances_table(filtered_balances)
            return res
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "error",
                "error_code": "AUTH_REQUIRED",
                "message": _AUTH_REQUIRED_MESSAGE,
            }
        except EmpowerError as e:
            return {"status": "error", "error_code": "API_ERROR", "message": str(e)}
        except Exception as e:
            logger.exception("Unexpected error in get_balances")
            return {"status": "error", "error_code": "INTERNAL_ERROR", "message": str(e)}

    @server.tool()
    def get_holdings(
        ticker: Optional[str] = None,
        account_id: Optional[int] = None,
        aggregate_by_ticker: bool = False,
        sort_by: str = "value",
        min_value: float = 0.0,
        limit: int = 50,
        format: str = "json",
    ) -> Dict[str, Any]:
        """Query investment portfolio holdings, top positions, allocations, and quantities across all accounts.

        Use this tool when asked:
        - 'What are our top investment holdings?'
        - 'How much Apple (AAPL) or Vanguard (VTI) do we own?'
        - 'Show my investment portfolio breakdown or asset allocation.'
        - 'What positions are held in our 401(k), IRA, 529, or brokerage accounts?'

        Args:
            ticker: Optional ticker symbol to filter by (e.g. 'VTI', 'AAPL').
            account_id: Optional account ID to inspect a specific investment account.
            aggregate_by_ticker: Whether to consolidate the same ticker held across multiple accounts into a single total position (default: False). Set True when looking for top household holdings.
            sort_by: Field to sort by ('value', 'ticker', 'weight', 'shares'). Default: 'value'.
            min_value: Minimum position dollar value to include (default: 0.0). Useful to filter out fractional dust lots.
            limit: Maximum number of holdings to return (1-200, default: 50).
            format: Output format ('json', 'markdown', or 'table'). Default: 'json'.

        Returns:
            Dict containing total portfolio value, matching positions count, holdings list,
            and optionally 'formatted_output' if format is 'markdown' or 'table'.
        """
        try:
            clamped_limit = min(max(1, limit), 200)
            holdings = _fetch_holdings_cached()

            filtered: List[Dict[str, Any]] = []
            ticker_upper = ticker.strip().upper() if ticker else None

            for pos in holdings.holdings:
                if ticker_upper:
                    pos_ticker = str(pos.get("ticker") or "").upper()
                    if pos_ticker != ticker_upper:
                        continue
                if account_id is not None:
                    pos_acct_id = pos.get("user_account_id") if pos.get("user_account_id") is not None else pos.get("account_id")
                    if pos_acct_id != account_id and str(pos_acct_id) != str(account_id):
                        continue
                filtered.append(dict(pos))

            if aggregate_by_ticker:
                grouped: Dict[str, Dict[str, Any]] = {}
                for pos in filtered:
                    sym = (pos.get("ticker") or pos.get("description") or "UNKNOWN").strip().upper()
                    if sym not in grouped:
                        grouped[sym] = {
                            "ticker": pos.get("ticker") or "",
                            "cusip": pos.get("cusip") or "",
                            "description": pos.get("description") or "",
                            "holding_type": pos.get("holding_type") or "OTHER",
                            "quantity": 0.0,
                            "price": pos.get("price") or 0.0,
                            "value": 0.0,
                            "cost_basis": 0.0,
                            "accounts": [],
                        }
                    g = grouped[sym]
                    qty = pos.get("quantity") or 0.0
                    val = pos.get("value") or 0.0
                    cb = pos.get("cost_basis") or 0.0
                    g["quantity"] += qty
                    g["value"] += val
                    g["cost_basis"] += cb
                    acct_id_val = pos.get("user_account_id") if pos.get("user_account_id") is not None else pos.get("account_id")
                    g["accounts"].append({
                        "account_name": pos.get("account_name"),
                        "account_id": acct_id_val,
                        "user_account_id": acct_id_val,
                        "quantity": qty,
                        "value": val,
                    })
                aggregated_list = list(grouped.values())
                for item in aggregated_list:
                    if holdings.total_value > 0:
                        item["holding_percentage"] = round((item["value"] / holdings.total_value) * 100, 2)
                    else:
                        item["holding_percentage"] = 0.0
                    item["accounts_count"] = len(item["accounts"])
                    item["account_name"] = f"Held in {len(item['accounts'])} account(s)"
                filtered = aggregated_list

            if min_value > 0.0:
                filtered = [h for h in filtered if (h.get("value") or 0.0) >= min_value]

            sort_key = sort_by.strip().lower()
            if sort_key == "value":
                filtered.sort(key=lambda x: x.get("value") or 0.0, reverse=True)
            elif sort_key == "ticker":
                filtered.sort(key=lambda x: str(x.get("ticker") or ""))
            elif sort_key == "weight":
                filtered.sort(key=lambda x: x.get("holding_percentage") or 0.0, reverse=True)
            elif sort_key in ("shares", "quantity"):
                filtered.sort(key=lambda x: x.get("quantity") or 0.0, reverse=True)

            returned_holdings = filtered[:clamped_limit]
            res: Dict[str, Any] = {
                "status": "success",
                "total_portfolio_value": holdings.total_value,
                "total_positions_available": len(holdings.holdings),
                "matching_count": len(filtered),
                "returned_count": len(returned_holdings),
                "holdings": returned_holdings,
            }

            if format.lower() in ("markdown", "table"):
                temp_holdings = DashboardHoldings(
                    total_value=holdings.total_value,
                    holdings=returned_holdings,
                    as_of_date=holdings.as_of_date,
                    mode=holdings.mode,
                )
                if format.lower() == "markdown":
                    res["formatted_output"] = render_holdings_markdown(temp_holdings, limit=clamped_limit, preserve_order=True)
                else:
                    res["formatted_output"] = render_holdings_table(temp_holdings, limit=clamped_limit, preserve_order=True)

            return res
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "error",
                "error_code": "AUTH_REQUIRED",
                "message": _AUTH_REQUIRED_MESSAGE,
            }
        except EmpowerError as e:
            return {"status": "error", "error_code": "API_ERROR", "message": str(e)}
        except Exception as e:
            logger.exception("Unexpected error in get_holdings")
            return {"status": "error", "error_code": "INTERNAL_ERROR", "message": str(e)}

    @server.tool()
    def get_transactions(
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        days: Optional[int] = None,
        account_id: Optional[int] = None,
        category: Optional[str] = None,
        spending_only: bool = False,
        income_only: bool = False,
        transaction_type: Optional[str] = None,
        min_amount: Optional[float] = None,
        max_amount: Optional[float] = None,
        limit: int = 50,
        format: str = "json",
    ) -> Dict[str, Any]:
        """Query account activity, purchases, spending, deposits, payroll, dividends, and transfers.

        Use this tool when asked:
        - 'What did we purchase in the last 24 hours / last 7 days?'
        - 'Show recent credit card charges or grocery spending.'
        - 'Did our payroll deposit arrive?'
        - 'List all transactions for [Account].'

        Args:
            start_date: Earliest transaction date (YYYY-MM-DD). If omitted and 'days' is provided, computed automatically.
            end_date: Latest transaction date (YYYY-MM-DD). Defaults to today.
            days: Optional relative lookback in days from today (e.g. 1 for last 24 hours, 7 for last week, 30 for last month).
            account_id: Optional account ID filter.
            category: Optional category name filter (e.g. 'Groceries', 'Utilities').
            spending_only: Filter strictly for purchases/spending (excludes internal transfers, deposits, dividends). Default: False.
            income_only: Filter strictly for income/deposits. Default: False.
            transaction_type: Optional transaction type filter (e.g. 'Purchase', 'Payment', 'Deposit', 'Transfer', 'Dividend Received').
            min_amount: Minimum transaction dollar amount.
            max_amount: Maximum transaction dollar amount.
            limit: Maximum number of transactions to return (1-200, default: 50).
            format: Output format ('json', 'markdown', or 'table'). Default: 'json'.

        Returns:
            Dict containing total transaction count, net cashflow, matching count, transactions list,
            and optionally 'formatted_output' if format is 'markdown' or 'table'.
        """
        try:
            clamped_limit = min(max(1, limit), 200)

            if days is not None:
                if days < 0:
                    return {
                        "status": "error",
                        "error_code": "INVALID_ARGUMENT",
                        "message": "days must be non-negative",
                    }
                now_utc = datetime.now(timezone.utc)
                start_date = start_date or (now_utc - timedelta(days=days)).strftime("%Y-%m-%d")
                end_date = end_date or now_utc.strftime("%Y-%m-%d")

            has_post_filters = bool(
                account_id is not None
                or category
                or spending_only
                or income_only
                or transaction_type
                or min_amount is not None
                or max_amount is not None
            )

            fetch_limit = None if has_post_filters else clamped_limit
            tx_data = _fetch_transactions_cached(
                start_date=start_date,
                end_date=end_date,
                limit=fetch_limit,
            )

            filtered: List[Dict[str, Any]] = []
            category_lower = category.strip().lower() if category else None
            type_lower = transaction_type.strip().lower() if transaction_type else None

            for tx in tx_data.transactions:
                if account_id is not None:
                    tx_acct_id = tx.get("account_id")
                    tx_user_acct_id = tx.get("user_account_id")
                    if str(account_id) != str(tx_acct_id) and account_id != tx_user_acct_id:
                        continue
                if category_lower:
                    tx_cat = str(tx.get("category") or "").lower()
                    if category_lower not in tx_cat:
                        continue
                if spending_only and not tx.get("is_spending"):
                    continue
                if income_only and not tx.get("is_income"):
                    continue
                if type_lower:
                    tx_type = str(tx.get("transaction_type") or "").lower()
                    if type_lower not in tx_type:
                        continue
                amt = abs(tx.get("amount") or 0.0)
                if min_amount is not None and amt < min_amount:
                    continue
                if max_amount is not None and amt > max_amount:
                    continue

                filtered.append(tx)

            returned_tx = filtered[:clamped_limit]

            if has_post_filters:
                filtered_money_in = sum(
                    abs(t.get("amount", 0.0)) for t in filtered if t.get("is_cash_in") or t.get("is_credit") or t.get("is_income")
                )
                filtered_money_out = sum(
                    abs(t.get("amount", 0.0)) for t in filtered if t.get("is_cash_out") or t.get("is_spending")
                )
                filtered_net_cashflow = round(filtered_money_in - filtered_money_out, 2)
            else:
                filtered_money_in = tx_data.money_in
                filtered_money_out = tx_data.money_out
                filtered_net_cashflow = tx_data.net_cashflow

            res: Dict[str, Any] = {
                "status": "success",
                "total_transactions": len(filtered) if has_post_filters else tx_data.total_transactions,
                "net_cashflow": filtered_net_cashflow,
                "money_in": round(filtered_money_in, 2),
                "money_out": round(filtered_money_out, 2),
                "matching_count": len(filtered),
                "returned_count": len(returned_tx),
                "transactions": returned_tx,
            }
            if has_post_filters:
                res["period_net_cashflow"] = tx_data.net_cashflow
                res["period_total_transactions"] = tx_data.total_transactions

            if format.lower() in ("markdown", "table"):
                temp_tx = DashboardTransactions(
                    start_date=tx_data.start_date,
                    end_date=tx_data.end_date,
                    total_transactions=len(filtered) if has_post_filters else tx_data.total_transactions,
                    money_in=filtered_money_in,
                    money_out=filtered_money_out,
                    net_cashflow=filtered_net_cashflow,
                    transactions=returned_tx,
                    mode=tx_data.mode,
                )
                if format.lower() == "markdown":
                    res["formatted_output"] = render_transactions_markdown(temp_tx, limit=clamped_limit)
                else:
                    res["formatted_output"] = render_transactions_table(temp_tx, limit=clamped_limit)

            return res
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "error",
                "error_code": "AUTH_REQUIRED",
                "message": _AUTH_REQUIRED_MESSAGE,
            }
        except EmpowerError as e:
            return {"status": "error", "error_code": "API_ERROR", "message": str(e)}
        except Exception as e:
            logger.exception("Unexpected error in get_transactions")
            return {"status": "error", "error_code": "INTERNAL_ERROR", "message": str(e)}

    @server.tool()
    def check_auth_status() -> Dict[str, Any]:
        """Check whether a valid local session exists for Empower Personal Dashboard.

        Returns:
            Dict containing authenticated boolean status, session path, and guidance.
        """
        _ensure_session_fresh()
        session_file = empower_client.session_file
        exists = session_file.exists()
        if not exists and not empower_client.mock_mode:
            return {
                "status": "unauthenticated",
                "authenticated": False,
                "session_path": str(session_file),
                "message": "No session file found. Run 'empower --login' in terminal to authenticate.",
            }

        try:
            # Quick validation check: try to fetch balances
            balances = _fetch_balances_cached()
            return {
                "status": "authenticated",
                "authenticated": True,
                "session_path": str(session_file),
                "net_worth": balances.net_worth,
                "accounts_count": len(balances.accounts),
                "message": "Session is active and valid.",
            }
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "expired",
                "authenticated": False,
                "session_path": str(session_file),
                "message": "Session token has expired. Run 'empower --login' in terminal to re-authenticate.",
            }
        except Exception as e:
            return {
                "status": "error",
                "authenticated": False,
                "session_path": str(session_file),
                "message": f"Session verification error: {e}",
            }

    @server.tool()
    def export_data(
        destination_dir: str = "./data",
        scope: str = "all",
        export_csv: bool = True,
        export_beancount: bool = False,
        beancount_map_path: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Export Empower Personal Dashboard data to disk in JSON, JSONL, CSV, and Beancount formats.

        Directly mirrors the CLI bulk export functionality (`empower --all --csv --output ...`).

        Args:
            destination_dir: Directory where export files will be written (default: './data').
            scope: Data domain to export ('all', 'balances', 'holdings', 'transactions'). Default: 'all'.
            export_csv: Whether to write companion .csv files alongside JSON (default: True).
            export_beancount: Whether to generate Beancount plain-text ledger files (.bean) (default: False).
            beancount_map_path: Optional path to YAML/JSON Beancount account/category mapping configuration.
            start_date: Optional earliest date for transactions export (YYYY-MM-DD). If omitted, exports all historical transactions.
            end_date: Optional latest date for transactions export (YYYY-MM-DD). Defaults to today.
            limit: Optional maximum record limit for transactions.

        Returns:
            Dict containing export status, destination path, list of files created with record counts, and summary.
        """
        dest_dir: Optional[PinnedDir] = None
        try:
            VALID_SCOPES = ("all", "balances", "holdings", "transactions")
            scope_clean = scope.strip().lower()
            if scope_clean not in VALID_SCOPES:
                return {
                    "status": "error",
                    "error_code": "INVALID_ARGUMENT",
                    "message": f"Invalid scope '{scope}'. Supported scopes: {', '.join(VALID_SCOPES)}.",
                }

            raw_dest = Path(destination_dir).expanduser()
            # Refuse a symlink or Windows junction (which ``is_symlink()`` misses)
            # before ``resolve()`` silently follows it.
            if is_link_like_path(raw_dest):
                return {
                    "status": "error",
                    "error_code": "ACCESS_DENIED",
                    "message": f"destination_dir '{destination_dir}' cannot be a symlink.",
                }
            if any(is_link_like_path(parent) for parent in raw_dest.parents):
                return {
                    "status": "error",
                    "error_code": "ACCESS_DENIED",
                    "message": f"destination_dir '{destination_dir}' has symlinked parents.",
                }

            export_root = Path(os.environ.get("EMPOWER_EXPORT_ROOT", "./data")).expanduser().resolve()
            dest_path = raw_dest.resolve()
            try:
                dest_path.relative_to(export_root)
            except ValueError:
                return {
                    "status": "error",
                    "error_code": "ACCESS_DENIED",
                    "message": (
                        f"destination_dir '{destination_dir}' resolves to '{dest_path}' which is outside "
                        f"the authorized export root '{export_root}'. Configure EMPOWER_EXPORT_ROOT if needed."
                    ),
                }

            if dest_path.is_symlink():
                return {
                    "status": "error",
                    "error_code": "ACCESS_DENIED",
                    "message": f"destination_dir '{destination_dir}' cannot be a symlink.",
                }

            # Pin the authorized directory by fd before the (slow) fetches: every
            # export write below is made relative to it, so renaming or swapping
            # a path component afterwards cannot redirect the output (#133).
            try:
                dest_dir = PinnedDir(dest_path, create=True)
            except ValueError as e:
                return {"status": "error", "error_code": "ACCESS_DENIED", "message": str(e)}
            files_created: List[Dict[str, Any]] = []

            def _check_symlink(target_file: Path) -> Optional[Dict[str, Any]]:
                """Return an ACCESS_DENIED payload when target_file is a symlink."""
                if target_file.is_symlink():
                    return {
                        "status": "error",
                        "error_code": "ACCESS_DENIED",
                        "message": f"Refusing to write to symlinked destination file '{target_file}'.",
                    }
                return None

            do_balances = scope_clean in ("all", "balances")
            do_holdings = scope_clean in ("all", "holdings")
            do_transactions = scope_clean in ("all", "transactions")

            balances: Optional[DashboardBalances] = None
            holdings: Optional[DashboardHoldings] = None
            tx_data: Optional[DashboardTransactions] = None
            beancount_warnings: List[str] = []

            if do_balances:
                balances = _fetch_balances_cached()
                b_json_path = dest_path / "empower_balances.json"
                sym_err = _check_symlink(b_json_path)
                if sym_err:
                    return sym_err
                dest_dir.write_atomic(
                    b_json_path.name, lambda f: json.dump(balances.to_dict(), f, indent=2, ensure_ascii=False)
                )
                files_created.append({"file": str(b_json_path), "format": "json", "records": len(balances.accounts)})

                if export_csv:
                    b_csv_path = dest_path / "empower_balances.csv"
                    sym_err = _check_symlink(b_csv_path)
                    if sym_err:
                        return sym_err
                    dest_dir.write_atomic(b_csv_path.name, lambda f: write_balances_csv(balances, f), newline="")
                    files_created.append({"file": str(b_csv_path), "format": "csv", "records": len(balances.accounts)})

            if do_holdings:
                holdings = _fetch_holdings_cached()
                h_json_path = dest_path / "empower_holdings.json"
                sym_err = _check_symlink(h_json_path)
                if sym_err:
                    return sym_err
                dest_dir.write_atomic(
                    h_json_path.name, lambda f: json.dump(holdings.to_dict(), f, indent=2, ensure_ascii=False)
                )
                files_created.append({"file": str(h_json_path), "format": "json", "records": len(holdings.holdings)})

                if export_csv:
                    h_csv_path = dest_path / "empower_holdings.csv"
                    sym_err = _check_symlink(h_csv_path)
                    if sym_err:
                        return sym_err
                    dest_dir.write_atomic(h_csv_path.name, lambda f: write_holdings_csv(holdings, f), newline="")
                    files_created.append({"file": str(h_csv_path), "format": "csv", "records": len(holdings.holdings)})

            if do_transactions:
                s_date = start_date
                e_date = end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                tx_data = _fetch_transactions_cached(start_date=s_date, end_date=e_date, limit=limit)

                t_jsonl_path = dest_path / "empower_transactions.jsonl"
                sym_err = _check_symlink(t_jsonl_path)
                if sym_err:
                    return sym_err

                def _write_jsonl(f: Any) -> None:
                    for t in tx_data.transactions:
                        f.write(json.dumps(t, ensure_ascii=False) + "\n")

                dest_dir.write_atomic(t_jsonl_path.name, _write_jsonl)
                files_created.append({"file": str(t_jsonl_path), "format": "jsonl", "records": len(tx_data.transactions)})

                if export_csv:
                    t_csv_path = dest_path / "empower_transactions.csv"
                    sym_err = _check_symlink(t_csv_path)
                    if sym_err:
                        return sym_err
                    dest_dir.write_atomic(t_csv_path.name, lambda f: write_transactions_csv(tx_data, f), newline="")
                    files_created.append({"file": str(t_csv_path), "format": "csv", "records": len(tx_data.transactions)})

            beancount_warnings: List[str] = []
            if export_beancount:
                from empower_personal_dashboard.beancount import BeancountGenerator, BeancountMapper

                if beancount_map_path:
                    raw_map = Path(beancount_map_path).expanduser()
                    if is_link_like_path(raw_map):
                        return {
                            "status": "error",
                            "error_code": "ACCESS_DENIED",
                            "message": f"beancount_map_path '{beancount_map_path}' cannot be a symlink.",
                        }
                    if any(is_link_like_path(parent) for parent in raw_map.parents):
                        return {
                            "status": "error",
                            "error_code": "ACCESS_DENIED",
                            "message": f"beancount_map_path '{beancount_map_path}' has symlinked parents.",
                        }
                    resolved_map = raw_map.resolve()
                    if resolved_map.suffix.lower() not in (".yaml", ".yml", ".json"):
                        return {
                            "status": "error",
                            "error_code": "INVALID_ARGUMENT",
                            "message": f"beancount_map_path '{beancount_map_path}' must have a .yaml, .yml, or .json extension.",
                        }
                    allowed_roots = [
                        export_root,
                        Path.cwd().resolve(),
                        Path.home().resolve(),
                    ]
                    is_allowed = any(resolved_map.is_relative_to(root) for root in allowed_roots)
                    if not is_allowed:
                        return {
                            "status": "error",
                            "error_code": "ACCESS_DENIED",
                            "message": (
                                f"beancount_map_path '{beancount_map_path}' resolves to '{resolved_map}' "
                                f"which is outside approved configuration directories."
                            ),
                        }

                if balances is None:
                    try:
                        balances = _fetch_balances_cached()
                    except Exception as e:
                        logger.warning("Beancount export: balances unavailable: %s", e)
                        beancount_warnings.append(f"Balances unavailable; ledger omits balance data: {e}")

                b_mapper = BeancountMapper(mapping_path=beancount_map_path)
                b_gen = BeancountGenerator(mapper=b_mapper)
                ledger_dir = dest_path / "ledger"
                sym_err = _check_symlink(ledger_dir)
                if sym_err:
                    return sym_err

                for bean_file_name in ("main.bean", "accounts.bean", "balances.bean", "holdings.bean", "prices.bean", "transactions.bean"):
                    bean_target = ledger_dir / bean_file_name
                    bean_err = _check_symlink(bean_target)
                    if bean_err:
                        return bean_err

                # Pin ledger/ relative to the already-pinned export directory:
                # the generator still refuses a destination already swapped for
                # a symlink, and a swap after that check cannot redirect the
                # ledger outside the authorized root (#167).
                b_files = b_gen.export_modular_ledger(
                    destination_dir=ledger_dir,
                    balances=balances,
                    holdings=holdings,
                    transactions=tx_data,
                    parent_dir=dest_dir,
                )
                for bf in b_files:
                    files_created.append({"file": str(bf), "format": "beancount", "records": None})

            resp: Dict[str, Any] = {
                "status": "success",
                "destination_dir": str(dest_path),
                "scope": scope,
                "files_count": len(files_created),
                "files": files_created,
                "summary": f"Successfully exported {len(files_created)} file(s) to {dest_path}.",
            }
            if beancount_warnings:
                resp["warnings"] = beancount_warnings
            return resp
        except (SessionExpiredError, RequireTwoFactorException):
            return {
                "status": "error",
                "error_code": "AUTH_REQUIRED",
                "message": _AUTH_REQUIRED_MESSAGE,
            }
        except Exception as e:
            logger.exception("Unexpected error in export_data")
            return {"status": "error", "error_code": "EXPORT_ERROR", "message": str(e)}
        finally:
            if dest_dir is not None:
                dest_dir.close()

    @server.tool()
    def get_export_options() -> Dict[str, Any]:
        """Discover available export formats, CLI commands, and destination configurations.

        Returns:
            Dict outlining supported formats (JSON, JSONL, CSV, Markdown, Table, Beancount), scopes, CLI flags, and usage examples.
        """
        return {
            "status": "success",
            "supported_formats": ["json", "jsonl", "csv", "markdown", "table", "beancount"],
            "data_scopes": ["all", "balances", "holdings", "transactions"],
            "cli_examples": {
                "bulk_export_csv": "empower --all --csv",
                "beancount_modular_export": "empower --all --beancount --output-beancount ./ledger",
                "beancount_single_ledger": "empower --all --beancount --output-beancount data/empower.bean",
                "balances_markdown": "empower --balances --format markdown",
                "holdings_table": "empower --holdings --format table --limit 50",
                "filtered_transactions_csv": "empower --transactions --start-date 2026-01-01 --csv --output-transactions data/tx.json",
                "silent_cron_export": "empower --all --csv --quiet",
            },
            "mcp_export_tool": "Call export_data(destination_dir='./data', scope='all', export_csv=True, export_beancount=True) to trigger programmatic exports directly.",
        }

    # -------------------------------------------------------------------------
    # Resources
    # -------------------------------------------------------------------------

    @server.resource("empower://balances/summary")
    def get_balances_resource() -> str:
        """Resource exposing real-time net worth and asset class totals as JSON."""
        res = get_net_worth_summary()
        return json.dumps(res, indent=2)

    @server.resource("empower://holdings/portfolio")
    def get_holdings_resource() -> str:
        """Resource exposing investment portfolio positions as JSON."""
        res = get_holdings(limit=100)
        return json.dumps(res, indent=2)

    @server.resource("empower://accounts/list")
    def get_accounts_resource() -> str:
        """Resource exposing linked financial accounts list as JSON."""
        res = get_balances(include_inactive=False)
        return json.dumps(res, indent=2)

    @server.resource("empower://beancount/prices")
    def get_beancount_prices_resource() -> str:
        """Resource exposing investment commodity prices as Beancount price directives."""
        try:
            holdings = _fetch_holdings_cached()
            from empower_personal_dashboard.beancount import BeancountGenerator

            gen = BeancountGenerator()
            return gen.generate_prices_bean(holdings)
        except (SessionExpiredError, RequireTwoFactorException):
            return _AUTH_REQUIRED_BEANCOUNT_COMMENT
        except EmpowerError as e:
            return f";; ERROR [API_ERROR]: Empower API error: {e}\n"
        except Exception as e:
            logger.exception("Unexpected error in get_beancount_prices_resource")
            return f";; ERROR [INTERNAL_ERROR]: {e}\n"

    @server.resource("empower://beancount/balances")
    def get_beancount_balances_resource() -> str:
        """Resource exposing accounts and commodity balances as Beancount directives."""
        try:
            balances = _fetch_balances_cached()
            holdings = _fetch_holdings_cached()
            from empower_personal_dashboard.beancount import BeancountGenerator

            gen = BeancountGenerator()
            return gen.generate_accounts_bean(balances, holdings) + "\n" + gen.generate_balances_bean(balances, holdings)
        except (SessionExpiredError, RequireTwoFactorException):
            return _AUTH_REQUIRED_BEANCOUNT_COMMENT
        except EmpowerError as e:
            return f";; ERROR [API_ERROR]: Empower API error: {e}\n"
        except Exception as e:
            logger.exception("Unexpected error in get_beancount_balances_resource")
            return f";; ERROR [INTERNAL_ERROR]: {e}\n"

    @server.resource("empower://beancount/transactions")
    def get_beancount_transactions_resource() -> str:
        """Resource exposing recent transactions as balanced Beancount double-entry directives."""
        try:
            now = datetime.now(timezone.utc)
            start_of_year = f"{now.year}-01-01"
            today = now.strftime("%Y-%m-%d")
            tx_data = _fetch_transactions_cached(start_date=start_of_year, end_date=today, limit=100)
            balances = None
            try:
                balances = _fetch_balances_cached()
            except Exception as e:
                logger.warning("Could not fetch balances to enrich Beancount transactions resource: %s", e)
            from empower_personal_dashboard.beancount import BeancountGenerator

            gen = BeancountGenerator()
            return gen.generate_transactions_bean(tx_data, balances=balances)
        except (SessionExpiredError, RequireTwoFactorException):
            return _AUTH_REQUIRED_BEANCOUNT_COMMENT
        except EmpowerError as e:
            return f";; ERROR [API_ERROR]: Empower API error: {e}\n"
        except Exception as e:
            logger.exception("Unexpected error in get_beancount_transactions_resource")
            return f";; ERROR [INTERNAL_ERROR]: {e}\n"

    @server.resource("empower://export/options")
    def get_export_options_resource() -> str:
        """Resource exposing export options, formats, and CLI flags as markdown."""
        return (
            "# Empower Personal Dashboard Export Options\n\n"
            "## CLI Export Commands\n"
            "- Bulk export JSON + CSV: `empower --all --csv`\n"
            "- Beancount modular ledger: `empower --all --beancount --output-beancount ./ledger`\n"
            "- Balances to Markdown: `empower --balances --format markdown`\n"
            "- Holdings to Table: `empower --holdings --format table --limit 50`\n"
            "- Date-filtered transactions: `empower --transactions --start-date YYYY-01-01 --csv`\n\n"
            "## Supported Formats\n"
            "1. **JSON**: Full hierarchical state dictionaries.\n"
            "2. **JSONL**: Newline-delimited JSON stream for transaction ledgers.\n"
            "3. **CSV**: Flat tabular companion files for Excel and spreadsheets.\n"
            "4. **Markdown**: Formatted tables for direct note embedding.\n"
            "5. **Table**: ASCII console tables for terminal audits.\n"
            "6. **Beancount**: Double-entry plain-text accounting directives (.bean) with Direct Firm Naming and lot tracking.\n"
        )

    # -------------------------------------------------------------------------
    # Prompts
    # -------------------------------------------------------------------------

    @server.prompt()
    def portfolio_review(risk_profile: str = "moderate") -> str:
        """Prompt template for auditing portfolio asset allocation and cash drag."""
        return (
            f"Please conduct an in-depth portfolio review with a {risk_profile} risk tolerance. "
            "Follow these steps:\n"
            "1. Call `get_net_worth_summary` to understand total net worth and asset breakdown.\n"
            "2. Call `get_holdings` to inspect security positions and allocations.\n"
            "3. Analyze cash drag, equity vs fixed-income balance, and single-stock concentration.\n"
            "4. Provide a structured summary with actionable recommendations."
        )

    @server.prompt()
    def spending_audit(days: int = 90) -> str:
        """Prompt template for analyzing recent transactions, recurring expenses, and burn rate."""
        return (
            f"Please perform a cashflow and spending audit over the past {days} days. "
            "Follow these steps:\n"
            "1. Call `get_transactions` for the specified timeframe.\n"
            "2. Group expenses by category and identify the highest expenditure buckets.\n"
            "3. Identify recurring subscriptions and check for unexpected spikes or fee charges.\n"
            "4. Summarize net cashflow (income vs expenses) and highlight potential budget savings."
        )

    @server.prompt()
    def recent_purchases_audit(days: int = 7) -> str:
        """Prompt template for inspecting recent spending, card charges, and retail purchases."""
        return (
            f"Please review retail purchases and spending over the last {days} days. "
            "Follow these steps:\n"
            f"1. Call `get_transactions(days={days}, spending_only=True)`.\n"
            "2. Identify all posted charges, amounts, and merchants.\n"
            "3. Highlight any unusual charges or recurring subscription renewals.\n"
            "4. Provide a clear spending breakdown table."
        )

    @server.prompt()
    def top_holdings_review(limit: int = 10) -> str:
        """Prompt template for summarizing top investment holdings across all accounts."""
        return (
            f"Please provide an analysis of our top {limit} investment holdings. "
            "Follow these steps:\n"
            f"1. Call `get_holdings(aggregate_by_ticker=True, sort_by='value', limit={limit})`.\n"
            "2. Present the top positions in a table with value, asset class, and portfolio weight.\n"
            "3. Identify single-stock concentration risks and equity/fixed-income balance.\n"
            "4. Highlight any positions held across multiple accounts."
        )

    return server


# --- HTTP (SSE) transport client authentication (issue #136) ---------------------------
#
# Every MCP client that reaches the HTTP app acts with the owner's Empower session, so
# the HTTP transport is only served unauthenticated on loopback. A small pure-ASGI
# middleware is used instead of the SDK's own auth hooks: FastMCP's ``auth`` /
# ``token_verifier`` constructor arguments are OAuth resource-server plumbing whose
# signatures differ between mcp 1.x and 2.x (and are absent in early 1.x), while a
# wrapper around the returned ASGI app behaves the same on every supported SDK version.

MCP_AUTH_TOKEN_ENV = "EMPOWER_MCP_AUTH_TOKEN"
_MIN_MCP_AUTH_TOKEN_LENGTH = 32
_TOKEN_HINT = "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"


class MCPTransportSecurityError(RuntimeError):
    """Raised when an HTTP MCP transport would be served without adequate authentication."""


def _normalize_bind_host(host: Optional[str]) -> str:
    """Return the bindable spelling of ``host``: trimmed, unbracketed, lowercase ``localhost``.

    The SDK enables its Host/Origin check only for the exact spellings ``127.0.0.1``,
    ``localhost`` and ``::1``, and uvicorn cannot resolve bracketed IPv6, so every host
    must go through here before it reaches either of them. Brackets are only removed
    from an IPv6 literal, so the result is stable: normalizing it again changes nothing.
    """
    candidate = (host or "").strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        try:
            ipaddress.IPv6Address(candidate[1:-1])
        except ValueError:
            return candidate
        return candidate[1:-1]
    return "localhost" if candidate.lower() == "localhost" else candidate


def _is_loopback_host(host: Optional[str]) -> bool:
    """Return True only for loopback hosts protected by the MCP SDK defaults."""
    return _normalize_bind_host(host) in {"127.0.0.1", "localhost", "::1"}


def _validate_auth_token(token: str, source_name: str = "auth_token") -> None:
    """Validate bearer token length and character set.

    Raises:
        MCPTransportSecurityError: if the token is too short or contains invalid characters.
            The exception message never includes the token value.
    """
    if len(token) < _MIN_MCP_AUTH_TOKEN_LENGTH:
        raise MCPTransportSecurityError(
            f"{source_name} is too short; use a random secret of at least "
            f"{_MIN_MCP_AUTH_TOKEN_LENGTH} characters (for example: {_TOKEN_HINT})."
        )
    if not token.isascii() or any(not (33 <= ord(ch) <= 126) for ch in token):
        raise MCPTransportSecurityError(
            f"{source_name} must contain only printable ASCII characters without "
            f"spaces (for example: {_TOKEN_HINT})."
        )


def _resolve_http_auth_token(
    host: str,
    require_auth: bool,
    environ: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Return the bearer token to enforce, or None when unauthenticated loopback is allowed.

    Raises:
        MCPTransportSecurityError: if the configuration would expose the owner's session.
            Messages never include the token value.
    """
    env = os.environ if environ is None else environ
    raw_token = env.get(MCP_AUTH_TOKEN_ENV) or ""
    token = raw_token.strip()
    if raw_token:
        _validate_auth_token(token, MCP_AUTH_TOKEN_ENV)
        return token
    if require_auth:
        raise MCPTransportSecurityError(
            f"--require-auth was given but {MCP_AUTH_TOKEN_ENV} is not set. Set it to a random "
            f"secret of at least {_MIN_MCP_AUTH_TOKEN_LENGTH} characters (for example: {_TOKEN_HINT})."
        )
    if not _is_loopback_host(host):
        raise MCPTransportSecurityError(
            f"Refusing to serve the MCP server over HTTP on non-loopback host '{host}' without "
            f"client authentication: any client that can reach it would get the owner's Empower "
            f"data. Either bind to 127.0.0.1 (the default), or set {MCP_AUTH_TOKEN_ENV} to a random "
            f"secret of at least {_MIN_MCP_AUTH_TOKEN_LENGTH} characters (for example: {_TOKEN_HINT}) "
            f"and send it from clients as 'Authorization: Bearer <token>'."
        )
    return None


class BearerTokenAuthMiddleware:
    """Pure-ASGI middleware requiring ``Authorization: Bearer <token>`` on every request.

    Works with any ASGI app (FastMCP ``sse_app()`` on mcp 1.x and 2.x). The token is
    compared in constant time and is never logged or echoed back. Lifespan events pass
    through untouched; unauthenticated HTTP requests get 401 and websockets are closed.
    """

    def __init__(self, app: Any, token: str) -> None:
        """Initialize the middleware with an ASGI app and a bearer token to enforce."""
        try:
            _validate_auth_token(token or "", "token")
        except MCPTransportSecurityError as exc:
            raise ValueError(str(exc)) from exc
        self.app = app
        self._expected = token.encode("utf-8")

    def _is_authorized(self, headers: Any) -> bool:
        """Check if the request headers contain a valid bearer token (constant-time comparison)."""
        values = [value for key, value in headers if key.lower() == b"authorization"]
        if len(values) != 1:
            return False
        scheme, _, credentials = values[0].strip().partition(b" ")
        if scheme.lower() != b"bearer":
            return False
        return hmac.compare_digest(credentials.strip(), self._expected)

    async def __call__(self, scope: Dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        """Enforce bearer token on HTTP and WebSocket, pass through lifespan and authorized requests."""
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket") or self._is_authorized(scope.get("headers") or []):
            await self.app(scope, receive, send)
            return
        logger.warning("Rejected MCP %s request with a missing or invalid bearer token.", scope_type)
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = json.dumps(
            {"error": "invalid_token", "error_description": "Missing or invalid bearer token."}
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"www-authenticate", b'Bearer realm="empower-mcp"'),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _host_check_disabled_settings() -> Any:
    """Return SDK transport-security settings with the Host/Origin check turned off.

    Returns None if the SDK has no ``TransportSecuritySettings``; mcp 2.x then falls back
    to its own default, which is stricter (not weaker) for loopback binds.
    """
    try:
        from mcp.server.transport_security import TransportSecuritySettings
    except ImportError:
        return None
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def build_sse_app(server: Any, *, host: str = "127.0.0.1", auth_token: Optional[str] = None) -> Any:
    """Build the SSE ASGI app for ``server`` and wrap it with bearer auth when a token is given.

    Portable across mcp 1.x (``sse_app(mount_path=None)``, transport security on
    ``server.settings``) and mcp 2.x (``sse_app(*, host=..., transport_security=...)``).
    Both SDKs enable a Host/Origin (DNS-rebinding) check for loopback hosts that only
    accepts localhost names. It is kept for unauthenticated loopback use. It is turned off
    when a bearer token is configured (the token is the control, and a tunnel or reverse
    proxy forwards a public Host header) and on non-loopback hosts, matching mcp 2.x.
    """
    host = _normalize_bind_host(host)
    if auth_token is not None:
        _validate_auth_token(auth_token, "auth_token")
    elif not _is_loopback_host(host):
        raise MCPTransportSecurityError(
            f"Refusing to build an unauthenticated SSE app for non-loopback host '{host}'. "
            f"Provide a bearer token (see {MCP_AUTH_TOKEN_ENV})."
        )
    sse_app = getattr(server, "sse_app", None)
    if not callable(sse_app):
        raise MCPTransportSecurityError(
            "The installed 'mcp' package does not provide an SSE app; upgrade it with "
            "pip install --upgrade 'empower-personal-dashboard[mcp]'."
        )
    try:
        params = inspect.signature(sse_app).parameters
    except (TypeError, ValueError):
        params = {}  # type: ignore[assignment]
    if "host" in params:
        sdk_kwargs: Dict[str, Any] = {"host": host}
        if auth_token is not None and "transport_security" in params:
            sdk_kwargs["transport_security"] = _host_check_disabled_settings()
        app = sse_app(**sdk_kwargs)
    else:
        # mcp 1.x reads settings.transport_security only while building the app, so
        # override it for this call and restore it: later builds keep the SDK default.
        settings = getattr(server, "settings", None)
        saved = getattr(settings, "transport_security", None)
        if auth_token is None and (saved is None or not getattr(saved, "enable_dns_rebinding_protection", True)):
            raise MCPTransportSecurityError(
                "This MCP server has no active Host/Origin check, so an unauthenticated "
                "loopback server would be open to DNS rebinding. Upgrade to mcp>=1.23.0 and "
                f"leave the check on, or set {MCP_AUTH_TOKEN_ENV} and send it from clients."
            )
        override = auth_token is not None and saved is not None
        if override:
            settings.transport_security = None
        try:
            app = sse_app()
        finally:
            if override:
                settings.transport_security = saved
    return BearerTokenAuthMiddleware(app, auth_token) if auth_token is not None else app


def _serve_http_app(app: Any, *, host: str, port: int, log_level: str = "info") -> None:
    """Serve an ASGI app with uvicorn (a dependency of the mcp SDK). Binds a real socket."""
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level=log_level)


def main() -> None:
    """CLI entrypoint for running the empower-mcp server."""
    parser = argparse.ArgumentParser(
        description="Empower Personal Dashboard Model Context Protocol (MCP) Server",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Run in standard stdio mode (Claude Desktop, Antigravity CLI, Cursor)
  empower-mcp

  # Run in SSE HTTP mode on loopback (default host 127.0.0.1)
  empower-mcp --transport sse --port 8000

  # Serve SSE on all interfaces: a bearer token is mandatory off loopback
  export EMPOWER_MCP_AUTH_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  empower-mcp --transport sse --port 8000 --host 0.0.0.0

  # Run in offline sandbox mode (synthetic mock data, no network required)
  empower-mcp --sandbox
        """,
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse"],
        default="stdio",
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to listen on when using SSE transport (default: 8000)",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help=(
            "Host address to bind when using SSE transport (default: 127.0.0.1). "
            f"Non-loopback hosts require {MCP_AUTH_TOKEN_ENV}."
        ),
    )
    parser.add_argument(
        "--require-auth",
        action="store_true",
        help=(
            f"Require the {MCP_AUTH_TOKEN_ENV} bearer token for SSE even on loopback "
            "(recommended behind a tunnel or reverse proxy, or on shared machines)"
        ),
    )
    parser.add_argument(
        "--session-path",
        default=None,
        help="Path to saved session JSON file (default: ~/.empower_personal_dashboard_session.json)",
    )
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="Run in offline sandbox mode using synthetic financial mock data",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging to stderr",
    )

    args = parser.parse_args()

    if args.debug:
        logging.basicConfig(level=logging.DEBUG, format="[%(asctime)s] [%(levelname)s] %(message)s")
    else:
        logging.basicConfig(level=logging.INFO, format="%(message)s")

    if FastMCP is None:
        sys.stderr.write(
            "Error: The 'mcp' package is required to run the MCP server.\n"
            "Please install it with:\n"
            "    pip install 'empower-personal-dashboard[mcp]'\n"
        )
        sys.exit(1)

    http_auth_token: Optional[str] = None
    if args.transport != "stdio":
        try:
            http_auth_token = _resolve_http_auth_token(args.host, args.require_auth)
        except MCPTransportSecurityError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(2)

    client: Optional[EmpowerDashboardClient] = None

    def _mcp_password_provider() -> Optional[str]:
        username = client.username if client is not None else None
        if not username:
            username = os.environ.get("EMPOWER_USERNAME") or os.environ.get("PERSONAL_CAPITAL_EMAIL")
        return resolve_password(
            username=username,
            credential_helper=os.environ.get("EMPOWER_CREDENTIAL_HELPER"),
        )

    # Initialize client
    client = EmpowerDashboardClient(
        session_file=args.session_path,
        mock_mode=args.sandbox,
        debug=args.debug,
        password_provider=_mcp_password_provider,
    )

    server = create_mcp_server(client=client)

    if args.transport == "stdio":
        server.run(transport="stdio")
    elif args.transport == "sse":
        if http_auth_token:
            logger.info(f"SSE transport: bearer token authentication enabled ({MCP_AUTH_TOKEN_ENV}).")
            if not _is_loopback_host(args.host):
                logger.warning(
                    "SSE transport on %s serves plain HTTP: the bearer token is sent unencrypted. "
                    "Terminate TLS at a reverse proxy or tunnel.",
                    args.host,
                )
        else:
            logger.warning(
                f"SSE transport on loopback {args.host}:{args.port} without client authentication; "
                f"any local process can use this Empower session. Set {MCP_AUTH_TOKEN_ENV} to require a token."
            )
        bind_host = _normalize_bind_host(args.host)
        try:
            app = build_sse_app(server, host=bind_host, auth_token=http_auth_token)
        except MCPTransportSecurityError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(2)
        _serve_http_app(app, host=bind_host, port=args.port, log_level="debug" if args.debug else "info")


if __name__ == "__main__":
    main()
