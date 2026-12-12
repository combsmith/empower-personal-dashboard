"""
test_mcp_server.py — Unit tests for Empower Personal Dashboard FastMCP server.
"""

import asyncio
import errno
import functools
import inspect
import json
import os
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from empower_personal_dashboard.client import EmpowerDashboardClient
from empower_personal_dashboard.exceptions import EmpowerError, SessionExpiredError
from empower_personal_dashboard.mcp_server import (
    FastMCP,
    _DataCache,
    _mask_account_identifier,
    create_mcp_server,
)


class _FakeFastMCP:
    """Lightweight test double for FastMCP used when the optional 'mcp' package is not installed.

    Note:
        This fallback binds arguments via ``inspect.signature(fn).bind(...)`` to reject
        unknown or missing arguments, but does not perform full Pydantic schema coercion
        or structured-content wrapping. Full protocol validation runs in CI where the
        ``mcp`` extra is installed.
    """

    def __init__(self, name: str, instructions: str = "") -> None:
        """Initialize the fake MCP server registry."""
        self.name = name
        self.instructions = instructions
        self._tools: dict = {}
        self._resources: dict = {}
        self._prompts: dict = {}

    def tool(self):
        """Register a tool callable."""
        def decorator(fn):
            """Store tool callable by function name."""
            self._tools[fn.__name__] = fn
            return fn

        return decorator

    def resource(self, uri: str):
        """Register a resource callable by URI."""
        def decorator(fn):
            """Store resource callable by URI."""
            self._resources[uri] = fn
            return fn

        return decorator

    def prompt(self):
        """Register a prompt callable."""
        def decorator(fn):
            """Store prompt callable by function name."""
            self._prompts[fn.__name__] = fn
            return fn

        return decorator

    async def list_tools(self):
        """List registered tool descriptors."""
        return [types.SimpleNamespace(name=n) for n in self._tools]

    async def list_resources(self):
        """List registered resource descriptors."""
        return [types.SimpleNamespace(uri=u) for u in self._resources]

    async def list_prompts(self):
        """List registered prompt descriptors."""
        return [types.SimpleNamespace(name=n) for n in self._prompts]

    async def call_tool(self, name: str, arguments: dict):
        """Invoke a registered tool after validating arguments against its signature."""
        if name not in self._tools:
            raise ValueError(f"Unknown tool: {name}")
        fn = self._tools[name]
        sig = inspect.signature(fn)
        bound = sig.bind(**(arguments or {}))
        bound.apply_defaults()
        res = fn(*bound.args, **bound.kwargs)
        text = res if isinstance(res, str) else json.dumps(res, default=str)
        return types.SimpleNamespace(
            is_error=False,
            content=[types.SimpleNamespace(text=text)],
        )

    async def read_resource(self, uri: str):
        """Read a registered resource by URI."""
        if uri not in self._resources:
            raise ValueError(f"Unknown resource: {uri}")
        return [self._resources[uri]()]

    async def get_prompt(self, name: str, arguments: dict):
        """Render a registered prompt by name after validating arguments against its signature."""
        if name not in self._prompts:
            raise ValueError(f"Unknown prompt: {name}")
        fn = self._prompts[name]
        sig = inspect.signature(fn)
        bound = sig.bind(**(arguments or {}))
        bound.apply_defaults()
        res = fn(*bound.args, **bound.kwargs)
        return types.SimpleNamespace(
            messages=[types.SimpleNamespace(content=types.SimpleNamespace(text=res))]
        )


def requires_fastmcp(test):
    """Run the test body using real FastMCP when installed, or _FakeFastMCP otherwise."""

    @functools.wraps(test)
    def wrapper(self, *args, **kwargs):
        """Execute test with FastMCP or the _FakeFastMCP test double."""
        if FastMCP is None:
            with patch("empower_personal_dashboard.mcp_server.FastMCP", _FakeFastMCP):
                self.client = EmpowerDashboardClient(mock_mode=True)
                self.server = create_mcp_server(client=self.client)
                return test(self, *args, **kwargs)
        return test(self, *args, **kwargs)

    return wrapper


class TestMCPServer(unittest.TestCase):
    def setUp(self) -> None:
        if FastMCP is not None:
            self.client = EmpowerDashboardClient(mock_mode=True)
            self.server = create_mcp_server(client=self.client)
        else:
            self.client = None
            self.server = None

    def test_mask_account_identifier(self) -> None:
        self.assertEqual(_mask_account_identifier(""), "")
        self.assertEqual(_mask_account_identifier(None), "")
        self.assertEqual(_mask_account_identifier("1234"), "1234")
        self.assertEqual(_mask_account_identifier("9876543210"), "****3210")
        self.assertEqual(_mask_account_identifier("123"), "123")

    @requires_fastmcp
    def test_create_mcp_server_registration(self) -> None:
        async def run_check() -> None:
            tools = await self.server.list_tools()
            tool_names = [t.name for t in tools]
            self.assertIn("get_net_worth_summary", tool_names)
            self.assertIn("get_balances", tool_names)
            self.assertIn("get_holdings", tool_names)
            self.assertIn("get_transactions", tool_names)
            self.assertIn("check_auth_status", tool_names)
            self.assertIn("export_data", tool_names)
            self.assertIn("get_export_options", tool_names)

            resources = await self.server.list_resources()
            resource_uris = [str(r.uri) for r in resources]
            self.assertIn("empower://balances/summary", resource_uris)
            self.assertIn("empower://holdings/portfolio", resource_uris)
            self.assertIn("empower://accounts/list", resource_uris)
            self.assertIn("empower://export/options", resource_uris)

            prompts = await self.server.list_prompts()
            prompt_names = [p.name for p in prompts]
            self.assertIn("portfolio_review", prompt_names)
            self.assertIn("spending_audit", prompt_names)
            self.assertIn("recent_purchases_audit", prompt_names)
            self.assertIn("top_holdings_review", prompt_names)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_create_mcp_server_configures_password_provider(self) -> None:
        client = EmpowerDashboardClient(mock_mode=True)
        self.assertIsNone(client.password_provider)
        create_mcp_server(client=client)
        self.assertIsNotNone(client.password_provider)

    @requires_fastmcp
    @patch("empower_personal_dashboard.mcp_server.resolve_password")
    def test_mcp_password_provider_respects_falsy_empower_keyring(self, mock_resolve) -> None:
        client = EmpowerDashboardClient(mock_mode=True, username="mcp_user@example.com")
        create_mcp_server(client=client)
        self.assertIsNotNone(client.password_provider)

        with patch.dict(os.environ, {"EMPOWER_KEYRING": "0"}, clear=True):
            client.password_provider()
            mock_resolve.assert_called_with(
                username="mcp_user@example.com",
                credential_helper=None,
            )

    @requires_fastmcp
    def test_tool_get_net_worth_summary(self) -> None:
        async def run_check() -> None:
            res = await self.server.call_tool("get_net_worth_summary", {})
            self.assertFalse(res.is_error)
            payload = json.loads(res.content[0].text)
            self.assertEqual(payload["status"], "success")
            self.assertGreater(payload["net_worth"], 0)
            self.assertGreater(payload["total_cash"], 0)
            self.assertGreater(payload["total_investment"], 0)
            self.assertEqual(payload["accounts_count"], 5)

            # Markdown format
            res_md = await self.server.call_tool("get_net_worth_summary", {"format": "markdown"})
            payload_md = json.loads(res_md.content[0].text)
            self.assertIn("formatted_output", payload_md)
            self.assertIn("### Empower Net Worth Summary", payload_md["formatted_output"])

            # Table format
            res_tbl = await self.server.call_tool("get_net_worth_summary", {"format": "table"})
            payload_tbl = json.loads(res_tbl.content[0].text)
            self.assertIn("formatted_output", payload_tbl)
            self.assertNotEqual(payload_tbl["formatted_output"], payload_md["formatted_output"])
            self.assertIn("| Category | Amount |", payload_tbl["formatted_output"])

        asyncio.run(run_check())

    @staticmethod
    def _hostile_balances():
        """Synthetic balances whose text fields carry terminal escapes and formula prefixes."""
        from empower_personal_dashboard.models import DashboardBalances

        return DashboardBalances.from_dict({
            "as_of_date": "2026-01-31\x1b[2J",
            "net_worth": 100.0,
            "mode": "offline",
            "accounts": [{
                "firm_name": "=Synthetic Bank\x1b]52;c;ZXZpbA==\x07",
                "account_name": "Checking\x1b[31m",
                "account_type": "CASH",
                "balance": -12.5,
            }],
        })

    @requires_fastmcp
    def test_formatted_output_strips_terminal_control_sequences(self) -> None:
        def has_controls(text: str) -> bool:
            return any((ord(c) < 0x20 and c != "\n") or 0x7F <= ord(c) <= 0x9F for c in text)

        async def run_check() -> None:
            with patch.object(self.client, "fetch_balances", return_value=self._hostile_balances()):
                for tool in ("get_net_worth_summary", "get_balances"):
                    for fmt in ("markdown", "table"):
                        with self.subTest(tool=tool, fmt=fmt):
                            res = await self.server.call_tool(tool, {"format": fmt})
                            payload = json.loads(res.content[0].text)
                            self.assertEqual(payload["status"], "success")
                            out = payload["formatted_output"]
                            self.assertIn("(2026-01-31)", out)
                            self.assertFalse(has_controls(out), repr(out))

        asyncio.run(run_check())

    @requires_fastmcp
    def test_export_data_csv_neutralises_formula_cells(self) -> None:
        import csv

        async def run_check() -> None:
            with tempfile.TemporaryDirectory() as tmpdir, \
                    patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}), \
                    patch.object(self.client, "fetch_balances", return_value=self._hostile_balances()):
                res = await self.server.call_tool(
                    "export_data",
                    {"destination_dir": tmpdir, "scope": "balances", "export_csv": True},
                )
                payload = json.loads(res.content[0].text)
                self.assertEqual(payload["status"], "success")
                with open(Path(tmpdir) / "empower_balances.csv", newline="", encoding="utf-8") as f:
                    row = next(csv.DictReader(f))
                self.assertTrue(row["institution"].startswith("'=Synthetic Bank"))
                self.assertEqual(row["balance"], "-12.5")
                # The JSON snapshot keeps the original value.
                saved = json.loads((Path(tmpdir) / "empower_balances.json").read_text(encoding="utf-8"))
                self.assertTrue(saved["accounts"][0]["firm_name"].startswith("=Synthetic Bank"))

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_get_balances_with_filtering(self) -> None:
        async def run_check() -> None:
            # All accounts
            res_all = await self.server.call_tool("get_balances", {})
            payload_all = json.loads(res_all.content[0].text)
            self.assertEqual(payload_all["status"], "success")
            self.assertEqual(payload_all["accounts_count"], 5)

            # Cash filter
            res_cash = await self.server.call_tool("get_balances", {"account_types": ["CASH"], "format": "markdown"})
            payload_cash = json.loads(res_cash.content[0].text)
            self.assertEqual(payload_cash["status"], "success")
            self.assertEqual(payload_cash["accounts_count"], 2)
            self.assertGreater(payload_cash["totals_by_type"]["cash"], 0)
            self.assertEqual(payload_cash["totals_by_type"]["investment"], 0.0)
            for a in payload_cash["accounts"]:
                self.assertEqual(a["account_type"], "BANK")
            self.assertNotIn("Horizon 401(k)", payload_cash["formatted_output"])

            # Investment filter
            res_inv = await self.server.call_tool("get_balances", {"account_types": ["INVESTMENT"]})
            payload_inv = json.loads(res_inv.content[0].text)
            self.assertEqual(payload_inv["status"], "success")
            self.assertEqual(payload_inv["accounts_count"], 2)
            self.assertGreater(payload_inv["totals_by_type"]["investment"], 0)
            self.assertEqual(payload_inv["totals_by_type"]["cash"], 0.0)

            # Markdown and table formats
            res_md = await self.server.call_tool("get_balances", {"format": "markdown"})
            payload_md = json.loads(res_md.content[0].text)
            self.assertIn("formatted_output", payload_md)
            self.assertIn("|", payload_md["formatted_output"])

            res_tbl = await self.server.call_tool("get_balances", {"format": "table"})
            payload_tbl = json.loads(res_tbl.content[0].text)
            self.assertIn("formatted_output", payload_tbl)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_get_holdings_with_filter_and_limit(self) -> None:
        async def run_check() -> None:
            # Filter by ticker
            res_vti = await self.server.call_tool("get_holdings", {"ticker": "VTI"})
            payload_vti = json.loads(res_vti.content[0].text)
            self.assertEqual(payload_vti["status"], "success")
            self.assertEqual(payload_vti["matching_count"], 1)
            self.assertEqual(payload_vti["holdings"][0]["ticker"], "VTI")

            # Clamped limit
            res_limit = await self.server.call_tool("get_holdings", {"limit": 1})
            payload_limit = json.loads(res_limit.content[0].text)
            self.assertEqual(payload_limit["returned_count"], 1)

            # Aggregation by ticker
            res_agg = await self.server.call_tool("get_holdings", {"aggregate_by_ticker": True})
            payload_agg = json.loads(res_agg.content[0].text)
            self.assertEqual(payload_agg["status"], "success")
            for h in payload_agg["holdings"]:
                self.assertIn("holding_percentage", h)
                self.assertIn("accounts_count", h)
                for acct in h.get("accounts", []):
                    self.assertIn("user_account_id", acct)
                    self.assertIn("account_id", acct)
                    self.assertIsNotNone(acct["user_account_id"])

            # Filter by account_id
            res_acct = await self.server.call_tool("get_holdings", {"account_id": 1001})
            payload_acct = json.loads(res_acct.content[0].text)
            self.assertEqual(payload_acct["status"], "success")
            self.assertGreaterEqual(payload_acct["matching_count"], 1)

            # Sort by ticker
            res_sort_ticker = await self.server.call_tool("get_holdings", {"sort_by": "ticker", "format": "markdown"})
            payload_sort_ticker = json.loads(res_sort_ticker.content[0].text)
            tickers = [h["ticker"] for h in payload_sort_ticker["holdings"]]
            self.assertEqual(tickers, sorted(tickers))
            self.assertIn("#### Top Positions", payload_sort_ticker["formatted_output"])

            # Min value filter
            res_min = await self.server.call_tool("get_holdings", {"min_value": 50000.0})
            payload_min = json.loads(res_min.content[0].text)
            for h in payload_min["holdings"]:
                self.assertGreaterEqual(h["value"], 50000.0)

            # Formats
            res_md = await self.server.call_tool("get_holdings", {"format": "markdown"})
            payload_md = json.loads(res_md.content[0].text)
            self.assertIn("formatted_output", payload_md)

            res_tbl = await self.server.call_tool("get_holdings", {"format": "table"})
            payload_tbl = json.loads(res_tbl.content[0].text)
            self.assertIn("formatted_output", payload_tbl)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_get_transactions_with_filter(self) -> None:
        async def run_check() -> None:
            res = await self.server.call_tool(
                "get_transactions",
                {"start_date": "2026-09-01", "end_date": "2026-09-30", "limit": 10},
            )
            payload = json.loads(res.content[0].text)
            self.assertEqual(payload["status"], "success")
            self.assertGreaterEqual(payload["total_transactions"], 1)
            self.assertGreaterEqual(payload["returned_count"], 1)

            # Category filter
            res_cat = await self.server.call_tool("get_transactions", {"category": "payroll"})
            payload_cat = json.loads(res_cat.content[0].text)
            self.assertEqual(payload_cat["status"], "success")

            # Relative days filter
            res_days = await self.server.call_tool("get_transactions", {"days": 30})
            payload_days = json.loads(res_days.content[0].text)
            self.assertEqual(payload_days["status"], "success")
            self.assertGreater(payload_days["returned_count"], 0)
            now_utc = datetime.now(timezone.utc)
            min_date = (now_utc - timedelta(days=30)).strftime("%Y-%m-%d")
            for tx in payload_days["transactions"]:
                self.assertGreaterEqual(tx["transaction_date"], min_date)

            # Negative days error check
            res_neg = await self.server.call_tool("get_transactions", {"days": -5})
            payload_neg = json.loads(res_neg.content[0].text)
            self.assertEqual(payload_neg["status"], "error")
            self.assertEqual(payload_neg["error_code"], "INVALID_ARGUMENT")

            # Spending only filter with cashflow recalculation
            res_spending = await self.server.call_tool("get_transactions", {"spending_only": True})
            payload_spending = json.loads(res_spending.content[0].text)
            self.assertEqual(payload_spending["status"], "success")
            self.assertIn("period_net_cashflow", payload_spending)
            for tx in payload_spending["transactions"]:
                self.assertTrue(tx["is_spending"])
            self.assertLessEqual(payload_spending["net_cashflow"], 0)

            # Income only filter
            res_income = await self.server.call_tool("get_transactions", {"income_only": True})
            payload_income = json.loads(res_income.content[0].text)
            self.assertEqual(payload_income["status"], "success")
            for tx in payload_income["transactions"]:
                self.assertTrue(tx["is_income"])

            # Transaction type filter
            res_type = await self.server.call_tool("get_transactions", {"transaction_type": "Purchase"})
            payload_type = json.loads(res_type.content[0].text)
            self.assertEqual(payload_type["status"], "success")
            for tx in payload_type["transactions"]:
                self.assertEqual(tx["transaction_type"], "Purchase")

            # Min amount filter
            res_amount = await self.server.call_tool("get_transactions", {"min_amount": 1000.0})
            payload_amount = json.loads(res_amount.content[0].text)
            for tx in payload_amount["transactions"]:
                self.assertGreaterEqual(abs(tx["amount"]), 1000.0)

            # Formatted output
            res_md = await self.server.call_tool("get_transactions", {"format": "markdown"})
            payload_md = json.loads(res_md.content[0].text)
            self.assertIn("formatted_output", payload_md)

            res_tbl = await self.server.call_tool("get_transactions", {"format": "table"})
            payload_tbl = json.loads(res_tbl.content[0].text)
            self.assertIn("formatted_output", payload_tbl)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_check_auth_status(self) -> None:
        async def run_check() -> None:
            res = await self.server.call_tool("check_auth_status", {})
            payload = json.loads(res.content[0].text)
            self.assertTrue(payload["authenticated"])
            self.assertEqual(payload["status"], "authenticated")

        asyncio.run(run_check())

    @requires_fastmcp
    def test_auth_required_error_handling(self) -> None:
        async def run_check() -> None:
            mock_client = MagicMock()
            mock_client.fetch_balances.side_effect = SessionExpiredError("Session token expired")
            failing_server = create_mcp_server(client=mock_client)

            res = await failing_server.call_tool("get_net_worth_summary", {})
            payload = json.loads(res.content[0].text)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error_code"], "AUTH_REQUIRED")
            self.assertIn("empower --login", payload["message"])

        asyncio.run(run_check())

    @requires_fastmcp
    def test_auto_reload_session_on_mtime_change(self) -> None:
        async def run_check() -> None:
            mock_client = MagicMock()
            mock_client.mock_mode = False
            mock_session_file = MagicMock()
            mock_session_file.exists.return_value = True
            mock_session_file.stat.return_value.st_mtime = 100.0
            mock_client.session_file = mock_session_file
            mock_client.fetch_balances.return_value = self.client.fetch_balances()

            server = create_mcp_server(client=mock_client)
            await server.call_tool("get_net_worth_summary", {})
            self.assertEqual(mock_client.load_session.call_count, 0)

            # Simulate out-of-band login updating file mtime on disk
            mock_session_file.stat.return_value.st_mtime = 200.0
            await server.call_tool("check_auth_status", {})
            self.assertEqual(mock_client.load_session.call_count, 1)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_api_error_handling(self) -> None:
        async def run_check() -> None:
            mock_client = MagicMock()
            mock_client.fetch_balances.side_effect = EmpowerError("Upstream timeout")
            failing_server = create_mcp_server(client=mock_client)

            res = await failing_server.call_tool("get_net_worth_summary", {})
            payload = json.loads(res.content[0].text)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["error_code"], "API_ERROR")
            self.assertIn("Upstream timeout", payload["message"])

        asyncio.run(run_check())

    @requires_fastmcp
    def test_in_memory_ttl_caching(self) -> None:
        async def run_check() -> None:
            mock_client = MagicMock()
            mock_client.fetch_balances.return_value = self.client.fetch_balances()
            cached_server = create_mcp_server(client=mock_client, cache_ttl_seconds=60)

            # First call triggers fetch_balances
            await cached_server.call_tool("get_net_worth_summary", {})
            self.assertEqual(mock_client.fetch_balances.call_count, 1)

            # Second call within TTL hits cache
            await cached_server.call_tool("get_net_worth_summary", {})
            self.assertEqual(mock_client.fetch_balances.call_count, 1)

            # Different tool sharing balance cache hits cache
            await cached_server.call_tool("get_balances", {})
            self.assertEqual(mock_client.fetch_balances.call_count, 1)

        asyncio.run(run_check())

    def test_transaction_cache_evicts_least_recently_used_beyond_capacity(self) -> None:
        """The transaction cache holds at most max_transaction_entries windows (LRU eviction)."""
        cache = _DataCache(ttl_seconds=60, max_transaction_entries=2)
        snapshots = [MagicMock(name=f"tx{i}") for i in range(3)]
        cache.set_transactions(("2025-01-01", "2025-01-31", None), snapshots[0])
        cache.set_transactions(("2025-02-01", "2025-02-28", None), snapshots[1])
        # Touch the oldest entry so the February window becomes least recently used.
        self.assertIs(cache.get_transactions(("2025-01-01", "2025-01-31", None)), snapshots[0])
        cache.set_transactions(("2025-03-01", "2025-03-31", None), snapshots[2])
        self.assertEqual(len(cache.transactions), 2)
        self.assertIsNone(cache.get_transactions(("2025-02-01", "2025-02-28", None)))
        self.assertIs(cache.get_transactions(("2025-01-01", "2025-01-31", None)), snapshots[0])
        self.assertIs(cache.get_transactions(("2025-03-01", "2025-03-31", None)), snapshots[2])

    def test_transaction_cache_drops_expired_entries(self) -> None:
        """Expired transaction windows are removed, not retained until process exit."""
        cache = _DataCache(ttl_seconds=60)
        with patch("empower_personal_dashboard.mcp_server.time.time", return_value=1000.0):
            cache.set_transactions(("2025-01-01", "2025-01-31", None), MagicMock())
            cache.set_transactions(("2025-02-01", "2025-02-28", None), MagicMock())
        with patch("empower_personal_dashboard.mcp_server.time.time", return_value=1100.0):
            self.assertIsNone(cache.get_transactions(("2025-01-01", "2025-01-31", None)))
            self.assertNotIn(("2025-01-01", "2025-01-31", None), cache.transactions)
            cache.set_transactions(("2025-03-01", "2025-03-31", None), MagicMock())
        self.assertEqual(list(cache.transactions), [("2025-03-01", "2025-03-31", None)])

    def test_transaction_cache_operations_hold_the_lock(self) -> None:
        """get/set/clear on the transaction cache are serialized by one lock."""
        cache = _DataCache(ttl_seconds=60)
        key = ("2025-01-01", "2025-01-31", None)
        held = []

        class _SpyLock:
            def __enter__(self_inner):
                held.append(True)

            def __exit__(self_inner, *exc):
                return False

        cache._transactions_lock = _SpyLock()
        cache.set_transactions(key, MagicMock())
        cache.get_transactions(key)
        cache.clear_transactions()
        self.assertEqual(len(held), 3)
        self.assertEqual(len(cache.transactions), 0)

    def test_transaction_cache_key_canonicalises_unlimited_limits(self) -> None:
        """None, zero, and negative limits all mean an untruncated fetch and share one key."""
        unlimited = {_DataCache.transactions_key("2025-01-01", "2025-01-31", lim) for lim in (None, 0, -1, -999)}
        self.assertEqual(unlimited, {("2025-01-01", "2025-01-31", None)})
        self.assertNotEqual(
            _DataCache.transactions_key("2025-01-01", "2025-01-31", 50),
            _DataCache.transactions_key("2025-01-01", "2025-01-31", None),
        )

    @requires_fastmcp
    def test_export_unlimited_limits_reuse_one_cached_snapshot(self) -> None:
        """export_data limits that all request an untruncated fetch hit the upstream once."""
        async def run_check() -> None:
            mock_client = MagicMock()
            mock_client.mock_mode = True
            mock_client.fetch_transactions.return_value = self.client.fetch_transactions(
                start_date="2025-01-01", end_date="2025-01-31",
            )
            cached_server = create_mcp_server(client=mock_client, cache_ttl_seconds=60)
            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}):
                    for lim in (None, 0, -1, -2, -999):
                        args = {
                            "destination_dir": tmpdir,
                            "scope": "transactions",
                            "export_csv": False,
                            "start_date": "2025-01-01",
                            "end_date": "2025-01-31",
                        }
                        if lim is not None:
                            args["limit"] = lim
                        res = await cached_server.call_tool("export_data", args)
                        self.assertEqual(json.loads(res.content[0].text)["status"], "success")
            self.assertEqual(mock_client.fetch_transactions.call_count, 1)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_get_export_options(self) -> None:
        async def run_check() -> None:
            res = await self.server.call_tool("get_export_options", {})
            self.assertFalse(res.is_error)
            payload = json.loads(res.content[0].text)
            self.assertEqual(payload["status"], "success")
            self.assertIn("json", payload["supported_formats"])
            self.assertIn("csv", payload["supported_formats"])
            self.assertIn("all", payload["data_scopes"])
            self.assertIn("bulk_export_csv", payload["cli_examples"])
            self.assertIn("export_data", payload["mcp_export_tool"])

        asyncio.run(run_check())

    @requires_fastmcp
    def test_tool_export_data(self) -> None:
        async def run_check() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}):
                    res = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": "all", "export_csv": True},
                    )
                    self.assertFalse(res.is_error)
                    payload = json.loads(res.content[0].text)
                    self.assertEqual(payload["status"], "success")
                    self.assertEqual(payload["files_count"], 6)

                    dest = Path(tmpdir)
                    self.assertTrue((dest / "empower_balances.json").exists())
                    self.assertTrue((dest / "empower_balances.csv").exists())
                    self.assertTrue((dest / "empower_holdings.json").exists())
                    self.assertTrue((dest / "empower_holdings.csv").exists())
                    self.assertTrue((dest / "empower_transactions.jsonl").exists())
                    self.assertTrue((dest / "empower_transactions.csv").exists())

                    # Invalid scope validation
                    res_inv_scope = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": "invalid_scope"},
                    )
                    payload_inv_scope = json.loads(res_inv_scope.content[0].text)
                    self.assertEqual(payload_inv_scope["status"], "error")
                    self.assertEqual(payload_inv_scope["error_code"], "INVALID_ARGUMENT")

                    # Path traversal outside EMPOWER_EXPORT_ROOT
                    outside_dir = str(Path(tmpdir).parent / "unauthorized_export_dir")
                    res_outside = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": outside_dir, "scope": "all"},
                    )
                    payload_outside = json.loads(res_outside.content[0].text)
                    self.assertEqual(payload_outside["status"], "error")
                    self.assertEqual(payload_outside["error_code"], "ACCESS_DENIED")

                    # Symlinked destination directory rejection
                    sym_dir = dest / "symlink_dir"
                    try:
                        sym_dir.symlink_to(dest)
                        res_sym = await self.server.call_tool(
                            "export_data",
                            {"destination_dir": str(sym_dir), "scope": "balances"},
                        )
                        payload_sym = json.loads(res_sym.content[0].text)
                        self.assertEqual(payload_sym["status"], "error")
                        self.assertEqual(payload_sym["error_code"], "ACCESS_DENIED")
                    finally:
                        if sym_dir.is_symlink():
                            sym_dir.unlink()

                    # Symlinked target file rejection
                    sym_target = dest / "sub_export"
                    sym_target.mkdir()
                    dummy_target = dest / "dummy.json"
                    dummy_target.write_text("{}")
                    target_link = sym_target / "empower_balances.json"
                    try:
                        target_link.symlink_to(dummy_target)
                        res_file_sym = await self.server.call_tool(
                            "export_data",
                            {"destination_dir": str(sym_target), "scope": "balances"},
                        )
                        payload_file_sym = json.loads(res_file_sym.content[0].text)
                        self.assertEqual(payload_file_sym["status"], "error")
                        self.assertEqual(payload_file_sym["error_code"], "ACCESS_DENIED")
                    finally:
                        if target_link.is_symlink():
                            target_link.unlink()

            # Specific scope without CSV
            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}):
                    res_bal = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": "balances", "export_csv": False},
                    )
                    payload_bal = json.loads(res_bal.content[0].text)
                    self.assertEqual(payload_bal["status"], "success")
                    self.assertEqual(payload_bal["files_count"], 1)
                    dest = Path(tmpdir)
                    self.assertTrue((dest / "empower_balances.json").exists())
                    self.assertFalse((dest / "empower_balances.csv").exists())

            # Export with Beancount enabled
            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}):
                    res_bean = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": "all", "export_csv": False, "export_beancount": True},
                    )
                    payload_bean = json.loads(res_bean.content[0].text)
                    self.assertEqual(payload_bean["status"], "success")
                    dest = Path(tmpdir)
                    main_bean = dest / "ledger" / "main.bean"
                    accounts_bean = dest / "ledger" / "accounts.bean"
                    balances_bean = dest / "ledger" / "balances.bean"
                    holdings_bean = dest / "ledger" / "holdings.bean"
                    prices_bean = dest / "ledger" / "prices.bean"
                    transactions_bean = dest / "ledger" / "transactions.bean"

                    self.assertTrue(main_bean.exists())
                    self.assertIn('option "operating_currency" "USD"', main_bean.read_text(encoding="utf-8"))
                    self.assertIn('include "holdings.bean"', main_bean.read_text(encoding="utf-8"))

                    self.assertTrue(accounts_bean.exists())
                    self.assertIn("open Equity:Opening-Balances", accounts_bean.read_text(encoding="utf-8"))

                    self.assertTrue(balances_bean.exists())
                    self.assertIn("balance Assets:", balances_bean.read_text(encoding="utf-8"))

                    self.assertTrue(holdings_bean.exists())
                    self.assertIn("Portfolio Snapshot", holdings_bean.read_text(encoding="utf-8"))

                    self.assertTrue(prices_bean.exists())
                    self.assertIn("price", prices_bean.read_text(encoding="utf-8"))

                    self.assertTrue(transactions_bean.exists())
                    self.assertIn("empower_id:", transactions_bean.read_text(encoding="utf-8"))

            # Verify get_export_options tool contains beancount
            res_options = await self.server.call_tool("get_export_options", {})
            payload_options = json.loads(res_options.content[0].text)
            self.assertIn("beancount", payload_options["supported_formats"])

        asyncio.run(run_check())

    @requires_fastmcp
    def test_resources_and_prompts(self) -> None:
        async def run_check() -> None:
            # Read resource
            res_content = await self.server.read_resource("empower://balances/summary")
            self.assertGreater(len(res_content), 0)

            res_export = await self.server.read_resource("empower://export/options")
            self.assertIn("Export Options", str(res_export))
            self.assertIn("Beancount", str(res_export))

            # Read Beancount resources
            res_prices = await self.server.read_resource("empower://beancount/prices")
            self.assertIn("price", str(res_prices))

            res_bean_bal = await self.server.read_resource("empower://beancount/balances")
            self.assertIn("balance", str(res_bean_bal))

            # Get prompts
            prompt_res = await self.server.get_prompt("portfolio_review", {"risk_profile": "aggressive"})
            self.assertIn("portfolio review", prompt_res.messages[0].content.text)
            self.assertIn("aggressive", prompt_res.messages[0].content.text)

            prompt_purchases = await self.server.get_prompt("recent_purchases_audit", {"days": 14})
            self.assertIn("14 days", prompt_purchases.messages[0].content.text)

            prompt_top_holdings = await self.server.get_prompt("top_holdings_review", {"limit": 5})
            self.assertIn("top 5 investment holdings", prompt_top_holdings.messages[0].content.text)

        asyncio.run(run_check())

    @requires_fastmcp
    def test_beancount_resources_handle_auth_error_gracefully(self) -> None:
        async def run_check() -> None:
            from empower_personal_dashboard.exceptions import SessionExpiredError

            error_client = EmpowerDashboardClient(mock_mode=True)
            error_client.fetch_holdings = MagicMock(side_effect=SessionExpiredError("Expired session"))
            error_client.fetch_balances = MagicMock(side_effect=SessionExpiredError("Expired session"))
            error_client.fetch_transactions = MagicMock(side_effect=SessionExpiredError("Expired session"))
            err_server = create_mcp_server(client=error_client)

            res_prices = await err_server.read_resource("empower://beancount/prices")
            self.assertIn(";; ERROR [AUTH_REQUIRED]", str(res_prices))
            self.assertIn("empower --login", str(res_prices))

            res_balances = await err_server.read_resource("empower://beancount/balances")
            self.assertIn(";; ERROR [AUTH_REQUIRED]", str(res_balances))
            self.assertIn("empower --login", str(res_balances))

            res_tx = await err_server.read_resource("empower://beancount/transactions")
            self.assertIn(";; ERROR [AUTH_REQUIRED]", str(res_tx))
            self.assertIn("empower --login", str(res_tx))

        asyncio.run(run_check())

    @requires_fastmcp
    def test_export_data_beancount_captures_balance_warnings(self) -> None:
        async def run_check() -> None:
            from empower_personal_dashboard.exceptions import EmpowerError

            warn_client = EmpowerDashboardClient(mock_mode=True)
            warn_client.fetch_balances = MagicMock(side_effect=EmpowerError("Failed to fetch balances"))
            warn_server = create_mcp_server(client=warn_client)

            with tempfile.TemporaryDirectory() as tmpdir:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}):
                    res = await warn_server.call_tool(
                        "export_data",
                        {
                            "destination_dir": tmpdir,
                            "scope": "transactions",
                            "export_beancount": True,
                        },
                    )
                    payload = json.loads(res.content[0].text)
                    self.assertEqual(payload["status"], "success")
                    self.assertIn("warnings", payload)
                    self.assertTrue(any("Balances unavailable" in w for w in payload["warnings"]))

        asyncio.run(run_check())

    @requires_fastmcp
    def test_export_data_local_file_not_found_returns_export_error_not_auth_required(self) -> None:
        """Local FileNotFoundError in export_data returns EXPORT_ERROR while missing session maps to AUTH_REQUIRED."""
        async def run_check() -> None:
            """Verify local write errors return EXPORT_ERROR and session fetch errors return AUTH_REQUIRED."""
            with (
                tempfile.TemporaryDirectory() as tmpdir,
                patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}),
            ):
                # Local file write FileNotFoundError should report EXPORT_ERROR, not AUTH_REQUIRED
                with patch(
                    "empower_personal_dashboard.mcp_server.write_balances_csv",
                    side_effect=FileNotFoundError("No such file or directory: empower_balances.csv"),
                ):
                    res = await self.server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": "balances", "export_csv": True},
                    )
                    payload = json.loads(res.content[0].text)
                    self.assertEqual(payload["status"], "error")
                    self.assertEqual(payload["error_code"], "EXPORT_ERROR")

                # Missing session FileNotFoundError during API fetch still maps to AUTH_REQUIRED
                missing_sess_client = EmpowerDashboardClient(mock_mode=True)
                sess_path_str = str(missing_sess_client.session_file)
                missing_sess_client.fetch_balances = MagicMock(
                    side_effect=FileNotFoundError(errno.ENOENT, "Session file missing", sess_path_str)
                )
                missing_sess_client.fetch_holdings = MagicMock(
                    side_effect=FileNotFoundError(f"Missing session at {sess_path_str}")
                )
                missing_sess_client.fetch_transactions = MagicMock(
                    side_effect=FileNotFoundError(errno.ENOENT, "Session file missing", sess_path_str)
                )
                missing_sess_server = create_mcp_server(client=missing_sess_client)
                for scope in ("balances", "holdings", "transactions"):
                    res_auth = await missing_sess_server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": scope, "export_csv": False},
                    )
                    payload_auth = json.loads(res_auth.content[0].text)
                    self.assertEqual(payload_auth["status"], "error")
                    self.assertEqual(payload_auth["error_code"], "AUTH_REQUIRED")

        asyncio.run(run_check())

    @requires_fastmcp
    def test_non_session_file_not_found_is_not_auth_required(self) -> None:
        """Non-session FileNotFoundError inside a fetch propagates to EXPORT_ERROR / INTERNAL_ERROR."""
        async def run_check() -> None:
            """Verify non-session FileNotFoundError is not masked as AUTH_REQUIRED."""
            with (
                tempfile.TemporaryDirectory() as tmpdir,
                patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": tmpdir}),
            ):
                helper_err_client = EmpowerDashboardClient(mock_mode=True)
                helper_err_client.fetch_balances = MagicMock(
                    side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory: 'lpass'", "lpass")
                )
                helper_err_client.fetch_holdings = MagicMock(
                    side_effect=FileNotFoundError(errno.ENOENT, "No such file or directory: 'lpass'", "lpass")
                )
                helper_err_client.fetch_transactions = MagicMock(
                    side_effect=FileNotFoundError("No such file or directory: 'lpass'")
                )
                helper_err_server = create_mcp_server(client=helper_err_client)
                for scope in ("balances", "holdings", "transactions"):
                    res_helper_export = await helper_err_server.call_tool(
                        "export_data",
                        {"destination_dir": tmpdir, "scope": scope, "export_csv": False},
                    )
                    payload_helper_export = json.loads(res_helper_export.content[0].text)
                    self.assertEqual(payload_helper_export["status"], "error")
                    self.assertEqual(payload_helper_export["error_code"], "EXPORT_ERROR")
                    self.assertIn("lpass", payload_helper_export["message"])

                res_helper_bal = await helper_err_server.call_tool("get_balances", {})
                payload_helper_bal = json.loads(res_helper_bal.content[0].text)
                self.assertEqual(payload_helper_bal["status"], "error")
                self.assertEqual(payload_helper_bal["error_code"], "INTERNAL_ERROR")
                self.assertIn("lpass", payload_helper_bal["message"])

        asyncio.run(run_check())

    @requires_fastmcp
    def test_transaction_session_expiry_clears_cached_transactions(self) -> None:
        """Session failure on a transaction fetch clears previously cached transaction windows."""
        async def run_check() -> None:
            """Verify cache.transactions is cleared when fetch_transactions raises SessionExpiredError."""
            expiring_tx_client = EmpowerDashboardClient(mock_mode=True)
            expiring_tx_server = create_mcp_server(client=expiring_tx_client)
            res_ok = await expiring_tx_server.call_tool(
                "get_transactions",
                {"start_date": "2025-01-01", "end_date": "2025-01-31"},
            )
            self.assertEqual(json.loads(res_ok.content[0].text)["status"], "success")
            expiring_tx_client.fetch_transactions = MagicMock(
                side_effect=SessionExpiredError("Session expired")
            )
            res_exp = await expiring_tx_server.call_tool(
                "get_transactions",
                {"start_date": "2025-02-01", "end_date": "2025-02-28"},
            )
            self.assertEqual(json.loads(res_exp.content[0].text)["error_code"], "AUTH_REQUIRED")
            res_retry = await expiring_tx_server.call_tool(
                "get_transactions",
                {"start_date": "2025-01-01", "end_date": "2025-01-31"},
            )
            self.assertEqual(json.loads(res_retry.content[0].text)["error_code"], "AUTH_REQUIRED")

        asyncio.run(run_check())

    def test_fake_fastmcp_rejects_unknown_names_and_arguments(self) -> None:
        """Verify _FakeFastMCP rejects unknown tools/resources/prompts and unexpected keyword arguments."""
        async def run_check() -> None:
            """Check _FakeFastMCP signature and registry validation."""
            fake_mcp = _FakeFastMCP("test")
            with self.assertRaises(ValueError):
                await fake_mcp.call_tool("nonexistent", {})
            with self.assertRaises(ValueError):
                await fake_mcp.read_resource("empower://nonexistent")
            with self.assertRaises(ValueError):
                await fake_mcp.get_prompt("nonexistent", {})
            with patch("empower_personal_dashboard.mcp_server.FastMCP", _FakeFastMCP):
                fake_server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                with self.assertRaises(TypeError):
                    await fake_server.call_tool("get_balances", {"invalid_arg": True})

        asyncio.run(run_check())

    def test_import_error_when_mcp_missing(self) -> None:
        """Verify create_mcp_server raises ImportError when FastMCP is unavailable."""
        with patch("empower_personal_dashboard.mcp_server.FastMCP", None):
            with self.assertRaises(ImportError) as ctx:
                create_mcp_server()
            self.assertIn("pip install 'empower-personal-dashboard[mcp]'", str(ctx.exception))


# Synthetic, obviously fake bearer tokens (Zero-PII): never real secrets.
_TEST_TOKEN = "synthetic-test-token-" + "a" * 32
_WRONG_TOKEN = "synthetic-test-token-" + "b" * 32


async def _drive_asgi(
    app,
    *,
    scope_type="http",
    method="GET",
    path="/sse",
    headers=None,
    host_header=b"127.0.0.1:8000",
    extra_raw_headers=None,
):
    """Drive an ASGI app in-process (no sockets) and return the messages it sent."""
    raw_headers = [(b"host", host_header)]
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    raw_headers.extend(extra_raw_headers or [])
    scope = {
        "type": scope_type,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http" if scope_type == "http" else "ws",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "root_path": "",
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
    }
    if scope_type == "lifespan":
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    incoming = [{"type": "http.request", "body": b"", "more_body": False}]
    sent = []

    async def receive():
        if incoming:
            return incoming.pop(0)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


def _response_status(messages):
    """Return the HTTP status from a list of sent ASGI messages (or None)."""
    for message in messages:
        if message["type"] == "http.response.start":
            return message["status"]
    return None


class _RecordingApp:
    """Inner ASGI app that records calls and answers 200 OK."""

    def __init__(self) -> None:
        self.calls = []

    async def __call__(self, scope, receive, send):
        """Record the scope type and send 200 OK for HTTP requests."""
        self.calls.append(scope["type"])
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})


class TestMCPHttpTransportAuth(unittest.TestCase):
    """Issue #136: HTTP (SSE) transport must not expose the owner's session unauthenticated."""

    def test_is_loopback_host(self) -> None:
        from empower_personal_dashboard.mcp_server import _is_loopback_host

        for host in ("127.0.0.1", "::1", "[::1]", "localhost", "LOCALHOST"):
            self.assertTrue(_is_loopback_host(host), host)
        for host in (
            "127.0.0.5",
            "127.1.2.3",
            "0.0.0.0",
            "::",
            "",
            "192.168.0.10",
            "10.0.0.1",
            "example.test",
            "localhost.example.test",
        ):
            self.assertFalse(_is_loopback_host(host), host)

    def test_resolve_token_refuses_non_loopback_without_token(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            _resolve_http_auth_token,
        )

        for host in ("0.0.0.0", "::", "192.168.0.10", "127.0.0.5"):
            with self.assertRaises(MCPTransportSecurityError) as ctx:
                _resolve_http_auth_token(host, require_auth=False, environ={})
            self.assertIn("EMPOWER_MCP_AUTH_TOKEN", str(ctx.exception))
            self.assertIn(host, str(ctx.exception))

    def test_resolve_token_allows_loopback_without_token(self) -> None:
        from empower_personal_dashboard.mcp_server import _resolve_http_auth_token

        self.assertIsNone(_resolve_http_auth_token("127.0.0.1", require_auth=False, environ={}))
        self.assertIsNone(_resolve_http_auth_token("localhost", require_auth=False, environ={"EMPOWER_MCP_AUTH_TOKEN": ""}))

    def test_resolve_token_require_auth_on_loopback(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            _resolve_http_auth_token,
        )

        with self.assertRaises(MCPTransportSecurityError) as ctx:
            _resolve_http_auth_token("127.0.0.1", require_auth=True, environ={})
        self.assertIn("--require-auth", str(ctx.exception))
        token = _resolve_http_auth_token(
            "127.0.0.1", require_auth=True, environ={"EMPOWER_MCP_AUTH_TOKEN": _TEST_TOKEN}
        )
        self.assertEqual(token, _TEST_TOKEN)

    def test_resolve_token_rejects_weak_or_malformed_token_without_echoing_it(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            _resolve_http_auth_token,
        )

        for bad in ("short-synthetic", "synthetic token with spaces " + "c" * 32, "synthetic-é-" + "d" * 32):
            with self.assertRaises(MCPTransportSecurityError) as ctx:
                _resolve_http_auth_token("0.0.0.0", require_auth=False, environ={"EMPOWER_MCP_AUTH_TOKEN": bad})
            self.assertNotIn(bad, str(ctx.exception))

    def test_middleware_rejects_missing_wrong_and_non_bearer_credentials(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        inner = _RecordingApp()
        app = BearerTokenAuthMiddleware(inner, _TEST_TOKEN)
        cases = [
            {},
            {"Authorization": f"Bearer {_WRONG_TOKEN}"},
            {"Authorization": f"Basic {_TEST_TOKEN}"},
            {"Authorization": "Bearer"},
            {"Authorization": f"Bearer {_TEST_TOKEN}x"},
        ]
        for headers in cases:
            messages = asyncio.run(_drive_asgi(app, headers=headers))
            self.assertEqual(_response_status(messages), 401, headers)
            start = messages[0]
            header_map = {k.lower(): v for k, v in start["headers"]}
            self.assertTrue(header_map[b"www-authenticate"].startswith(b"Bearer"))
            body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
            self.assertNotIn(_TEST_TOKEN.encode(), body)
        self.assertEqual(inner.calls, [])

    def test_middleware_passes_through_with_correct_token(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        inner = _RecordingApp()
        app = BearerTokenAuthMiddleware(inner, _TEST_TOKEN)
        for scheme in ("Bearer", "bearer"):
            messages = asyncio.run(_drive_asgi(app, headers={"Authorization": f"{scheme} {_TEST_TOKEN}"}))
            self.assertEqual(_response_status(messages), 200)
        self.assertEqual(inner.calls, ["http", "http"])

    def test_middleware_lifespan_passthrough_and_websocket_rejected(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        inner = _RecordingApp()
        app = BearerTokenAuthMiddleware(inner, _TEST_TOKEN)
        asyncio.run(_drive_asgi(app, scope_type="lifespan"))
        self.assertEqual(inner.calls, ["lifespan"])
        messages = asyncio.run(_drive_asgi(app, scope_type="websocket"))
        self.assertEqual(messages, [{"type": "websocket.close", "code": 1008}])
        self.assertEqual(inner.calls, ["lifespan"])

    def test_middleware_rejects_weak_or_malformed_token_without_echoing_it(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        for bad in ("", "short-synthetic", "synthetic token with spaces " + "c" * 32, "synthetic-é-" + "d" * 32):
            with self.assertRaises(ValueError) as ctx:
                BearerTokenAuthMiddleware(_RecordingApp(), bad)
            if bad:
                self.assertNotIn(bad, str(ctx.exception))

    def test_build_sse_app_mcp1_style_clears_localhost_only_host_check_off_loopback(self) -> None:
        """mcp 1.x: sse_app(mount_path) reads transport_security from server.settings."""
        from empower_personal_dashboard.mcp_server import (
            BearerTokenAuthMiddleware,
            build_sse_app,
        )

        inner = _RecordingApp()
        sdk_default = object()

        class _V1Server:
            def __init__(self) -> None:
                self.settings = types.SimpleNamespace(transport_security=sdk_default)
                self.seen = []

            def sse_app(self, mount_path=None):
                self.seen.append(self.settings.transport_security)
                return inner

        loopback = _V1Server()
        self.assertIs(build_sse_app(loopback, host="127.0.0.1"), inner)
        self.assertEqual(loopback.seen, [sdk_default])

        remote = _V1Server()
        wrapped = build_sse_app(remote, host="0.0.0.0", auth_token=_TEST_TOKEN)
        self.assertIsInstance(wrapped, BearerTokenAuthMiddleware)
        self.assertEqual(remote.seen, [None])
        # Restored afterwards, so the server object is not left without the check.
        self.assertIs(remote.settings.transport_security, sdk_default)

    def test_build_sse_app_mcp2_style_passes_host(self) -> None:
        from empower_personal_dashboard.mcp_server import build_sse_app

        seen = {}
        inner = _RecordingApp()

        class _V2Server:
            def sse_app(self, *, host="127.0.0.1"):
                seen["host"] = host
                return inner

        self.assertIs(build_sse_app(_V2Server(), host="::1"), inner)
        self.assertEqual(seen["host"], "::1")

    def test_build_sse_app_fails_loudly_without_sse_support(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            build_sse_app,
        )

        with self.assertRaises(MCPTransportSecurityError):
            build_sse_app(object(), host="127.0.0.1")

    def test_build_sse_app_refuses_non_loopback_without_token(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            build_sse_app,
        )

        class _Server:
            def sse_app(self, *, host="127.0.0.1"):
                raise AssertionError("SDK app must not be built when refusing")

        for host in ("0.0.0.0", "::", "192.168.0.10", "127.0.0.5"):
            with self.assertRaises(MCPTransportSecurityError):
                build_sse_app(_Server(), host=host)

    def test_build_sse_app_rejects_weak_or_malformed_token_without_echoing_it(self) -> None:
        from empower_personal_dashboard.mcp_server import (
            MCPTransportSecurityError,
            build_sse_app,
        )

        class _Server:
            def sse_app(self, *, host="127.0.0.1", transport_security=None):
                return _RecordingApp()

        for bad in ("", "short-synthetic", "synthetic token with spaces " + "c" * 32, "synthetic-é-" + "d" * 32):
            with self.assertRaises(MCPTransportSecurityError) as ctx:
                build_sse_app(_Server(), host="127.0.0.1", auth_token=bad)
            if bad:
                self.assertNotIn(bad, str(ctx.exception))
            self.assertIn("auth_token", str(ctx.exception))

    def test_serve_http_app_delegates_to_uvicorn(self) -> None:
        from empower_personal_dashboard.mcp_server import _serve_http_app

        fake_uvicorn = MagicMock()
        app = object()
        with patch.dict("sys.modules", {"uvicorn": fake_uvicorn}):
            _serve_http_app(app, host="127.0.0.1", port=8123, log_level="info")
        fake_uvicorn.run.assert_called_once_with(app, host="127.0.0.1", port=8123, log_level="info")

    def test_main_strips_brackets_from_ipv6_bind_host(self) -> None:
        result = self._run_main(["--transport", "sse", "--host", "[::1]"])
        self.assertIsNone(result.exit_code)
        result.build.assert_called_once_with(result.server, host="::1", auth_token=None)
        self.assertEqual(result.serve.call_args[1]["host"], "::1")

    # Dependency-gated skip is an explicit exception to the unconditional-test rule:
    # the real-SDK check needs the optional 'mcp' extra (unavailable on Python 3.9);
    # CI installs it on 3.10+, and the stubbed-SDK tests above cover the same logic everywhere.
    @unittest.skipIf(FastMCP is None, "requires the optional 'mcp' package")
    def test_real_sdk_sse_app_is_gated_by_bearer_token(self) -> None:
        from empower_personal_dashboard.mcp_server import build_sse_app

        server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
        app = build_sse_app(server, host="127.0.0.1", auth_token=_TEST_TOKEN)

        unauth = asyncio.run(_drive_asgi(app, method="GET", path="/sse"))
        self.assertEqual(_response_status(unauth), 401)
        wrong = asyncio.run(
            _drive_asgi(app, method="POST", path="/messages/", headers={"Authorization": f"Bearer {_WRONG_TOKEN}"})
        )
        self.assertEqual(_response_status(wrong), 401)
        # With the right token the request reaches the SDK, which rejects it for its own
        # reason (no session_id), proving pass-through without opening a long-lived stream.
        authed = asyncio.run(
            _drive_asgi(
                app,
                method="POST",
                path="/messages/",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Content-Type": "application/json"},
            )
        )
        self.assertEqual(_response_status(authed), 400)

        # Non-loopback with token: Host/Origin checks disabled, allowing non-local host headers
        app_nonloop = build_sse_app(server, host="0.0.0.0", auth_token=_TEST_TOKEN)
        authed_nonloop = asyncio.run(
            _drive_asgi(
                app_nonloop,
                method="POST",
                path="/messages/",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Content-Type": "application/json"},
                host_header=b"example.com:8000",
            )
        )
        self.assertEqual(_response_status(authed_nonloop), 400)

    def _run_main(self, argv, env=None, build_error=None, real_build=False, server=None):
        """Run mcp_server.main() with the server, app builder, and socket runner stubbed."""
        from empower_personal_dashboard import mcp_server

        fake_server = server if server is not None else MagicMock()
        serve = MagicMock()
        built_app = object()
        build = (
            MagicMock(wraps=mcp_server.build_sse_app)
            if real_build
            else MagicMock(return_value=built_app, side_effect=build_error)
        )
        stderr = __import__("io").StringIO()
        environ = {k: v for k, v in os.environ.items() if k != "EMPOWER_MCP_AUTH_TOKEN"}
        environ.update(env or {})
        with patch.object(mcp_server, "FastMCP", object()), \
                patch.object(mcp_server, "create_mcp_server", return_value=fake_server) as create, \
                patch.object(mcp_server, "build_sse_app", build), \
                patch.object(mcp_server, "_serve_http_app", serve), \
                patch.dict(os.environ, environ, clear=True), \
                patch("sys.argv", ["empower-mcp", "--sandbox"] + argv), \
                patch("sys.stderr", stderr), \
                self.assertLogs("empower_personal_dashboard.mcp", level="DEBUG") as logs:
            mcp_server.logger.debug("capture start")
            exit_code = None
            try:
                mcp_server.main()
            except SystemExit as exc:
                exit_code = exc.code
        return types.SimpleNamespace(
            exit_code=exit_code,
            stderr=stderr.getvalue(),
            logs="\n".join(logs.output),
            server=fake_server,
            create=create,
            build=build,
            serve=serve,
            app=built_app,
        )

    def test_middleware_rejects_duplicate_authorization_headers(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        inner = _RecordingApp()
        app = BearerTokenAuthMiddleware(inner, _TEST_TOKEN)
        good = ("Bearer " + _TEST_TOKEN).encode("latin-1")
        messages = asyncio.run(
            _drive_asgi(app, extra_raw_headers=[(b"authorization", good), (b"Authorization", good)])
        )
        self.assertEqual(_response_status(messages), 401)
        self.assertEqual(inner.calls, [])

    def test_resolve_token_refuses_whitespace_only_token_on_loopback(self) -> None:
        """A blank-looking token is a misconfiguration, not a request for no authentication."""
        from empower_personal_dashboard.mcp_server import (
            MCP_AUTH_TOKEN_ENV,
            MCPTransportSecurityError,
            _resolve_http_auth_token,
        )

        with self.assertRaises(MCPTransportSecurityError):
            _resolve_http_auth_token("127.0.0.1", False, environ={MCP_AUTH_TOKEN_ENV: " " * 32})
        # An empty value stays "unset", the usual meaning in .env files.
        self.assertIsNone(_resolve_http_auth_token("127.0.0.1", False, environ={MCP_AUTH_TOKEN_ENV: ""}))

    def test_resolve_token_strips_surrounding_whitespace(self) -> None:
        from empower_personal_dashboard.mcp_server import _resolve_http_auth_token

        token = _resolve_http_auth_token(
            "0.0.0.0", require_auth=False, environ={"EMPOWER_MCP_AUTH_TOKEN": f"  {_TEST_TOKEN}\n"}
        )
        self.assertEqual(token, _TEST_TOKEN)

    def test_build_sse_app_mcp2_style_disables_host_check_only_when_token_set(self) -> None:
        """mcp 2.x: with a token, forwarded public Host headers must not be rejected (421)."""
        from empower_personal_dashboard.mcp_server import (
            BearerTokenAuthMiddleware,
            build_sse_app,
        )

        calls = []
        inner = _RecordingApp()

        class _V2Server:
            def sse_app(self, *, host="127.0.0.1", transport_security=None):
                calls.append({"host": host, "transport_security": transport_security})
                return inner

        # Hermetic on Python 3.9 (no 'mcp'): provide a stand-in settings class only when
        # the real SDK module is unavailable.
        sdk_modules = {}
        try:
            import mcp.server.transport_security  # noqa: F401
        except ImportError:
            stand_in = types.ModuleType("mcp.server.transport_security")
            stand_in.TransportSecuritySettings = lambda **kwargs: types.SimpleNamespace(**kwargs)
            sdk_modules["mcp.server.transport_security"] = stand_in

        # No token on loopback: leave transport_security unset so the SDK auto-enables
        # its Host/Origin (DNS-rebinding) check.
        self.assertIs(build_sse_app(_V2Server(), host="127.0.0.1"), inner)
        self.assertIsNone(calls[-1]["transport_security"])

        # Token on loopback (tunnel / reverse-proxy case): check explicitly disabled.
        with patch.dict("sys.modules", sdk_modules):
            wrapped = build_sse_app(_V2Server(), host="127.0.0.1", auth_token=_TEST_TOKEN)
        self.assertIsInstance(wrapped, BearerTokenAuthMiddleware)
        settings = calls[-1]["transport_security"]
        self.assertIsNotNone(settings)
        self.assertFalse(settings.enable_dns_rebinding_protection)

    def test_build_sse_app_mcp1_style_clears_host_check_when_token_set_on_loopback(self) -> None:
        from empower_personal_dashboard.mcp_server import build_sse_app

        sdk_default = object()

        class _V1Server:
            def __init__(self) -> None:
                self.settings = types.SimpleNamespace(transport_security=sdk_default)
                self.seen = []

            def sse_app(self, mount_path=None):
                self.seen.append(self.settings.transport_security)
                return _RecordingApp()

        server = _V1Server()
        build_sse_app(server, host="127.0.0.1", auth_token=_TEST_TOKEN)
        build_sse_app(server, host="127.0.0.1")
        # Token build saw the check disabled; the later unauthenticated build kept it.
        self.assertEqual(server.seen, [None, sdk_default])
        self.assertIs(server.settings.transport_security, sdk_default)

    @unittest.skipIf(FastMCP is None, "requires the optional 'mcp' package")
    def test_real_sdk_host_check_disabled_only_when_token_configured(self) -> None:
        """A proxy forwarding a public Host to a loopback bind works only with a token."""
        from empower_personal_dashboard.mcp_server import build_sse_app

        server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
        public_host = b"mcp.example.test"
        authed = asyncio.run(
            _drive_asgi(
                build_sse_app(server, host="127.0.0.1", auth_token=_TEST_TOKEN),
                method="POST",
                path="/messages/",
                headers={"Authorization": f"Bearer {_TEST_TOKEN}", "Content-Type": "application/json"},
                host_header=public_host,
            )
        )
        self.assertEqual(_response_status(authed), 400)  # reached the SDK handler, not 421

        unauth_loopback = asyncio.run(
            _drive_asgi(
                build_sse_app(server, host="127.0.0.1"),
                method="POST",
                path="/messages/",
                headers={"Content-Type": "application/json"},
                host_header=public_host,
            )
        )
        self.assertEqual(_response_status(unauth_loopback), 421)  # DNS-rebinding check kept

    @unittest.skipIf(FastMCP is None, "requires the optional 'mcp' package")
    def test_real_sdk_keeps_host_check_for_every_accepted_loopback_spelling(self) -> None:
        """Each spelling accepted without a token must end up with the SDK's rebinding check."""
        from empower_personal_dashboard.mcp_server import build_sse_app

        for host in ("127.0.0.1", "localhost", "LOCALHOST", "::1", "[::1]", " localhost "):
            with self.subTest(host=host):
                server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                response = asyncio.run(
                    _drive_asgi(
                        build_sse_app(server, host=host),
                        method="POST",
                        path="/messages/",
                        headers={"Content-Type": "application/json"},
                        host_header=b"rebinding.example.test",
                    )
                )
                self.assertEqual(_response_status(response), 421)

    def test_normalize_bind_host_returns_sdk_protected_spelling(self) -> None:
        from empower_personal_dashboard.mcp_server import _normalize_bind_host

        cases = {
            "127.0.0.1": "127.0.0.1",
            " 127.0.0.1 ": "127.0.0.1",
            "localhost": "localhost",
            "LOCALHOST": "localhost",
            "::1": "::1",
            "[::1]": "::1",
            "0.0.0.0": "0.0.0.0",
            "[2001:db8::1]": "2001:db8::1",
            "Example.Test": "Example.Test",
        }
        for raw, expected in cases.items():
            self.assertEqual(_normalize_bind_host(raw), expected, raw)

    def test_normalize_bind_host_is_idempotent(self) -> None:
        from empower_personal_dashboard.mcp_server import _normalize_bind_host

        for raw in (
            "127.0.0.1",
            " LOCALHOST ",
            "[::1]",
            "[[::1]]",
            "[ 127.0.0.1 ]",
            "[ localhost ]",
            "[localhost]",
            "[ ::1 ]",
            "[2001:db8::1]",
            "",
        ):
            once = _normalize_bind_host(raw)
            self.assertEqual(_normalize_bind_host(once), once, raw)

    def test_loopback_check_rejects_brackets_around_non_ipv6(self) -> None:
        from empower_personal_dashboard.mcp_server import _is_loopback_host

        for raw in ("[[::1]]", "[ 127.0.0.1 ]", "[ localhost ]", "[localhost]", "[127.0.0.1]", "[ ::1 ]"):
            self.assertFalse(_is_loopback_host(raw), raw)

    def test_build_sse_app_refuses_spellings_the_sdk_would_not_protect(self) -> None:
        """Whatever passes the loopback check must reach the SDK in its exact protected spelling."""
        from empower_personal_dashboard.mcp_server import MCPTransportSecurityError, build_sse_app

        calls = []

        class _V2Server:
            def sse_app(self, *, host="127.0.0.1"):
                calls.append(host)
                return _RecordingApp()

        for raw in ("[[::1]]", "[ 127.0.0.1 ]", "[ localhost ]"):
            with self.subTest(host=raw), self.assertRaises(MCPTransportSecurityError):
                build_sse_app(_V2Server(), host=raw)
        self.assertEqual(calls, [])

    def test_build_sse_app_refuses_unauthenticated_loopback_when_host_check_disabled(self) -> None:
        """mcp 1.x: a server built with the check switched off must not serve without a token."""
        from empower_personal_dashboard.mcp_server import (
            MCP_AUTH_TOKEN_ENV,
            BearerTokenAuthMiddleware,
            MCPTransportSecurityError,
            build_sse_app,
        )

        calls = []

        class _V1Server:
            def __init__(self) -> None:
                self.settings = types.SimpleNamespace(
                    transport_security=types.SimpleNamespace(enable_dns_rebinding_protection=False)
                )

            def sse_app(self, mount_path=None):
                calls.append(mount_path)
                return _RecordingApp()

        with self.assertRaises(MCPTransportSecurityError) as ctx:
            build_sse_app(_V1Server(), host="127.0.0.1")
        self.assertIn(MCP_AUTH_TOKEN_ENV, str(ctx.exception))
        self.assertEqual(calls, [])

        wrapped = build_sse_app(_V1Server(), host="127.0.0.1", auth_token=_TEST_TOKEN)
        self.assertIsInstance(wrapped, BearerTokenAuthMiddleware)

    def test_build_sse_app_passes_sdk_protected_spelling_to_sdk(self) -> None:
        from empower_personal_dashboard.mcp_server import build_sse_app

        seen = []

        class _V2Server:
            def sse_app(self, *, host="127.0.0.1"):
                seen.append(host)
                return _RecordingApp()

        for raw, expected in (("LOCALHOST", "localhost"), ("[::1]", "::1"), (" 127.0.0.1 ", "127.0.0.1")):
            build_sse_app(_V2Server(), host=raw)
            self.assertEqual(seen[-1], expected, raw)

    def test_main_binds_sdk_protected_spelling(self) -> None:
        result = self._run_main(["--transport", "sse", "--host", "LOCALHOST"])
        self.assertIsNone(result.exit_code)
        result.build.assert_called_once_with(result.server, host="localhost", auth_token=None)
        self.assertEqual(result.serve.call_args[1]["host"], "localhost")

    def test_build_sse_app_refuses_unauthenticated_loopback_when_sdk_has_no_host_check(self) -> None:
        """mcp < 1.23 leaves transport_security unset, so a rebinding page could reach the tools."""
        from empower_personal_dashboard.mcp_server import (
            MCP_AUTH_TOKEN_ENV,
            BearerTokenAuthMiddleware,
            MCPTransportSecurityError,
            build_sse_app,
        )

        calls = []

        class _OldV1Server:
            def __init__(self) -> None:
                self.settings = types.SimpleNamespace(transport_security=None)

            def sse_app(self, mount_path=None):
                calls.append(mount_path)
                return _RecordingApp()

        with self.assertRaises(MCPTransportSecurityError) as ctx:
            build_sse_app(_OldV1Server(), host="127.0.0.1")
        self.assertIn(MCP_AUTH_TOKEN_ENV, str(ctx.exception))
        self.assertIn("1.23", str(ctx.exception))
        self.assertEqual(calls, [])

        # A token is the control, so the same SDK may still serve authenticated traffic.
        wrapped = build_sse_app(_OldV1Server(), host="127.0.0.1", auth_token=_TEST_TOKEN)
        self.assertIsInstance(wrapped, BearerTokenAuthMiddleware)

    def test_main_warns_plaintext_bearer_token_only_off_loopback(self) -> None:
        env = {"EMPOWER_MCP_AUTH_TOKEN": _TEST_TOKEN}
        remote = self._run_main(["--transport", "sse", "--host", "0.0.0.0"], env=env)
        self.assertIn("unencrypted", remote.logs)
        self.assertIn("WARNING", remote.logs)
        local = self._run_main(["--transport", "sse", "--require-auth"], env=env)
        self.assertNotIn("unencrypted", local.logs)

    def test_main_wires_real_build_sse_app_to_server(self) -> None:
        from empower_personal_dashboard.mcp_server import BearerTokenAuthMiddleware

        inner = _RecordingApp()

        class _V2Server:
            def sse_app(self, *, host="127.0.0.1", transport_security=None):
                return inner

        result = self._run_main(
            ["--transport", "sse", "--host", "0.0.0.0", "--port", "8124"],
            env={"EMPOWER_MCP_AUTH_TOKEN": _TEST_TOKEN},
            real_build=True,
            server=_V2Server(),
        )
        self.assertIsNone(result.exit_code)
        served = result.serve.call_args[0][0]
        self.assertIsInstance(served, BearerTokenAuthMiddleware)
        self.assertIs(served.app, inner)
        self.assertEqual(result.serve.call_args[1]["port"], 8124)

    def test_main_refuses_sse_on_all_interfaces_without_token(self) -> None:
        result = self._run_main(["--transport", "sse", "--host", "0.0.0.0"])
        self.assertEqual(result.exit_code, 2)
        self.assertIn("EMPOWER_MCP_AUTH_TOKEN", result.stderr)
        self.assertIn("0.0.0.0", result.stderr)
        result.create.assert_not_called()
        result.serve.assert_not_called()
        result.server.run.assert_not_called()

    def test_main_refuses_require_auth_on_loopback_without_token(self) -> None:
        result = self._run_main(["--transport", "sse", "--require-auth"])
        self.assertEqual(result.exit_code, 2)
        self.assertIn("--require-auth", result.stderr)
        result.serve.assert_not_called()

    def test_main_serves_sse_on_loopback_without_token(self) -> None:
        result = self._run_main(["--transport", "sse", "--port", "8123"])
        self.assertIsNone(result.exit_code)
        result.build.assert_called_once_with(result.server, host="127.0.0.1", auth_token=None)
        result.serve.assert_called_once()
        args, kwargs = result.serve.call_args
        self.assertIs(args[0], result.app)
        self.assertEqual(kwargs["host"], "127.0.0.1")
        self.assertEqual(kwargs["port"], 8123)
        result.server.run.assert_not_called()

    def test_main_serves_sse_on_all_interfaces_with_token_and_never_logs_it(self) -> None:
        result = self._run_main(
            ["--transport", "sse", "--host", "0.0.0.0", "--debug"],
            env={"EMPOWER_MCP_AUTH_TOKEN": _TEST_TOKEN},
        )
        self.assertIsNone(result.exit_code)
        result.build.assert_called_once_with(result.server, host="0.0.0.0", auth_token=_TEST_TOKEN)
        result.serve.assert_called_once()
        self.assertIn("bearer", result.logs.lower())
        self.assertNotIn(_TEST_TOKEN, result.logs)
        self.assertNotIn(_TEST_TOKEN, result.stderr)

    def test_main_exits_cleanly_when_sdk_cannot_build_sse_app(self) -> None:
        from empower_personal_dashboard.mcp_server import MCPTransportSecurityError

        result = self._run_main(
            ["--transport", "sse"], build_error=MCPTransportSecurityError("synthetic: no SSE app")
        )
        self.assertEqual(result.exit_code, 2)
        self.assertIn("synthetic: no SSE app", result.stderr)
        result.serve.assert_not_called()

    def test_main_stdio_unaffected_by_http_auth(self) -> None:
        result = self._run_main([], env={})
        self.assertIsNone(result.exit_code)
        result.server.run.assert_called_once_with(transport="stdio")
        result.build.assert_not_called()
        result.serve.assert_not_called()
        # --host is ignored for stdio, so a non-loopback value must not block it.
        result = self._run_main(["--host", "0.0.0.0"], env={})
        self.assertIsNone(result.exit_code)
        result.server.run.assert_called_once_with(transport="stdio")


class TestExportDataDirectoryPinning(unittest.TestCase):
    """Regression tests for issue #133: export writes stay in the authorized directory."""

    @staticmethod
    def _swap_dir_for_symlink(victim_dir: Path, attacker_dir: Path) -> Path:
        """Rename ``victim_dir`` aside and plant a symlink to ``attacker_dir`` in its place."""
        moved = victim_dir.with_name(victim_dir.name + "_moved")
        os.rename(victim_dir, moved)
        victim_dir.symlink_to(attacker_dir, target_is_directory=True)
        return moved

    def _racing_server(self, victim_dir: Path, attacker_dir: Path, moved: dict):
        """Build a server whose balances fetch swaps the destination for a symlink mid-export."""
        racing_client = EmpowerDashboardClient(mock_mode=True)
        real_fetch = racing_client.fetch_balances

        def fetch_then_swap():
            moved["dir"] = self._swap_dir_for_symlink(victim_dir, attacker_dir)
            return real_fetch()

        racing_client.fetch_balances = fetch_then_swap
        return create_mcp_server(client=racing_client)

    def _run_export(self, server, args):
        async def call():
            res = await server.call_tool("export_data", args)
            return json.loads(res.content[0].text)

        return asyncio.run(call())

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_destination_swapped_during_fetch_does_not_redirect_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            export_root = root / "exports"
            victim_dir = export_root / "run"
            victim_dir.mkdir(parents=True)
            attacker_dir = root / "outside"
            attacker_dir.mkdir()
            outside_file = attacker_dir / "empower_balances.json"
            outside_file.write_text("OUTSIDE-EXPORT-ROOT", encoding="utf-8")
            moved: dict = {}

            with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(export_root)}):
                with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                    server = self._racing_server(victim_dir, attacker_dir, moved)
                    payload = self._run_export(
                        server, {"destination_dir": str(victim_dir), "scope": "balances", "export_csv": True}
                    )

            self.assertEqual(outside_file.read_text(encoding="utf-8"), "OUTSIDE-EXPORT-ROOT")
            self.assertEqual([p.name for p in attacker_dir.iterdir()], ["empower_balances.json"])
            self.assertEqual(payload["status"], "success", payload)
            pinned = moved["dir"]
            self.assertEqual(
                sorted(p.name for p in pinned.iterdir()), ["empower_balances.csv", "empower_balances.json"]
            )
            self.assertIn("accounts", json.loads((pinned / "empower_balances.json").read_text(encoding="utf-8")))

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_beancount_export_refuses_destination_swapped_during_fetch(self) -> None:
        # The JSON write lands in the pinned directory; the path-based ledger
        # writer then refuses the now-symlinked destination (beancount.py guard),
        # so nothing reaches the directory outside the export root.
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir).resolve()
            export_root = root / "exports"
            victim_dir = export_root / "run"
            victim_dir.mkdir(parents=True)
            attacker_dir = root / "outside"
            attacker_dir.mkdir()
            moved: dict = {}

            with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(export_root)}):
                with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                    server = self._racing_server(victim_dir, attacker_dir, moved)
                    payload = self._run_export(
                        server,
                        {
                            "destination_dir": str(victim_dir),
                            "scope": "balances",
                            "export_csv": False,
                            "export_beancount": True,
                        },
                    )

            self.assertEqual(payload["status"], "error", payload)
            self.assertEqual(payload["error_code"], "EXPORT_ERROR", payload)
            self.assertIn("inside symlinked directory", payload["message"])
            self.assertEqual(list(attacker_dir.iterdir()), [])
            self.assertEqual([p.name for p in moved["dir"].iterdir()], ["empower_balances.json"])

    def _export_with_ledger_swap(self, victim_dir: Path, attacker_dir: Path, export_root: Path, moved: dict):
        """Run a beancount export that swaps the destination during ledger generation."""
        from empower_personal_dashboard.beancount import BeancountGenerator

        real_generate = BeancountGenerator.generate_accounts_bean

        def swap_then_generate(gen_self, *args, **kwargs):
            if "dir" not in moved:
                moved["dir"] = self._swap_dir_for_symlink(victim_dir, attacker_dir)
            return real_generate(gen_self, *args, **kwargs)

        with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(export_root)}):
            with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                with patch.object(BeancountGenerator, "generate_accounts_bean", swap_then_generate):
                    server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                    return self._run_export(
                        server,
                        {
                            "destination_dir": str(victim_dir),
                            "scope": "balances",
                            "export_csv": False,
                            "export_beancount": True,
                        },
                    )

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_beancount_ledger_pinned_when_destination_swapped_after_check(self) -> None:
        # #167: a swap after the ledger path check (here, during generation)
        # must not redirect the ledger: ledger/ is pinned relative to the
        # already-pinned export directory, or (without dir_fd) refused.
        from empower_personal_dashboard import _safe_io

        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                with tempfile.TemporaryDirectory() as tmpdir:
                    root = Path(tmpdir).resolve()
                    export_root = root / "exports"
                    victim_dir = export_root / "run"
                    victim_dir.mkdir(parents=True)
                    attacker_dir = root / "outside"
                    attacker_dir.mkdir()
                    moved: dict = {}
                    use_fd = _safe_io.DIR_FD_SUPPORTED and not fallback
                    with patch.object(_safe_io, "DIR_FD_SUPPORTED", use_fd):
                        payload = self._export_with_ledger_swap(victim_dir, attacker_dir, export_root, moved)

                    self.assertEqual(list(attacker_dir.iterdir()), [])
                    pinned = moved["dir"]
                    if use_fd:
                        self.assertEqual(payload["status"], "success", payload)
                        self.assertEqual(sorted(p.name for p in pinned.iterdir()), ["empower_balances.json", "ledger"])
                        self.assertEqual(
                            sorted(p.name for p in (pinned / "ledger").iterdir()),
                            ["accounts.bean", "balances.bean", "holdings.bean", "main.bean", "prices.bean",
                             "transactions.bean"],
                        )
                    else:
                        self.assertEqual(payload["status"], "error", payload)
                        self.assertEqual(payload["error_code"], "EXPORT_ERROR", payload)
                        self.assertIn("changed since it was pinned", payload["message"])
                        self.assertEqual([p.name for p in pinned.iterdir()], ["empower_balances.json"])

    def test_export_writes_preserve_existing_file_mode(self) -> None:
        # Atomic replacement must not widen (or reset) an existing export's mode.
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir).resolve()
            existing = dest / "empower_balances.json"
            existing.write_text("{}", encoding="utf-8")
            os.chmod(existing, 0o600)
            with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(dest)}):
                with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                    server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                    payload = self._run_export(
                        server, {"destination_dir": str(dest), "scope": "balances", "export_csv": False}
                    )
            self.assertEqual(payload["status"], "success", payload)
            self.assertEqual(existing.stat().st_mode & 0o777, 0o600)
            self.assertIn("accounts", json.loads(existing.read_text(encoding="utf-8")))

    def test_new_export_files_created_owner_only_despite_permissive_umask(self) -> None:
        # Exports hold financial data: a new file is 0600 regardless of umask.
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir).resolve()
            previous = os.umask(0o022)
            try:
                with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(dest)}):
                    with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                        server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                        payload = self._run_export(
                            server, {"destination_dir": str(dest), "scope": "balances", "export_csv": True}
                        )
            finally:
                os.umask(previous)
            self.assertEqual(payload["status"], "success", payload)
            written = sorted(p for p in dest.iterdir() if p.is_file())
            self.assertTrue(written)
            for path in written:
                with self.subTest(file=path.name):
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_export_failure_mid_write_keeps_previous_file_and_closes_pinned_dir(self) -> None:
        # A serialization failure part-way through a CSV must leave the previous
        # export intact, leave no temp file, report EXPORT_ERROR and release the
        # pinned directory fd.
        from empower_personal_dashboard._safe_io import PinnedDir

        closed = []

        class _TrackingPinnedDir(PinnedDir):
            def close(self) -> None:
                closed.append(self.path)
                super().close()

        def explode(balances, f) -> None:
            f.write("institution,account_name\n")
            raise RuntimeError("synthetic serialization failure")

        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir).resolve()
            previous_csv = dest / "empower_balances.csv"
            previous_csv.write_text("PREVIOUS-EXPORT", encoding="utf-8")
            with patch.dict(os.environ, {"EMPOWER_EXPORT_ROOT": str(dest)}):
                with patch("empower_personal_dashboard.mcp_server.FastMCP", FastMCP or _FakeFastMCP):
                    server = create_mcp_server(client=EmpowerDashboardClient(mock_mode=True))
                    with (
                        patch("empower_personal_dashboard.mcp_server.PinnedDir", _TrackingPinnedDir),
                        patch("empower_personal_dashboard.mcp_server.write_balances_csv", side_effect=explode),
                    ):
                        payload = self._run_export(
                            server, {"destination_dir": str(dest), "scope": "balances", "export_csv": True}
                        )
            self.assertEqual(payload["status"], "error", payload)
            self.assertEqual(payload["error_code"], "EXPORT_ERROR")
            self.assertEqual(previous_csv.read_text(encoding="utf-8"), "PREVIOUS-EXPORT")
            self.assertEqual(
                sorted(p.name for p in dest.iterdir()), ["empower_balances.csv", "empower_balances.json"]
            )
            self.assertEqual(closed, [dest])


if __name__ == "__main__":
    unittest.main()
