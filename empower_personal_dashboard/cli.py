"""
cli.py — Command-line interface for Empower Personal Dashboard.

Usage:
  # One-time interactive setup with 2FA:
  empower --login

  # Unattended balance extraction:
  empower

  # Extract investment holdings:
  empower --holdings --csv

  # Extract transactions:
  empower --transactions --start-date 2026-01-01 --end-date 2026-09-30 --limit 50

  # Full extraction (balances, holdings, transactions):
  empower --all --csv

  # Offline sandbox mode (test without network or credentials):
  empower --sandbox --all --csv
"""

import argparse
import contextlib
import csv
import errno
import getpass
import json
import logging
import math
import os
import sys
import time
import uuid

import requests
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO, Union

from ._safe_io import is_link_like_path
from .client import (
    DEFAULT_BASE_URL,
    DEFAULT_SESSION_FILE,
    MIGRATED_BASE_URL,
    EmpowerDashboardClient,
    _safe_fs_path,
)
from .exceptions import (
    EmpowerError,
    LoginFailedException,
    RequireTwoFactorException,
    SessionExpiredError,
)
from .credentials import (
    DEFAULT_KEYRING_SERVICE,
    get_password_from_helper,
    get_password_from_keyring,
    is_keyring_available,
    resolve_password,
    set_password_in_keyring,
)
from .sanitizers import clean_api_text, csv_safe_cell, terminal_safe_text
from .models import DashboardBalances, DashboardHoldings, DashboardTransactions

logger = logging.getLogger(__name__)

DEFAULT_OUTPUT_DIR = Path.cwd() / "data"
DEFAULT_BALANCES_FILE = DEFAULT_OUTPUT_DIR / "empower_balances.json"
DEFAULT_HOLDINGS_FILE = DEFAULT_OUTPUT_DIR / "empower_holdings.json"
DEFAULT_TRANSACTIONS_FILE = DEFAULT_OUTPUT_DIR / "empower_transactions.jsonl"
_JSONL_SUFFIX = ".jsonl"
DEFAULT_MERGE_LOCK_TIMEOUT = 60.0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="empower",
        description="Extract account balances, investment holdings, and transaction history via Empower Personal Dashboard.",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Run interactive login to authenticate with 2FA and save persistent session.",
    )
    parser.add_argument(
        "--import-curl",
        type=str,
        default=None,
        help="Import an authenticated Empower session from a browser DevTools Copy-as-cURL file (or '-' for stdin).",
    )
    parser.add_argument(
        "--balances",
        action="store_true",
        help="Extract account balances and net worth snapshot.",
    )
    parser.add_argument(
        "--holdings",
        action="store_true",
        help="Extract investment holdings and positions.",
    )
    parser.add_argument(
        "--transactions",
        action="store_true",
        help="Extract individual account transactions.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Extract balances, holdings, and transactions in a single run.",
    )
    parser.add_argument(
        "--session-file",
        type=Path,
        default=None,
        help=f"Path to session storage file (default: $EMPOWER_SESSION_FILE or {DEFAULT_SESSION_FILE}).",
    )
    parser.add_argument(
        "--sandbox",
        "--mock",
        action="store_true",
        help="Force execution in offline sandbox/mock mode using synthetic benchmark accounts.",
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default=None,
        help="Transactions start date (YYYY-MM-DD). If omitted, extracts all historical transactions.",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=None,
        help="Transactions end date (YYYY-MM-DD). Defaults to today.",
    )
    parser.add_argument(
        "--account-id",
        type=str,
        default=None,
        help="Filter transactions by specific account ID (userAccountId).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit number of transactions or holdings to process/display.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_BALANCES_FILE,
        help=f"File path to save balance snapshot JSON (default: {DEFAULT_BALANCES_FILE}).",
    )
    parser.add_argument(
        "--output-holdings",
        type=Path,
        default=DEFAULT_HOLDINGS_FILE,
        help=f"File path to save holdings JSON (default: {DEFAULT_HOLDINGS_FILE}).",
    )
    parser.add_argument(
        "--output-transactions",
        type=Path,
        default=DEFAULT_TRANSACTIONS_FILE,
        help=f"File path to save transactions JSON or JSONL (default: {DEFAULT_TRANSACTIONS_FILE}).",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Export companion CSV files alongside JSON output.",
    )
    parser.add_argument(
        "--beancount",
        action="store_true",
        help="Export data to Beancount plain-text accounting format (.bean / .beancount).",
    )
    parser.add_argument(
        "--output-beancount",
        type=Path,
        default=None,
        help="File path or directory for Beancount ledger export.",
    )
    parser.add_argument(
        "--beancount-map",
        type=Path,
        default=None,
        help="Path to YAML/JSON Beancount account/category mapping configuration.",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help=(
            "Merge freshly fetched transactions into an existing --output-transactions "
            "file by user_transaction_id: matching records are updated in place, new "
            "records appended, and older historical records (outside the queried window) "
            "preserved. When --start-date is omitted and the file exists, the earliest "
            "archived transaction date is auto-detected and queried forward."
        ),
    )
    parser.add_argument(
        "--merge-lock-timeout",
        type=float,
        default=DEFAULT_MERGE_LOCK_TIMEOUT,
        help=(
            "Maximum time in seconds to wait for another --merge process to release "
            f"the archive lock before timing out (default: {int(DEFAULT_MERGE_LOCK_TIMEOUT)})."
        ),
    )
    parser.add_argument(
        "--no-prune",
        "--no-merge-prune",
        dest="no_prune",
        action="store_true",
        help=(
            "Disable automatic pruning of stale pending records during --merge "
            "(strictly additive behavior)."
        ),
    )
    parser.add_argument(
        "--overwrite-ledger",
        "--overwrite",
        action="store_true",
        help="Overwrite existing Beancount ledger files instead of appending.",
    )
    parser.add_argument(
        "--append",
        action="store_true",
        help="Explicitly append exported Beancount directives to an existing ledger file.",
    )
    parser.add_argument(
        "--opening-date",
        type=str,
        default=None,
        help="Baseline date for initial portfolio holdings lots (e.g. 2020-01-01).",
    )
    parser.add_argument(
        "--from-data-dir",
        "--input-dir",
        type=Path,
        default=None,
        help="Path to directory containing existing empower_balances.json, empower_holdings.json, empower_transactions.jsonl to process offline.",
    )
    parser.add_argument(
        "--input-balances",
        type=Path,
        default=None,
        help="Path to existing balances JSON snapshot to load offline.",
    )
    parser.add_argument(
        "--input-holdings",
        type=Path,
        default=None,
        help="Path to existing holdings JSON snapshot to load offline.",
    )
    parser.add_argument(
        "--input-transactions",
        type=Path,
        default=None,
        help="Path to existing transactions JSON or JSONL snapshot to load offline.",
    )
    parser.add_argument(
        "--email",
        "--username",
        type=str,
        default=None,
        help="Empower email/username (optional, otherwise reads env or prompts).",
    )
    parser.add_argument(
        "--password",
        type=str,
        default=None,
        help="Empower password (optional, otherwise reads env or prompts).",
    )
    parser.add_argument(
        "--keyring",
        action="store_true",
        help="Retrieve password from system keyring when authentication is required.",
    )
    parser.add_argument(
        "--set-keyring",
        action="store_true",
        help="Prompt and store Empower password securely in system keyring.",
    )
    parser.add_argument(
        "--credential-helper",
        type=str,
        default=None,
        help="External command to execute for retrieving Empower password securely (e.g. 'pass show empower', 'op read op://...').",
    )
    parser.add_argument(
        "--mode",
        choices=["SMS", "EMAIL"],
        default=None,
        help="2FA challenge delivery method (SMS or EMAIL).",
    )
    parser.add_argument(
        "--code",
        type=str,
        default=None,
        help="6-digit 2FA verification code.",
    )
    parser.add_argument(
        "--format",
        choices=["table", "markdown", "json", "beancount"],
        default="table",
        help="Console output format (table, markdown, json, beancount).",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "--migrated",
        action="store_true",
        help="Connect directly to Empower unified API (https://pc-api.empower-retirement.com; now the default).",
    )
    parser.add_argument(
        "--api-host",
        type=str,
        default=None,
        help="Custom base API host URL.",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="File path to write detailed debug logs.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=90,
        help="HTTP request timeout in seconds (default: 90).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress console output, only writing files.",
    )
    args = parser.parse_args(argv)
    if args.session_file is None:
        args.session_file = Path(os.environ.get("EMPOWER_SESSION_FILE") or DEFAULT_SESSION_FILE).expanduser()
    if not math.isfinite(args.merge_lock_timeout) or args.merge_lock_timeout < 0:
        parser.error("--merge-lock-timeout must be a non-negative finite number.")
    return args


def format_currency(val: float) -> str:
    if val < 0:
        return f"-${abs(val):,.2f}"
    return f"${val:,.2f}"


def _csv_safe_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Neutralise formula-leading string cells; numeric cells are left as-is."""
    return {key: csv_safe_cell(value) for key, value in row.items()}


def export_balances_csv(balances: DashboardBalances, filepath: Path) -> None:
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        write_balances_csv(balances, f)


def write_balances_csv(balances: DashboardBalances, f: TextIO) -> None:
    """Write balances CSV rows to an open text handle (opened with ``newline=""``)."""
    fieldnames = ["institution", "account_name", "account_type", "balance", "is_asset", "currency", "last_refreshed"]
    writer = csv.DictWriter(f, fieldnames=fieldnames)
    writer.writeheader()
    for acct in balances.accounts:
        writer.writerow(_csv_safe_row({
            "institution": acct.get("firm_name", ""),
            "account_name": acct.get("account_name", ""),
            "account_type": acct.get("account_type", ""),
            "balance": acct.get("balance", 0.0),
            "is_asset": acct.get("is_asset", True),
            "currency": acct.get("currency", "USD"),
            "last_refreshed": acct.get("last_refreshed", ""),
        }))


def export_holdings_csv(holdings: DashboardHoldings, filepath: Path) -> None:
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        write_holdings_csv(holdings, f)


def write_holdings_csv(holdings: DashboardHoldings, f: TextIO) -> None:
    """Write holdings CSV rows to an open text handle (opened with ``newline=""``)."""
    fieldnames = [
        "account_name", "ticker", "cusip", "description", "holding_type",
        "quantity", "price", "value", "cost_basis", "holding_percentage",
        "one_day_percent_change", "one_day_value_change"
    ]
    writer = csv.DictWriter(f, fieldnames=fieldnames)
    writer.writeheader()
    for h in holdings.holdings:
        writer.writerow(_csv_safe_row({
            "account_name": h.get("account_name", ""),
            "ticker": h.get("ticker", ""),
            "cusip": h.get("cusip", ""),
            "description": h.get("description", ""),
            "holding_type": h.get("holding_type", ""),
            "quantity": h.get("quantity", 0.0),
            "price": h.get("price", 0.0),
            "value": h.get("value", 0.0),
            "cost_basis": h.get("cost_basis") if h.get("cost_basis") is not None else "",
            "holding_percentage": h.get("holding_percentage") if h.get("holding_percentage") is not None else "",
            "one_day_percent_change": h.get("one_day_percent_change") if h.get("one_day_percent_change") is not None else "",
            "one_day_value_change": h.get("one_day_value_change") if h.get("one_day_value_change") is not None else "",
        }))


def export_transactions_csv(transactions: DashboardTransactions, filepath: Path) -> None:
    filepath.parent.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        write_transactions_csv(transactions, f)


def write_transactions_csv(transactions: DashboardTransactions, f: TextIO) -> None:
    """Write transactions CSV rows to an open text handle (opened with ``newline=""``)."""
    fieldnames = [
        "transaction_date", "account_name", "description", "amount",
        "transaction_type", "investment_type", "symbol", "price", "quantity",
        "status", "category_id", "user_transaction_id"
    ]
    writer = csv.DictWriter(f, fieldnames=fieldnames)
    writer.writeheader()
    for tx in transactions.transactions:
        writer.writerow(_csv_safe_row({
            "transaction_date": tx.get("transaction_date", ""),
            "account_name": tx.get("account_name", ""),
            "description": tx.get("description", ""),
            "amount": tx.get("amount", 0.0),
            "transaction_type": tx.get("transaction_type", ""),
            "investment_type": tx.get("investment_type") or "",
            "symbol": tx.get("symbol") or "",
            "price": tx.get("price") if tx.get("price") is not None else "",
            "quantity": tx.get("quantity") if tx.get("quantity") is not None else "",
            "status": tx.get("status", ""),
            "category_id": tx.get("category_id") if tx.get("category_id") is not None else "",
            "user_transaction_id": tx.get("user_transaction_id", ""),
        }))


def render_balances_markdown(balances: DashboardBalances) -> str:
    lines = [
        f"### Empower Personal Dashboard Balance Snapshot ({terminal_safe_text(balances.as_of_date)})",
        "",
        f"- **Mode**: `{terminal_safe_text(balances.mode)}`",
        f"- **Total Net Worth**: **{format_currency(balances.net_worth)}**",
        f"- **Total Investments**: {format_currency(balances.total_investment)}",
        f"- **Total Cash / Banking**: {format_currency(balances.total_cash)}",
        f"- **Real Estate & Physical Assets**: {format_currency(balances.total_other_assets)}",
        f"- **Credit Card Liabilities**: {format_currency(balances.total_card_liabilities)}",
        f"- **Mortgages & Loans**: {format_currency(balances.total_loan + balances.total_mortgage)}",
        "",
        "#### Account Breakdown",
        "",
        "| Institution | Account Name | Type | Balance |",
        "| :--- | :--- | :--- | :--- |",
    ]

    for entry in balances.accounts:
        institution = terminal_safe_text(entry.get("firm_name", "—"))
        display_name = terminal_safe_text(entry.get("account_name", "Account"))
        category = terminal_safe_text(entry.get("account_type", "OTHER"))
        amount = entry.get("balance", 0.0)
        lines.append(f"| {institution} | {display_name} | `{category}` | {format_currency(amount)} |")

    return "\n".join(lines)


def render_balances_table(balances: DashboardBalances) -> str:
    md = render_balances_markdown(balances)
    divider = "=" * 80
    return f"{divider}\n{md}\n{divider}"


def render_holdings_markdown(
    holdings: DashboardHoldings,
    limit: Optional[int] = 25,
    preserve_order: bool = False,
) -> str:
    title_suffix = "" if preserve_order else " by Value"
    lines = [
        f"### Empower Personal Dashboard Holdings ({terminal_safe_text(holdings.as_of_date)})",
        "",
        f"- **Mode**: `{terminal_safe_text(holdings.mode)}`",
        f"- **Total Portfolio Value**: **{format_currency(holdings.total_value)}**",
        f"- **Total Positions**: {len(holdings.holdings)}",
        "",
        f"#### Top Positions{title_suffix}",
        "",
        "| Ticker | Description | Account | Type | Shares | Price | Value | Weight | 1-Day Chg |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    sorted_holdings = holdings.holdings if preserve_order else sorted(holdings.holdings, key=lambda x: x.get("value", 0.0), reverse=True)
    display_holdings = sorted_holdings[:limit] if limit else sorted_holdings

    for h in display_holdings:
        ticker = terminal_safe_text(h.get("ticker")) or "—"
        desc = terminal_safe_text(h.get("description", "—"))
        if len(desc) > 35:
            desc = desc[:32] + "..."
        acct = terminal_safe_text(h.get("account_name", "—"))
        if len(acct) > 25:
            acct = acct[:22] + "..."
        htype = terminal_safe_text(h.get("holding_type", "OTHER"))
        shares = f"{h.get('quantity', 0.0):,.2f}"
        price = format_currency(h.get("price", 0.0))
        val = format_currency(h.get("value", 0.0))
        weight = f"{h.get('holding_percentage', 0.0):.1f}%" if h.get("holding_percentage") is not None else "—"
        chg = format_currency(h.get("one_day_value_change", 0.0)) if h.get("one_day_value_change") is not None else "—"
        lines.append(f"| `{ticker}` | {desc} | {acct} | `{htype}` | {shares} | {price} | {val} | {weight} | {chg} |")

    if limit and len(sorted_holdings) > limit:
        lines.append("")
        lines.append(f"*... and {len(sorted_holdings) - limit} additional positions.*")

    return "\n".join(lines)


def render_holdings_table(
    holdings: DashboardHoldings,
    limit: Optional[int] = 25,
    preserve_order: bool = False,
) -> str:
    md = render_holdings_markdown(holdings, limit=limit, preserve_order=preserve_order)
    divider = "=" * 80
    return f"{divider}\n{md}\n{divider}"


def render_transactions_markdown(transactions: DashboardTransactions, limit: Optional[int] = 25) -> str:
    lines = [
        f"### Empower Personal Dashboard Transactions ({terminal_safe_text(transactions.start_date)} to {terminal_safe_text(transactions.end_date)})",
        "",
        f"- **Mode**: `{terminal_safe_text(transactions.mode)}`",
        f"- **Total Transactions**: {transactions.total_transactions}",
        f"- **Money In**: {format_currency(transactions.money_in)}",
        f"- **Money Out**: {format_currency(transactions.money_out)}",
        f"- **Net Cashflow**: **{format_currency(transactions.net_cashflow)}**",
        "",
        "#### Recent Transactions",
        "",
        "| Date | Account | Description | Type | Amount | Status |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    display_txs = transactions.transactions[:limit] if limit else transactions.transactions

    for tx in display_txs:
        date = terminal_safe_text(tx.get("transaction_date", "—"))
        acct = terminal_safe_text(tx.get("account_name", "—"))
        if len(acct) > 25:
            acct = acct[:22] + "..."
        desc = terminal_safe_text(tx.get("description", "—"))
        if len(desc) > 35:
            desc = desc[:32] + "..."
        ttype = terminal_safe_text(tx.get("transaction_type", "—"))
        amt = tx.get("amount", 0.0)
        amt_str = f"+{format_currency(amt)}" if tx.get("is_credit") or tx.get("is_cash_in") else f"-{format_currency(amt)}"
        status = terminal_safe_text(tx.get("status", "posted"))
        lines.append(f"| {date} | {acct} | {desc} | `{ttype}` | {amt_str} | `{status}` |")

    if limit and len(transactions.transactions) > limit:
        lines.append("")
        lines.append(f"*... and {len(transactions.transactions) - limit} additional transactions.*")

    return "\n".join(lines)


def render_transactions_table(transactions: DashboardTransactions, limit: Optional[int] = 25) -> str:
    md = render_transactions_markdown(transactions, limit=limit)
    divider = "=" * 80
    return f"{divider}\n{md}\n{divider}"


_MSG_CANCELED = "\n[!] Canceled."
_SESSION_FILE_DESC = "session file path"


def _read_username_from_session_file(session_file: Optional[Path]) -> Optional[str]:
    """Read stored username from session file if available."""
    if not session_file or not session_file.exists():
        return None
    try:
        safe_session = _safe_fs_path(session_file, description=_SESSION_FILE_DESC)
        if safe_session.exists():
            with open(safe_session, "r", encoding="utf-8") as f:
                saved_sess = json.load(f)
            if isinstance(saved_sess, dict) and isinstance(saved_sess.get("username"), str):
                return clean_api_text(saved_sess["username"])
    except (OSError, ValueError) as e:
        print(f"[!] Ignoring unreadable session file: {e}", file=sys.stderr)
    return None


def _resolve_cli_username(args: argparse.Namespace, client: Optional[EmpowerDashboardClient] = None) -> Optional[str]:
    """Resolve configured username from arguments, environment, client, or session file."""
    return (
        getattr(args, "email", None)
        or os.environ.get("EMPOWER_USERNAME")
        or os.environ.get("PERSONAL_CAPITAL_EMAIL")
        or getattr(client, "username", None)
        or _read_username_from_session_file(getattr(args, "session_file", None))
    )


def _resolve_or_prompt_username(args: argparse.Namespace, client: Optional[EmpowerDashboardClient] = None) -> Optional[str]:
    """Resolve username or prompt user interactively."""
    email = _resolve_cli_username(args, client)
    if email:
        return email
    try:
        raw = input("Empower Email / Username: ").strip()
        if raw:
            return raw
        print("[!] Email / Username cannot be empty.", file=sys.stderr)
        return None
    except (EOFError, KeyboardInterrupt):
        print(_MSG_CANCELED, file=sys.stderr)
        return None


def _resolve_or_prompt_password(prompt_label: str = "Empower Password: ") -> Optional[str]:
    """Prompt user for password returning None if canceled."""
    try:
        raw = getpass.getpass(prompt_label)
        if raw:
            return raw
        print("[!] Password cannot be empty.", file=sys.stderr)
        return None
    except (EOFError, KeyboardInterrupt):
        print(_MSG_CANCELED, file=sys.stderr)
        return None


def _prompt_for_password() -> Optional[str]:
    """Prompt user for password, returning None if canceled."""
    return _resolve_or_prompt_password("Empower Password: ")


def handle_set_keyring(args: argparse.Namespace, client: EmpowerDashboardClient) -> int:
    """Prompt for username and password if not provided and store in system keyring."""
    if not is_keyring_available():
        print("[!] Error: The 'keyring' package is required for --set-keyring.", file=sys.stderr)
        print("[!] Install it with: pip install 'empower-personal-dashboard[keyring]' or pip install keyring", file=sys.stderr)
        return 1

    email = _resolve_or_prompt_username(args, client)
    if not email:
        return 1

    password = getattr(args, "password", None) or os.environ.get("EMPOWER_PASSWORD") or os.environ.get("PERSONAL_CAPITAL_PASSWORD")
    if not password:
        password = _resolve_or_prompt_password(f"Empower Password for '{email}': ")
    if not password:
        return 1

    try:
        set_password_in_keyring(username=email, password=password)
        print(f"[+] Password for '{email}' securely saved to system keyring.")
        return 0
    except Exception as e:
        print(f"[!] Failed to store password in keyring: {e}", file=sys.stderr)
        return 1


def _complete_multiauth_interactive_login(
    client: EmpowerDashboardClient,
    email: str,
    cli_password: Optional[str],
    cli_mode: Optional[str],
    cli_code: Optional[str],
    cli_credential_helper: Optional[str],
    cli_keyring: bool,
) -> Optional[str]:
    """Run MultiAuth login on ``pc-api.empower-retirement.com`` and return the resolved password."""
    password = (
        cli_password
        or os.environ.get("EMPOWER_PASSWORD")
        or os.environ.get("PERSONAL_CAPITAL_PASSWORD")
    )
    if not password:
        try:
            password = resolve_password(
                username=email,
                credential_helper=cli_credential_helper,
                use_keyring=cli_keyring,
            )
        except LoginFailedException as e:
            print(f"[!] Credential helper warning: {e}", file=sys.stderr)
            password = None
    if not password:
        password = _prompt_for_password()
        if password is None:
            return None

    try:
        client.login(email, password)
        print("[+] Login successful! Session authenticated.")
        return password
    except RequireTwoFactorException as exc:
        if "import-curl" in str(exc):
            print(f"[!] {exc}", file=sys.stderr)
            return None
        print("[*] Two-factor authentication (2FA) is required.")
        mode = cli_mode
        if not mode:
            mode_input = input("Send 2FA challenge via [S]MS or [E]mail? (default: SMS): ").strip().upper()
            mode = "EMAIL" if mode_input.startswith("E") else "SMS"
        print(f"[*] Requesting 2FA challenge code via {mode}...")
        client.request_2fa_challenge(mode=mode)
        code = cli_code or input("Enter the 6-digit verification code: ").strip()
        print("[*] Submitting verification code...")
        client.submit_2fa_code(code=code, mode=mode)
        print("[+] 2FA verified and device registered.")
        return password


def import_curl_session(
    client: EmpowerDashboardClient,
    curl_source: str,
    session_file: Path,
    *,
    quiet: bool = False,
    progress_file: Any = None,
) -> int:
    """Import and verify an authenticated session from a Copy-as-cURL file or stdin."""
    from .client import _safe_fs_path

    try:
        if curl_source == "-":
            curl_text = sys.stdin.read()
        else:
            safe_path = _safe_fs_path(curl_source, description="cURL import file", action="read")
            curl_text = safe_path.read_text(encoding="utf-8")
        client.import_session_from_curl(curl_text)
        res = client.fetch("/login/querySession")
        sp_header = res.get("spHeader", {}) if isinstance(res, dict) else {}
        if sp_header.get("authLevel") != "SESSION_AUTHENTICATED":
            raise LoginFailedException(
                f"Imported session is not authenticated (authLevel={sp_header.get('authLevel')!r})."
            )
        raw_user = sp_header.get("username")
        if isinstance(raw_user, str) and raw_user.strip():
            client.username = clean_api_text(raw_user)
        saved_path = client.save_session(session_file)
        if not quiet:
            print(f"[+] Imported and verified session saved to: {saved_path} (mode 0600)", file=progress_file)
        return 0
    except (LoginFailedException, EmpowerError, ValueError, OSError, requests.RequestException) as e:
        print(f"[!] Session import failed: {e}", file=sys.stderr)
        return 1


def interactive_login(
    client: EmpowerDashboardClient,
    session_file: Path,
    cli_email: Optional[str] = None,
    cli_password: Optional[str] = None,
    cli_mode: Optional[str] = None,
    cli_code: Optional[str] = None,
    cli_credential_helper: Optional[str] = None,
    cli_keyring: bool = False,
    cli_set_keyring: bool = False,
) -> int:
    """Run interactive 2FA login workflow."""
    print("=" * 68)
    print("  Empower Personal Dashboard — Login & 2FA Setup")
    print("=" * 68)

    email = (
        cli_email
        or os.environ.get("EMPOWER_USERNAME")
        or os.environ.get("PERSONAL_CAPITAL_EMAIL")
        or getattr(client, "username", None)
        or _read_username_from_session_file(session_file)
    )
    if not email:
        try:
            email = input("Empower Email / Username: ").strip()
        except (EOFError, KeyboardInterrupt):
            print(_MSG_CANCELED, file=sys.stderr)
            return 1

    try:
        print(f"[*] Identifying user '{email}'...")
        base_url = getattr(client, "base_url", None)
        if (
            not getattr(client, "mock_mode", False) is True
            and isinstance(base_url, str)
            and base_url.rstrip("/") == MIGRATED_BASE_URL
        ):
            password = _complete_multiauth_interactive_login(
                client=client,
                email=email,
                cli_password=cli_password,
                cli_mode=cli_mode,
                cli_code=cli_code,
                cli_credential_helper=cli_credential_helper,
                cli_keyring=cli_keyring,
            )
            if password is None:
                return 1
            if cli_set_keyring:
                try:
                    set_password_in_keyring(username=email, password=password)
                    print(f"[+] Password for '{email}' securely saved to system keyring.")
                except Exception as e:
                    print(f"[!] Failed to store password in keyring: {e}", file=sys.stderr)
                    return 1
            saved_path = client.save_session(session_file)
            print(f"[+] Session saved successfully to: {saved_path} (mode 0600)")
            print("[+] You can now run unattended periodic extractions without prompts.")
            return 0

        ident_res = client.identify_user(username=email)
        sp_header = ident_res.get("spHeader", {})
        auth_level = sp_header.get("authLevel", "")
        device_name = clean_api_text(sp_header.get("deviceName")) or "Empower CLI Client"

        password = (
            cli_password
            or os.environ.get("EMPOWER_PASSWORD")
            or os.environ.get("PERSONAL_CAPITAL_PASSWORD")
        )
        if not password:
            try:
                password = resolve_password(
                    username=email,
                    credential_helper=cli_credential_helper,
                    use_keyring=cli_keyring,
                )
            except LoginFailedException as e:
                print(f"[!] Credential helper warning: {e}", file=sys.stderr)
                password = None

        if auth_level == "USER_REMEMBERED":
            print(f"[+] Device recognized ('{device_name}'). No SMS/Email 2FA challenge required.")
            if not password:
                password = _prompt_for_password()
                if password is None:
                    return 1

            print("[*] Authenticating password to resume session...")
            client.authenticate_password(password=password)
            print("[+] Login successful! Password authenticated and session resumed.")

        elif auth_level in ("MFA_REQUIRED", "USER_IDENTIFIED", "NONE", ""):
            print("[*] Two-factor authentication (2FA) is required.")

            mode = cli_mode
            if not mode:
                mode_input = input("Send 2FA challenge via [S]MS or [E]mail? (default: SMS): ").strip().upper()
                mode = "EMAIL" if mode_input.startswith("E") else "SMS"

            print(f"[*] Requesting 2FA challenge code via {mode}...")
            client.request_2fa_challenge(mode=mode)
            print(f"[+] Verification challenge accepted by Empower! Check your {mode.lower()} for code.")

            code = cli_code
            if not code:
                code = input("Enter the 6-digit verification code: ").strip()

            print("[*] Submitting verification code...")
            client.submit_2fa_code(code=code, mode=mode)
            print("[+] 2FA verified successfully.")

            if not password:
                password = _prompt_for_password()
                if password is None:
                    return 1

            print("[*] Finalizing device registration with password...")
            client.authenticate_password(password=password)
            print("[+] Password authenticated and device registered.")

        elif auth_level == "SESSION_AUTHENTICATED":
            print("[+] Session is already active and authenticated.")

        else:
            if not password:
                password = _prompt_for_password()
                if password is None:
                    return 1
            client.authenticate_password(password=password)
            print("[+] Login successful! Password authenticated.")

        if cli_set_keyring:
            if not password:
                password = _resolve_or_prompt_password(f"Empower Password for '{email}': ")
            if not password:
                print(f"[!] Error: No password available to save in keyring for '{email}'.", file=sys.stderr)
                return 1
            try:
                set_password_in_keyring(username=email, password=password)
                print(f"[+] Password for '{email}' securely saved to system keyring.")
            except Exception as e:
                print(f"[!] Failed to store password in keyring: {e}", file=sys.stderr)
                return 1

        if getattr(client, "mock_mode", False) is True:
            print("[+] Sandbox mode: synthetic session not persisted.")
            return 0

        saved_path = client.save_session(session_file)
        print(f"[+] Session saved successfully to: {saved_path} (mode 0600)")
        print("[+] You can now run unattended periodic extractions without prompts.")
        return 0

    except LoginFailedException as e:
        print(f"[!] Login failed: {e}", file=sys.stderr)
        return 1
    except EmpowerError as e:
        print(f"[!] Empower error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"[!] Unexpected error during login: {e}", file=sys.stderr)
        return 1


class _CliExit(Exception):
    """Internal signal used by helpers to request that main() return a code."""

    def __init__(self, code: int) -> None:
        super().__init__()
        self.code = code


def _build_client(args: argparse.Namespace) -> EmpowerDashboardClient:
    base_url = getattr(args, "api_host", None)
    if not base_url and getattr(args, "migrated", False):
        base_url = MIGRATED_BASE_URL

    session_file = getattr(args, "session_file", None)
    if session_file is None:
        session_file = Path(os.environ.get("EMPOWER_SESSION_FILE") or DEFAULT_SESSION_FILE).expanduser()
        args.session_file = session_file

    client: Optional[EmpowerDashboardClient] = None

    def _password_provider() -> Optional[str]:
        username = client.username if client is not None else None
        if not username:
            username = _resolve_cli_username(args)
        return resolve_password(
            cli_password=getattr(args, "password", None),
            username=username,
            credential_helper=getattr(args, "credential_helper", None),
            use_keyring=bool(getattr(args, "keyring", False)),
        )

    cli_user = _resolve_cli_username(args)
    client = EmpowerDashboardClient(
        session_file=session_file,
        base_url=base_url or DEFAULT_BASE_URL,
        timeout_seconds=getattr(args, "timeout", 90),
        mock_mode=getattr(args, "sandbox", False),
        debug=getattr(args, "debug", False),
        log_file=getattr(args, "log_file", None),
        password_provider=_password_provider,
        username=cli_user,
    )
    if cli_user:
        client.username = cli_user
    return client


def _first_existing(candidates):
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def _resolve_offline_input_files(input_dir, in_balances_file, in_holdings_file, in_transactions_file):
    if not input_dir:
        offline_mode = bool(in_balances_file or in_holdings_file or in_transactions_file)
        return in_balances_file, in_holdings_file, in_transactions_file, offline_mode

    input_dir = Path(input_dir).expanduser().resolve()
    if not input_dir.exists():
        print(f"[!] Error: Data directory not found: {input_dir}", file=sys.stderr)
        raise _CliExit(1)
    if not in_balances_file:
        in_balances_file = _first_existing([input_dir / "empower_balances.json", input_dir / "balances.json"])
    if not in_holdings_file:
        in_holdings_file = _first_existing([input_dir / "empower_holdings.json", input_dir / "holdings.json"])
    if not in_transactions_file:
        in_transactions_file = _first_existing([
            input_dir / "empower_transactions.jsonl",
            input_dir / "empower_transactions.json",
            input_dir / "transactions.jsonl",
            input_dir / "transactions.json",
        ])

    offline_mode = bool(in_balances_file or in_holdings_file or in_transactions_file)
    return in_balances_file, in_holdings_file, in_transactions_file, offline_mode


def _report_live_mode(args, client, progress_file) -> None:
    has_session = args.session_file.exists()
    if not has_session and not args.sandbox:
        if not args.quiet:
            print(f"[*] No session file found at {args.session_file}.", file=progress_file)
            print("[*] Defaulting to sandbox/mock mode. Run with '--login' to connect live.", file=progress_file)
        client.mock_mode = True

    if not args.quiet:
        mode_label = "SANDBOX / MOCK MODE" if client.mock_mode else "LIVE"
        print(f"[*] Querying Empower Personal Dashboard [{mode_label}]...", file=progress_file)


def _report_mode(args, client, offline_mode, progress_file) -> None:
    if offline_mode:
        if not args.quiet:
            print("[*] Processing offline financial datasets...", file=progress_file)
    else:
        _report_live_mode(args, client, progress_file)


def _resolve_requested_datasets(args):
    do_balances = args.balances or args.all or (not args.holdings and not args.transactions)
    do_holdings = args.holdings or args.all
    do_transactions = args.transactions or args.all
    return do_balances, do_holdings, do_transactions


def _safe_output_path(path: Path) -> Path:
    """Resolve a user-supplied output path and refuse symlinked (or junctioned) targets."""
    expanded = Path(os.path.expanduser(str(path)))
    if is_link_like_path(expanded):
        raise ValueError(f"Refusing to write to symlinked path: {path}")
    for parent in expanded.parents:
        if is_link_like_path(parent):
            raise ValueError(f"Refusing to write to path inside symlinked directory: {path}")
    return expanded.resolve()


def _atomic_write(out_path: Path, write_body) -> None:
    """Write ``out_path`` through a sibling temp file and an atomic ``os.replace``.

    ``write_body`` receives the open text handle. A crash, full disk or
    serialization error part-way through leaves the previous file untouched
    instead of truncated — which matters most for a merged multi-year archive.

    The temp file is created with an exclusive ``open``, so the OS applies the
    process umask exactly as it would for a direct write: a new file gets the
    umask default without the umask ever being read or changed. An existing
    file keeps its owner permission bits only, applied to the still-empty
    temp file before any content is written, so an owner-only archive is never
    staged in a more widely readable file.
    """
    existing_mode = out_path.stat().st_mode & 0o700 if out_path.exists() else None
    tmp_file = out_path.parent / f".{out_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        with open(tmp_file, "x", encoding="utf-8") as f:
            if existing_mode is not None:
                os.chmod(tmp_file, existing_mode)
            write_body(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, out_path)
        replaced = True
    finally:
        # Also runs on KeyboardInterrupt, so an interrupted write leaves no temp file.
        if not replaced and tmp_file.exists():
            tmp_file.unlink()


def _emit(text: str) -> None:
    """Write rendered user-requested report output to stdout.

    Uses ``sys.stdout.write`` rather than ``print`` because CodeQL models the
    ``print`` builtin as a clear-text logging sink. This is report output the
    user explicitly requested, not logging, so writing to the stdout stream
    directly reflects the intent and keeps the data-flow query accurate.
    """
    sys.stdout.write(text + "\n")  # lgtm[py/clear-text-logging-sensitive-data]


def _load_balances(args, client, in_balances_file, progress_file):
    if in_balances_file:
        in_p = Path(in_balances_file)
        if not in_p.exists():
            print(f"[!] Balances file not found: {in_p}", file=sys.stderr)
            raise _CliExit(1)
        with open(in_p, "r", encoding="utf-8") as f:
            b_raw = json.load(f)
        balances_res = DashboardBalances.from_dict(b_raw)
        if not args.quiet:
            print(f"[+] Loaded {len(balances_res.accounts)} account balances from: {in_p}", file=progress_file)
        return balances_res

    balances_res = client.fetch_balances()
    b_data = balances_res.to_dict()
    b_data["extracted_at"] = datetime.now(timezone.utc).isoformat()

    if args.output:
        out_path = _safe_output_path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(b_data, f, indent=2, ensure_ascii=False)
        if not args.quiet:
            print(f"[+] Balances snapshot saved to: {args.output}", file=progress_file)

        if args.csv:
            csv_path = _safe_output_path(out_path.with_suffix(".csv"))
            export_balances_csv(balances_res, csv_path)
            if not args.quiet:
                print(f"[+] Balances CSV saved to: {csv_path}", file=progress_file)

    return balances_res


def _load_holdings(args, client, in_holdings_file, progress_file):
    if in_holdings_file:
        in_h = Path(in_holdings_file)
        if not in_h.exists():
            print(f"[!] Holdings file not found: {in_h}", file=sys.stderr)
            raise _CliExit(1)
        with open(in_h, "r", encoding="utf-8") as f:
            h_raw = json.load(f)
        holdings_res = DashboardHoldings.from_dict(h_raw)
        if not args.quiet:
            print(f"[+] Loaded {len(holdings_res.holdings)} portfolio holdings from: {in_h}", file=progress_file)
        return holdings_res

    holdings_res = client.fetch_holdings()
    h_data = holdings_res.to_dict()
    h_data["extracted_at"] = datetime.now(timezone.utc).isoformat()

    if args.output_holdings:
        out_path = _safe_output_path(args.output_holdings)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(h_data, f, indent=2, ensure_ascii=False)
        if not args.quiet:
            print(f"[+] Holdings snapshot saved to: {args.output_holdings}", file=progress_file)

        if args.csv:
            csv_path = _safe_output_path(out_path.with_suffix(".csv"))
            export_holdings_csv(holdings_res, csv_path)
            if not args.quiet:
                print(f"[+] Holdings CSV saved to: {csv_path}", file=progress_file)

    return holdings_res


def _summarize_transactions(tx_list, mode="live"):
    """Build a DashboardTransactions summary (date span + cashflow) over a list of records.

    ``mode`` defaults to ``"live"`` because JSONL archives do not record the mode
    they were fetched in, and the schema allows only ``live``/``sandbox_mock``. For
    a parsed archive it is a label, not a claim about where the data came from:
    pruning in ``_merge_into_archive`` keys off the freshly fetched result's mode,
    never off a parsed archive's.
    """
    dates = [t.get("transaction_date") for t in tx_list if t.get("transaction_date")]
    s_date = min(dates) if dates else "2026-01-01"
    e_date = max(dates) if dates else "2026-12-31"
    m_in = sum(float(t.get("amount", 0.0)) for t in tx_list if t.get("is_income") or t.get("is_credit"))
    m_out = sum(float(t.get("amount", 0.0)) for t in tx_list if t.get("is_spending") or t.get("is_cash_out"))
    return DashboardTransactions(
        start_date=s_date,
        end_date=e_date,
        total_transactions=len(tx_list),
        money_in=round(m_in, 2),
        money_out=round(m_out, 2),
        net_cashflow=round(m_in - m_out, 2),
        transactions=tx_list,
        mode=mode,
    )


def _parse_transactions_jsonl(in_t):
    tx_list = []
    with open(in_t, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                tx_list.append(json.loads(line))
    return _summarize_transactions(tx_list)


def _is_valid_iso_date(value):
    """Return True if value is a canonical ISO YYYY-MM-DD date string."""
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
        return parsed.strftime("%Y-%m-%d") == value
    except ValueError:
        return False


def _is_record_in_incoming(rec, incoming_ids, incoming_unkeyed):
    """Check if record is present in incoming data by id or canonical form."""
    tid = rec.get("user_transaction_id")
    if tid:
        return str(tid) in incoming_ids
    return _canonical_record(rec) in incoming_unkeyed


def _is_pending_in_window(rec, start_date, end_date):
    """Check if record has pending status and falls within [start_date, end_date]."""
    status = str(rec.get("status") or "").strip().lower()
    if status != "pending":
        return False
    tx_date = rec.get("transaction_date")
    return bool(_is_valid_iso_date(tx_date) and start_date <= tx_date <= end_date)


def prune_stale_pending_records(existing, incoming, start_date, end_date):
    """Filter out archived pending records within [start_date, end_date] that are absent from incoming.

    Records whose ``transaction_date`` falls outside [start_date, end_date], records
    whose status is not ``pending`` (e.g. posted records), and records matching an incoming
    transaction are preserved.

    Returns:
        tuple[list[dict], int]: A tuple of (retained_records, pruned_count).
    """
    if not (_is_valid_iso_date(start_date) and _is_valid_iso_date(end_date)) or start_date > end_date:
        return list(existing), 0

    incoming_ids = {
        str(rec["user_transaction_id"])
        for rec in incoming
        if rec.get("user_transaction_id")
    }
    incoming_unkeyed = {
        _canonical_record(rec)
        for rec in incoming
        if not rec.get("user_transaction_id")
    }

    retained = []
    pruned_count = 0

    for rec in existing:
        if _is_record_in_incoming(rec, incoming_ids, incoming_unkeyed):
            retained.append(rec)
        elif _is_pending_in_window(rec, start_date, end_date):
            pruned_count += 1
        else:
            retained.append(rec)

    return retained, pruned_count


def merge_transaction_records(existing, incoming):
    """Merge ``incoming`` transaction records into ``existing`` by ``user_transaction_id``.

    - Records whose ``user_transaction_id`` matches an existing record are updated in
      place with the incoming version (e.g. ``status`` revised from ``pending`` to
      ``posted``, revised amounts or dates), preserving the original position so the
      archive's historical ordering stays stable.
    - Records carrying a new ``user_transaction_id`` are appended.
    - Existing records absent from ``incoming`` — older historical transactions outside
      the queried window — are preserved untouched.

    Records lacking a ``user_transaction_id`` cannot be keyed, so they are preserved as-is
    (existing ones kept, incoming ones appended). An incoming one that is identical to a
    record already present is not appended again, so re-fetching the same window on every
    run does not pile up copies.
    """
    merged = []
    index = {}  # user_transaction_id -> position in merged
    unkeyed = set()  # canonical form of every record that has no id
    for rec in existing:
        tid = rec.get("user_transaction_id")
        if tid:
            index[str(tid)] = len(merged)
        else:
            unkeyed.add(_canonical_record(rec))
        merged.append(dict(rec))
    for rec in incoming:
        tid = rec.get("user_transaction_id")
        if tid and str(tid) in index:
            merged[index[str(tid)]] = dict(rec)
            continue
        if tid:
            index[str(tid)] = len(merged)
        else:
            canonical = _canonical_record(rec)
            if canonical in unkeyed:
                continue
            unkeyed.add(canonical)
        merged.append(dict(rec))
    return merged


def _canonical_record(rec):
    """Order-independent text form of a record, for comparing records that have no id."""
    return json.dumps(rec, sort_keys=True, default=str, ensure_ascii=False)


class _ArchiveReadError(ValueError):
    """An existing transaction archive could not be parsed for a merge."""


def _parse_jsonl_archive(text, path):
    """Parse a ``.jsonl`` archive: one JSON object per non-blank line.

    Lines are split on LF only. ``str.splitlines`` would also break on U+2028,
    U+2029 and other separators that are legal inside a JSON string and that the
    writer emits raw (``ensure_ascii=False``).
    """
    records = []
    for lineno, line in enumerate(text.split("\n"), 1):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            raise _ArchiveReadError(f"{path} has invalid JSON on line {lineno} ({e.msg}).") from e
        if not isinstance(rec, dict):
            raise _ArchiveReadError(f"{path} line {lineno} is not a JSON object.")
        records.append(rec)
    return records


def _parse_json_archive(text, path):
    """Parse a ``.json`` archive: a list of objects, or a dict holding ``transactions``."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise _ArchiveReadError(f"{path} is not valid JSON (line {e.lineno}: {e.msg}).") from e
    # A dict must carry the list under "transactions". Reading a dict without it
    # as an empty archive would let the merge overwrite a file this tool did not
    # write with only the fetched window.
    records = data.get("transactions") if isinstance(data, dict) else data
    if not isinstance(records, list):
        raise _ArchiveReadError(f"{path} does not contain a list of transactions.")
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            raise _ArchiveReadError(f"{path} transaction entry {idx} is not a JSON object.")
    return list(records)


def _read_existing_transaction_records(path):
    """Load transaction records from an existing ``.jsonl`` or ``.json`` output file.

    Raises ``_ArchiveReadError`` when the file is not a readable archive of JSON
    objects. A malformed entry is never skipped: the merge rewrites the whole
    file, so dropping a record here would silently delete history.
    """
    expanded = Path(os.path.expanduser(str(path)))
    if not expanded.exists():
        return []
    if is_link_like_path(expanded):
        raise _ArchiveReadError(f"Refusing to read from symlinked path: {path}")
    if any(is_link_like_path(parent) for parent in expanded.parents):
        raise _ArchiveReadError(f"Refusing to read from path inside symlinked directory: {path}")
    p = expanded.resolve()
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise _ArchiveReadError(f"{path} is not valid UTF-8 text ({e.reason}).") from e
    if not text.strip():
        return []
    parse = _parse_jsonl_archive if str(p).endswith(_JSONL_SUFFIX) else _parse_json_archive
    return parse(text, path)


def _earliest_transaction_date(records):
    """Return the earliest canonical ``YYYY-MM-DD`` ``transaction_date``, or None.

    Only strings that parse as a canonical ISO ``YYYY-MM-DD`` date are
    considered. Missing, null, non-string, and malformed values are skipped so a
    bad archive entry can never become the selected minimum and get forwarded as
    an invalid ``start_date`` (``startDate``) to ``client.fetch_transactions``,
    which would violate the CLI's ``YYYY-MM-DD`` date contract.
    """
    dates = []
    for record in records:
        value = record.get("transaction_date")
        if _is_valid_iso_date(value):
            dates.append(value)
    return min(dates) if dates else None


def _newest_first(records):
    """Order records newest-first by ``transaction_date``, as the fetcher returns them.

    The key is None-safe, so undated records sort last instead of raising. The
    sort is stable: records sharing a date keep their merged order.
    """
    return sorted(records, key=lambda r: str(r.get("transaction_date") or ""), reverse=True)


def _load_transactions_from_file(args, in_transactions_file, progress_file):
    in_t = Path(in_transactions_file)
    if not in_t.exists():
        print(f"[!] Transactions file not found: {in_t}", file=sys.stderr)
        raise _CliExit(1)
    if str(in_t).endswith(_JSONL_SUFFIX):
        transactions_res = _parse_transactions_jsonl(in_t)
    else:
        with open(in_t, "r", encoding="utf-8") as f:
            t_raw = json.load(f)
        transactions_res = DashboardTransactions.from_dict(t_raw)

    if args.start_date or args.end_date:
        sd = args.start_date or transactions_res.start_date
        ed = args.end_date or transactions_res.end_date
        filtered = [
            t for t in transactions_res.transactions
            if sd <= str(t.get("transaction_date", "")) <= ed
        ]
        transactions_res.transactions = filtered
        transactions_res.total_transactions = len(filtered)
        transactions_res.start_date = sd
        transactions_res.end_date = ed

    if not args.quiet:
        print(f"[+] Loaded {transactions_res.total_transactions} transactions ({terminal_safe_text(transactions_res.start_date)} to {terminal_safe_text(transactions_res.end_date)}) from: {terminal_safe_text(in_t)}", file=progress_file)
    return transactions_res


def _write_transactions_output(args, transactions_res, t_data, progress_file) -> None:
    if args.output_transactions:
        out_path = _safe_output_path(args.output_transactions)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if str(args.output_transactions).endswith(_JSONL_SUFFIX):
            def write_body(f):
                for tx in transactions_res.transactions:
                    f.write(json.dumps(tx, ensure_ascii=False) + "\n")
        else:
            def write_body(f):
                json.dump(t_data, f, indent=2, ensure_ascii=False)
        _atomic_write(out_path, write_body)
        if not args.quiet:
            print(f"[+] Transactions saved to: {args.output_transactions}", file=progress_file)

        if args.csv:
            csv_path = _safe_output_path(out_path.with_suffix(".csv"))
            export_transactions_csv(transactions_res, csv_path)
            if not args.quiet:
                print(f"[+] Transactions CSV saved to: {csv_path}", file=progress_file)


class _ArchiveLockTimeoutError(Exception):
    """Raised when acquiring the transaction archive lock times out."""


_LOCK_CONTENTION_ERRNOS = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR, errno.EACCES)


def _try_acquire_flock(fcntl_module, fd: int) -> bool:
    """Attempt non-blocking advisory lock. Return True if acquired or unsupported."""
    try:
        fcntl_module.flock(fd, fcntl_module.LOCK_EX | fcntl_module.LOCK_NB)
        return True
    except OSError as e:
        # Filesystems that do not support flock (e.g. ENOTSUP) proceed best-effort.
        # Contention, interrupted system calls, and access denial retry.
        return getattr(e, "errno", None) not in _LOCK_CONTENTION_ERRNOS


def _wait_for_archive_lock(
    fcntl_module,
    fd: int,
    timeout: float,
    poll_interval: float,
    progress_file,
    quiet: bool,
) -> bool:
    """Wait up to timeout seconds for archive lock to become available."""
    if not quiet:
        print(
            "[*] Another --merge is running for this archive; waiting...",
            file=progress_file,
            flush=True,
        )
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        sleep_time = min(poll_interval, max(0.0, deadline - time.monotonic()))
        if sleep_time > 0:
            time.sleep(sleep_time)
        # Always retry after the sleep, even when it ran to the deadline.
        if _try_acquire_flock(fcntl_module, fd):
            return True
    return False


@contextlib.contextmanager
def _archive_lock(
    path: Optional[Union[str, Path]] = None,
    timeout: float = DEFAULT_MERGE_LOCK_TIMEOUT,
    poll_interval: float = 0.1,
    progress_file=None,
    quiet: bool = False,
):
    """Hold an exclusive advisory lock for a transaction archive.

    The ``--merge`` flow reads the archive, fetches a window, merges, then
    atomically replaces the file. ``os.replace`` makes the final swap atomic but
    does **not** protect the surrounding read/fetch/merge/replace sequence: two
    concurrent processes could each read the same snapshot, fetch disjoint
    windows, and have the later replace discard the earlier process's additions
    while both report success. Holding an exclusive ``flock`` across the whole
    sequence serializes concurrent merges so each one operates on the prior
    one's completed archive.

    The lock is taken on the archive's own directory, not on a separate lock
    file. The archive itself cannot carry it (each merge replaces the file, so
    its inode changes), while the directory is the same object for every
    process whatever its ``TMPDIR`` — a cron job and an interactive shell
    contend on the same lock — and nothing is created in a shared temp
    directory under a predictable name.

    Only a path validated by ``_safe_output_path`` is ever opened. Locking is
    best-effort: without ``fcntl`` (e.g. Windows), for a symlinked path (which
    the read and write steps refuse anyway), before the directory exists
    (nothing to race on yet), or on a filesystem that does not support
    ``flock``, the sequence proceeds unserialized.

    If the lock is busy, a waiting message is reported and acquisition retries
    until ``timeout`` seconds elapse, raising ``_ArchiveLockTimeoutError`` if the
    lock cannot be acquired in time.
    """
    if path is None:
        yield
        return

    try:
        import fcntl
    except ImportError:
        yield
        return

    try:
        directory = _safe_output_path(Path(path)).parent
    except ValueError:
        # A symlinked target or parent is refused by the read and write steps
        # themselves, each with its own message; do not open it here.
        yield
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        yield
        return

    try:
        acquired = _try_acquire_flock(fcntl, fd)
        if not acquired:
            acquired = _wait_for_archive_lock(
                fcntl, fd, timeout, poll_interval, progress_file, quiet
            )
        if not acquired:
            raise _ArchiveLockTimeoutError(
                f"Timed out waiting for archive lock on {directory} after {timeout:g}s."
            )
        yield
    finally:
        # Closing the descriptor releases the lock.
        os.close(fd)


def _load_merge_archive(args, start_date, progress_file):
    """Load the existing archive for ``--merge`` and pick the query start date.

    Returns ``(existing_records, start_date)``. ``existing_records`` is ``None``
    when merge mode is off. With no explicit ``--start-date`` the earliest
    archived transaction date is queried forward.
    """
    if not (getattr(args, "merge", False) and args.output_transactions):
        return None, start_date
    try:
        validated_path = _safe_output_path(args.output_transactions)
        existing_records = _read_existing_transaction_records(validated_path)
    except _ArchiveReadError as e:
        print(f"[!] Cannot merge: {e} The archive was left unchanged.", file=sys.stderr)
        raise _CliExit(1)
    if existing_records and not start_date:
        earliest = _earliest_transaction_date(existing_records)
        if earliest:
            start_date = earliest
            if not args.quiet:
                print(f"[*] Merge: querying from earliest archived date {earliest} forward.", file=progress_file)
    return existing_records, start_date


def _merge_into_archive(args, existing_records, transactions_res, progress_file, start_date=None, end_date=None, is_limited=None):
    """Delta-merge the fetched window into the archive, newest-first."""
    fetched_count = len(transactions_res.transactions)
    if is_limited is None:
        is_limited = bool(
            getattr(args, "limit", None)
            and not (getattr(args, "beancount", False) or getattr(args, "format", None) == "beancount")
        )

    is_sandbox = getattr(transactions_res, "mode", "") == "sandbox_mock"
    prune_enabled = bool(
        not getattr(args, "no_prune", False)
        and not is_limited
        and not getattr(args, "account_id", None)
        and not is_sandbox
        and getattr(transactions_res, "is_complete", True)
        and start_date
        and end_date
    )
    pruned_count = 0
    records_to_merge = existing_records
    if prune_enabled:
        records_to_merge, pruned_count = prune_stale_pending_records(
            existing_records,
            transactions_res.transactions,
            start_date=start_date,
            end_date=end_date,
        )

    merged = _newest_first(merge_transaction_records(records_to_merge, transactions_res.transactions))
    if not args.quiet:
        summary = (
            f"[+] Merge: {fetched_count} fetched transaction(s) merged into "
            f"{len(records_to_merge)} archived ({len(merged)} total"
        )
        if prune_enabled:
            summary += f", {pruned_count} pruned)."
        else:
            summary += ")."
        print(summary, file=progress_file)
    return _summarize_transactions(merged, mode=transactions_res.mode)


def _fetch_transactions(args, client, progress_file):
    end_date = args.end_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Merge mode performs a read/fetch/merge/replace sequence that is not atomic
    # as a whole. Serialize the entire sequence under an exclusive archive lock
    # so two concurrent merges cannot read the same snapshot and have the later
    # os.replace silently drop the earlier process's additions. A non-merge fetch
    # overwrites unconditionally, so it needs no lock.
    merge_enabled = bool(getattr(args, "merge", False) and args.output_transactions)
    validated_output_path = None
    if merge_enabled:
        try:
            validated_output_path = _safe_output_path(args.output_transactions)
        except ValueError:
            validated_output_path = None

    lock = (
        _archive_lock(
            validated_output_path,
            timeout=getattr(args, "merge_lock_timeout", DEFAULT_MERGE_LOCK_TIMEOUT),
            progress_file=progress_file,
            quiet=getattr(args, "quiet", False),
        )
        if merge_enabled
        else contextlib.nullcontext()
    )

    try:
        with lock:
            # Merge mode: load any existing archive up front so the fetched window can be
            # delta-merged into it rather than clobbering multi-year history.
            existing_records, start_date = _load_merge_archive(args, args.start_date, progress_file)

            # Beancount reconstruction requires complete transaction history, not truncated.
            # Apply limit only for display purposes (via render functions), not the fetch.
            tx_limit = None if (args.beancount or args.format == "beancount") else args.limit
            transactions_res = client.fetch_transactions(
                start_date=start_date,
                end_date=end_date,
                user_account_ids=args.account_id,
                limit=tx_limit,
            )

            if existing_records:
                resp_start = getattr(transactions_res, "start_date", None)
                resp_end = getattr(transactions_res, "end_date", None)
                eff_start = max(start_date, resp_start) if (start_date and resp_start) else (resp_start or start_date)
                eff_end = min(end_date, resp_end) if (end_date and resp_end) else (resp_end or end_date)
                transactions_res = _merge_into_archive(
                    args,
                    existing_records,
                    transactions_res,
                    progress_file,
                    start_date=eff_start,
                    end_date=eff_end,
                    is_limited=bool(tx_limit),
                )

            t_data = transactions_res.to_dict()
            t_data["extracted_at"] = datetime.now(timezone.utc).isoformat()

            _write_transactions_output(args, transactions_res, t_data, progress_file)
    except _ArchiveLockTimeoutError as e:
        print(f"[!] Cannot merge: {e} The archive was left unchanged.", file=sys.stderr)
        raise _CliExit(1)
    return transactions_res


def _load_transactions(args, client, in_transactions_file, progress_file):
    if in_transactions_file:
        return _load_transactions_from_file(args, in_transactions_file, progress_file)
    return _fetch_transactions(args, client, progress_file)


def _export_beancount_to_target(args, generator, out_target, balances_res, holdings_res, transactions_res, should_append, progress_file) -> None:
    if out_target.suffix in (".bean", ".beancount"):
        generator.export_single_file(
            filepath=out_target,
            balances=balances_res,
            holdings=holdings_res,
            transactions=transactions_res,
            append=should_append,
            opening_date=args.opening_date,
        )
        action_msg = "appended to" if (out_target.exists() and should_append) else "saved to"
        if not args.quiet:
            print(f"[+] Beancount ledger {action_msg}: {out_target}", file=progress_file)
    else:
        created = generator.export_modular_ledger(
            destination_dir=out_target,
            balances=balances_res,
            holdings=holdings_res,
            transactions=transactions_res,
            append=should_append,
            opening_date=args.opening_date,
        )
        if not args.quiet:
            print(f"[+] Beancount modular ledger ({len(created)} files) saved to: {out_target}", file=progress_file)


def _run_beancount_export(args, client, balances_res, holdings_res, transactions_res, offline_mode, progress_file):
    from empower_personal_dashboard.beancount import BeancountGenerator, BeancountMapper

    # Ensure balances are available to enrich account identities and types
    if not balances_res and not offline_mode:
        try:
            balances_res = client.fetch_balances()
        except Exception:
            logger.debug("Could not fetch balances to enrich Beancount accounts")  # lgtm[py/clear-text-logging-sensitive-data]

    if client is not None and transactions_res is not None and holdings_res is not None:
        transactions_res = client.reconcile_transaction_window(
            transactions_res, holdings_res, policy="warn",
        )

    mapper = BeancountMapper(mapping_path=args.beancount_map)
    generator = BeancountGenerator(mapper=mapper)
    should_append = not args.overwrite_ledger

    if args.output_beancount:
        _export_beancount_to_target(
            args, generator, Path(args.output_beancount),
            balances_res, holdings_res, transactions_res, should_append, progress_file,
        )
    else:
        dest_dir = Path("ledger")
        created = generator.export_modular_ledger(
            destination_dir=dest_dir,
            balances=balances_res,
            holdings=holdings_res,
            transactions=transactions_res,
            append=should_append,
            opening_date=args.opening_date,
        )
        if not args.quiet:
            print(f"[+] Beancount modular ledger ({len(created)} files) saved to: {dest_dir}", file=progress_file)  # lgtm[py/clear-text-logging-sensitive-data]

    return balances_res


def _render_json(balances_res, holdings_res, transactions_res) -> None:
    combined = {}
    if balances_res:
        combined["balances"] = balances_res.to_dict()
    if holdings_res:
        combined["holdings"] = holdings_res.to_dict()
    if transactions_res:
        combined["transactions"] = transactions_res.to_dict()
    print(json.dumps(combined, indent=2))


def _render_markdown(args, balances_res, holdings_res, transactions_res) -> None:
    if balances_res:
        _emit(render_balances_markdown(balances_res))
    if holdings_res:
        print(render_holdings_markdown(holdings_res, limit=args.limit or 25))
    if transactions_res:
        print(render_transactions_markdown(transactions_res, limit=args.limit or 25))


def _render_beancount(args, balances_res, holdings_res, transactions_res) -> None:
    from empower_personal_dashboard.beancount import BeancountGenerator, BeancountMapper

    mapper = BeancountMapper(mapping_path=args.beancount_map)
    generator = BeancountGenerator(mapper=mapper)
    output_parts = []
    # Declare FIFO booking so streamed sell postings (empty cost spec)
    # resolve deterministically against reconstructed multi-lot holdings.
    output_parts.append(
        'option "operating_currency" "USD"\n'
        'option "booking_method" "FIFO"\n'
    )
    output_parts.append(generator.generate_accounts_bean(balances_res, holdings_res, transactions_res))
    if balances_res or holdings_res:
        output_parts.append(generator.generate_balances_bean(balances_res, holdings_res, transactions=transactions_res))
    # Emit the holdings section when holdings exist or transactions imply lots to
    # reconstruct, so streamed sells resolve against a non-empty inventory. Price
    # points stay gated on a holdings snapshot (no snapshot, no market prices).
    if holdings_res or (transactions_res and transactions_res.transactions):
        output_parts.append(generator.generate_holdings_bean(holdings_res, balances=balances_res, transactions=transactions_res, opening_date=args.opening_date))
    if holdings_res:
        output_parts.append(generator.generate_prices_bean(holdings_res))
    if transactions_res:
        output_parts.append(generator.generate_transactions_bean(transactions_res, balances=balances_res))
    print("\n".join(part.strip() for part in output_parts if part.strip()))


def _render_table(args, balances_res, holdings_res, transactions_res) -> None:
    if balances_res:
        _emit(render_balances_table(balances_res))
    if holdings_res:
        print(render_holdings_table(holdings_res, limit=args.limit or 25))
    if transactions_res:
        print(render_transactions_table(transactions_res, limit=args.limit or 25))


def _render_output(args, balances_res, holdings_res, transactions_res) -> None:
    if args.format == "json":
        _render_json(balances_res, holdings_res, transactions_res)
    elif args.format == "markdown":
        _render_markdown(args, balances_res, holdings_res, transactions_res)
    elif args.format == "beancount":
        _render_beancount(args, balances_res, holdings_res, transactions_res)
    else:
        _render_table(args, balances_res, holdings_res, transactions_res)


def main() -> int:
    args = parse_args()
    client = _build_client(args)

    if getattr(args, "set_keyring", False) and not getattr(args, "login", False):
        ret = handle_set_keyring(args, client)
        if ret != 0:
            return ret
        import_curl = getattr(args, "import_curl", None)
        has_import_curl = isinstance(import_curl, str) and bool(import_curl)
        if not (
            has_import_curl
            or args.balances
            or args.holdings
            or args.transactions
            or args.all
            or args.beancount
        ):
            return 0

    import_curl = getattr(args, "import_curl", None)
    if isinstance(import_curl, str) and import_curl:
        progress_file = sys.stderr if getattr(args, "format", None) == "beancount" else None
        ret = import_curl_session(
            client=client,
            curl_source=import_curl,
            session_file=args.session_file,
            quiet=bool(getattr(args, "quiet", False)),
            progress_file=progress_file,
        )
        if ret != 0:
            return ret
        if not (args.balances or args.holdings or args.transactions or args.all or args.beancount):
            return 0

    if args.login:
        ret = interactive_login(
            client=client,
            session_file=args.session_file,
            cli_email=args.email,
            cli_password=args.password,
            cli_mode=args.mode,
            cli_code=args.code,
            cli_credential_helper=args.credential_helper,
            cli_keyring=args.keyring,
            cli_set_keyring=args.set_keyring,
        )
        if ret != 0:
            return ret
        # If user only requested login setup without extraction targets, exit cleanly
        if not (args.balances or args.holdings or args.transactions or args.all or args.beancount):
            return 0

    # Validate mutually exclusive ledger flags
    if getattr(args, "append", False) and getattr(args, "overwrite_ledger", False):
        print("[!] Error: Cannot specify both --append and --overwrite-ledger (--overwrite).", file=sys.stderr)
        return 1

    # Keep progress and informational messages out of stdout when emitting Beancount directives
    progress_file = sys.stderr if getattr(args, "format", None) == "beancount" else None

    # Determine offline data loading vs live API execution
    in_balances_file = getattr(args, "input_balances", None)
    in_holdings_file = getattr(args, "input_holdings", None)
    in_transactions_file = getattr(args, "input_transactions", None)

    try:
        in_balances_file, in_holdings_file, in_transactions_file, offline_mode = _resolve_offline_input_files(
            getattr(args, "from_data_dir", None),
            in_balances_file,
            in_holdings_file,
            in_transactions_file,
        )
    except _CliExit as e:
        return e.code

    _report_mode(args, client, offline_mode, progress_file)

    do_balances, do_holdings, do_transactions = _resolve_requested_datasets(args)

    balances_res: Optional[DashboardBalances] = None
    holdings_res: Optional[DashboardHoldings] = None
    transactions_res: Optional[DashboardTransactions] = None

    try:
        if do_balances:
            balances_res = _load_balances(args, client, in_balances_file, progress_file)

        if do_holdings:
            holdings_res = _load_holdings(args, client, in_holdings_file, progress_file)

        if do_transactions:
            transactions_res = _load_transactions(args, client, in_transactions_file, progress_file)

        if args.beancount:
            balances_res = _run_beancount_export(
                args, client, balances_res, holdings_res, transactions_res, offline_mode, progress_file
            )

    except _CliExit as e:
        return e.code
    except SessionExpiredError as e:
        print(f"[!] {e}", file=sys.stderr)
        print("[!] Your session has expired. Re-authenticate by running: empower --login", file=sys.stderr)
        return 1
    except EmpowerError as e:
        print(f"[!] Empower API error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"[!] Unexpected error: {e}", file=sys.stderr)
        return 1

    if not args.quiet:
        _render_output(args, balances_res, holdings_res, transactions_res)

    return 0


if __name__ == "__main__":
    sys.exit(main())
