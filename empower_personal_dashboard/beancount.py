"""
beancount.py — Pure-Python Beancount Plain-Text Accounting (PTA) export engine.

Provides zero-heavy-dependency formatting for Beancount directives:
- Account taxonomy with Direct Firm Naming (Assets:Firm:Account, Liabilities:Firm:Account)
- Double-entry transaction balancing with category mapping and suspense accounts
- Ground-truth balance assertions for cash, liabilities, and investment commodities
- Real-time commodity price directives from portfolio holdings
- Modular and single-file export generation adhering to Beancount 2.x and 3.x standards
"""

import datetime
import json
import logging
import math
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from empower_personal_dashboard._safe_io import PinnedDir, is_link_like, is_link_like_path
from empower_personal_dashboard.exceptions import LedgerAppendError
from empower_personal_dashboard.models import (
    DashboardBalances,
    DashboardHoldings,
    DashboardTransactions,
)
from empower_personal_dashboard.sanitizers import clean_api_text

logger = logging.getLogger(__name__)

# Strict Beancount account regex:
# Must start with one of 5 root types, each segment starts with capital letter or digit
BEANCOUNT_ACCOUNT_REGEX = re.compile(
    r"^(Assets|Liabilities|Equity|Income|Expenses):[A-Z0-9][A-Za-z0-9\-]*"
    r"(:[A-Z0-9][A-Za-z0-9\-]*)*$"
)

# Date every generated account ``open`` directive uses. Inferred opening-lot
# dates are clamped to never precede it, so a reconstructed lot cannot post
# against an account Beancount considers not yet open.
_ACCOUNT_OPEN_DATE = "2000-01-01"

# Comment marker persisting the earliest reconstructed window boundary in a
# holdings section, so an append can detect (and reject) a window broadened into
# the past, which would leave the already-exported opening lot stale.
_WINDOW_START_MARKER = "empower_window_start"

# Canonical Beancount account names reused across multiple generators.
ACCT_OPENING_BALANCES = "Equity:Opening-Balances"
ACCT_EQUITY_TRANSFERS = "Equity:Transfers"
ACCT_INCOME_DIVIDENDS = "Income:Dividends"
ACCT_INCOME_CAPITAL_GAINS = "Income:CapitalGains"
ACCT_EXPENSES_FEES = "Expenses:Fees"

# Modular ledger standard filenames
BEAN_MAIN = "main.bean"
BEAN_ACCOUNTS = "accounts.bean"
BEAN_BALANCES = "balances.bean"
BEAN_HOLDINGS = "holdings.bean"
BEAN_PRICES = "prices.bean"
BEAN_TRANSACTIONS = "transactions.bean"
STANDARD_MODULAR_BEANS = frozenset({
    BEAN_MAIN,
    BEAN_ACCOUNTS,
    BEAN_BALANCES,
    BEAN_HOLDINGS,
    BEAN_PRICES,
    BEAN_TRANSACTIONS,
})

# Default firm / account identity fallbacks used when upstream data is missing.
_FIRM_INSTITUTION = "Institution"
_FIRM_BROKERAGE = "Brokerage"
_ACCOUNT_DEFAULT_NAME = "Account"
_ACCOUNT_TYPE_BANK = "bank"
_ACCOUNT_TYPE_INVESTMENT = "investment"

# Account-type keywords that indicate a commodity-bearing investment account,
# whose `open` directive is left currency-unconstrained.
_INVESTMENT_ACCOUNT_WORDS = (
    "invest", "broker", "ira", "401k", "roth", "rollover",
    "stock", "portfolio", "529", "other",
)
# Unambiguous investment account signal words (excludes generic "other").
_INVESTMENT_SIGNAL_WORDS = (
    "invest", "broker", "ira", "401k", "roth", "rollover",
    "stock", "portfolio", "529",
)
# Whole-word tokens in free-form account_name that denote an investment/brokerage account.
_INVESTMENT_NAME_TOKENS = frozenset({
    "invest",
    "investing",
    "investment",
    "investments",
    "broker",
    "brokerage",
    "ira",
    "401k",
    "roth",
    "rollover",
    "stock",
    "stocks",
    "portfolio",
    "529",
})

# Description phrases, NASDAQ symbology, and bank sweep symbols indicating core money market sweeps.
_CORE_BUY_PHRASES = (
    "purchase into core account",
    "purchase into core",
    "sweep into core",
)
_CORE_SELL_PHRASES = (
    "redemption from core account",
    "redemption from core",
    "sweep from core",
)
_CORE_SWEEP_EVIDENCE_PHRASES = (
    "money market",
    "core account",
    "core fund",
    "cash sweep",
    "fdic",
    "mmda",
)
# Under NASDAQ's mutual fund suffix standard, 5-letter symbols ending in "XX"
# (4th letter 'X' + 5th letter 'X') denote SEC Rule 2a-7 money market mutual funds
# across all brokerages (e.g. SPAXX, FDLXX, FTEXX, VMFXX, VUSXX, SWVXX, TTTXX, MVRXX, JTSXX, GABXX).
_MONEY_MARKET_MUTUAL_FUND_RE = re.compile(r"^[A-Z]{3}XX$")
# Complete bank deposit sweep vehicle symbols used when a sweep is not a 5-letter mutual fund.
_BANK_SWEEP_TICKERS = frozenset({
    "CASH",
    "FCASH",
    "SWEEP",
    "MMDA",
    "FDIC",
    "QACDS",
    "QPRDS",
    "FICA",
})



def _clean_segment(text: str) -> str:
    """Normalize and format a text string into a valid Beancount account subsegment."""
    cleaned = clean_api_text(text)
    raw_tokens = re.findall(r"[A-Za-z0-9]+", cleaned)
    if not raw_tokens:
        return "Unknown"
    parts = []
    for token in raw_tokens:
        if token[0].islower():
            parts.append(token[0].upper() + token[1:])
        else:
            parts.append(token)
    segment = "".join(parts)
    # If the segment contains numbers preceded by words, preserve clean hyphenation (e.g. Checking-1234)
    m = re.match(r"^([A-Za-z]+)(\d+)$", segment)
    if m:
        segment = f"{m.group(1)}-{m.group(2)}"
    # Ensure segment starts with an uppercase letter or number
    if not segment[0].isalnum() or segment[0].islower():
        segment = "A" + segment
    return segment


def slugify_account_name(
    firm_name: str,
    account_name: str,
    account_type: str = "bank",
    is_asset: Optional[bool] = None,
) -> str:
    """Derive a compliant Beancount account name using Direct Firm Naming.

    Examples:
        - Ally Bank, Interest Checking - 1234, bank -> Assets:AllyBank:InterestChecking-1234
        - Chase, Freedom Unlimited (...5678), credit -> Liabilities:Chase:FreedomUnlimited-5678
        - Vanguard, Taxable Brokerage, investment -> Assets:Vanguard:TaxableBrokerage
        - Rocket Mortgage, Primary Loan, mortgage -> Liabilities:RocketMortgage:PrimaryHomeLoan

    Args:
        firm_name: Name of the financial firm / institution.
        account_name: Name of the individual account.
        account_type: Empower account category (bank, credit, investment, mortgage, etc.).
        is_asset: Explicit asset/liability flag if known from account balance metadata.

    Returns:
        A strictly valid Beancount account name string.
    """
    type_lower = (account_type or "").strip().lower()
    if is_asset is False:
        root = "Liabilities"
    elif is_asset is True:
        root = "Assets"
    elif type_lower in (
        "credit",
        "credit_card",
        "creditcard",
        "credit_cards",
        "loan",
        "mortgage",
        "other_liabilities",
        "other_liability",
        "liability",
        "liabilities",
    ):
        root = "Liabilities"
    else:
        root = "Assets"

    firm_seg = _clean_segment(firm_name or "Institution")
    acct_seg = _clean_segment(account_name or "Account")

    candidate = f"{root}:{firm_seg}:{acct_seg}"
    if not BEANCOUNT_ACCOUNT_REGEX.match(candidate):
        # Fallback to safe alphanumeric characters
        firm_safe = re.sub(r"[^A-Za-z0-9]", "", firm_seg) or "Firm"
        acct_safe = re.sub(r"[^A-Za-z0-9]", "", acct_seg) or "Account"
        candidate = f"{root}:{firm_safe}:{acct_safe}"

    return candidate


derive_beancount_account = slugify_account_name


def _escape_beancount_string(val: Any) -> str:
    """Escape and sanitize values for Beancount double-quoted strings.

    Replaces newlines, carriage returns, and tabs with spaces, sanitizes unicode mojibake,
    and escapes backslashes and double quotes.
    """
    if val is None:
        return ""
    text = str(val)
    text = re.sub(r"[\r\n\t]+", " ", text).strip()
    text = clean_api_text(text)
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return text


# ---------------------------------------------------------------------------
# Syntax-token validators (directive-injection guards, issues #139/#142/#143/#147).
#
# Dates, account names, and currencies are emitted *unquoted* as Beancount
# tokens, so a value carrying a line break or stray text could smuggle extra
# directives into the ledger (CWE-74). Each validator returns the value
# unchanged when it already matches Beancount's grammar and otherwise raises
# ``ValueError`` (Fail Loud) — it never rewrites a value into something that
# merely looks valid. Messages use a truncated ``repr`` so no raw line break is
# ever echoed (MCP resources render errors as ``;; ERROR`` comment lines).
# ---------------------------------------------------------------------------

# Canonical ISO date with ASCII digits only (``\d`` would admit non-ASCII digits).
_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# Commodity grammar accepted by both Beancount 2.x and 3.x: an uppercase letter,
# up to 22 of ``[A-Z0-9'._-]``, and a final uppercase letter or digit.
_BEANCOUNT_CURRENCY_RE = re.compile(r"[A-Z][A-Z0-9'._\-]{0,22}[A-Z0-9]")


def _validate_iso_date(value: Any, field: str) -> str:
    """Return ``value`` if it is a canonical ``YYYY-MM-DD`` calendar date, else raise ValueError."""
    if isinstance(value, str) and _ISO_DATE_RE.fullmatch(value):
        try:
            datetime.date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise ValueError(f"Invalid {field}: {value!r:.80} is not a canonical YYYY-MM-DD date.")


def _validate_account_name(value: Any, source: str) -> str:
    """Return ``value`` if it is a complete Beancount account name, else raise ValueError.

    Uses :data:`BEANCOUNT_ACCOUNT_REGEX` with ``fullmatch`` — its ``$`` anchor
    alone would also accept a trailing newline.
    """
    if isinstance(value, str) and BEANCOUNT_ACCOUNT_REGEX.fullmatch(value):
        return value
    raise ValueError(
        f"Invalid Beancount account {value!r:.80} in {source}: expected "
        "Assets|Liabilities|Equity|Income|Expenses followed by one or more "
        "':'-separated segments of [A-Za-z0-9-] starting with an uppercase letter or digit."
    )


def _validate_currency(value: Any, source: str) -> str:
    """Return ``value`` if it is a valid Beancount commodity symbol, else raise ValueError."""
    if isinstance(value, str) and _BEANCOUNT_CURRENCY_RE.fullmatch(value):
        return value
    raise ValueError(
        f"Invalid currency {value!r:.80} in {source}: expected a Beancount commodity "
        "symbol such as 'USD' (uppercase, 2-24 characters of A-Z 0-9 ' . _ -)."
    )


def _quote_beancount_string(value: Any, field: str) -> str:
    """Serialize ``value`` as an exact double-quoted Beancount string (e.g. an include path).

    Unlike :func:`_escape_beancount_string`, which normalizes free text for
    payees and narrations, this preserves the value byte-for-byte so a filename
    still names the same file: backslashes and double quotes are escaped, and a
    line break or NUL — which cannot belong to a usable filename and could
    otherwise end the directive — is rejected with ``ValueError``.
    """
    text = str(value)
    if "\n" in text or "\r" in text or "\x00" in text:
        raise ValueError(f"Invalid {field}: {text!r:.80} contains a line break or NUL byte.")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _validate_ledger_dates(
    balances: Optional[DashboardBalances] = None,
    holdings: Optional[DashboardHoldings] = None,
    transactions: Optional[DashboardTransactions] = None,
    opening_date: Optional[str] = None,
) -> None:
    """Validate every date a generator may emit as a directive date.

    Empty values keep their existing handling (e.g. an undated transaction still
    falls back to ``2000-01-01``); any present value must be canonical ISO.
    """
    if opening_date:
        _validate_iso_date(opening_date, "opening_date")
    if balances is not None and balances.as_of_date:
        _validate_iso_date(balances.as_of_date, "balances as_of_date")
    if holdings is not None and holdings.as_of_date:
        _validate_iso_date(holdings.as_of_date, "holdings as_of_date")
    if transactions is not None and transactions.transactions:
        for tx in transactions.transactions:
            # ``transaction_date`` is emitted directly; ``date`` is the fallback
            # the opening-lot inference reads when it is absent.
            tx_date = tx.get("transaction_date") or tx.get("date")
            if tx_date:
                tx_id = tx.get("user_transaction_id")
                _validate_iso_date(tx_date, f"transaction_date of transaction {tx_id!r:.40}")


def _clean_ticker(ticker: Optional[str]) -> str:
    """Clean and sanitize ticker to a strictly valid Beancount commodity symbol.

    Replaces spaces and slashes (e.g. 'BRK B' or 'BRK/B') with dots, and strips
    non-conforming characters.
    """
    if not ticker:
        return ""
    t = re.sub(r"[\s/]+", ".", str(ticker).strip().upper())
    t = re.sub(r"[^A-Z0-9\'\._\-]", "", t)
    return t


def _format_quantity(qty: float) -> str:
    """Format commodity quantity with high precision preserving fractional shares."""
    return f"{qty:.6f}"


def _format_cost(cost: float) -> str:
    """Format per-share cost basis or unit price with high precision."""
    return f"{cost:.6f}"


def _format_price(price: float) -> str:
    """Format commodity unit price."""
    return f"{price:.4f}"


_QUOTED_YAML_KV_RE = re.compile(r'^(?:"([^"]+)"|\'([^\']+)\')\s*:(.*)$')


def _parse_flow_list(raw_val: str) -> List[str]:
    """Parse a YAML flow-style list like ``["A", "B"]`` into cleaned string items."""
    inner = raw_val.strip()
    if inner.startswith("[") and inner.endswith("]"):
        inner = inner[1:-1]
    return [
        item
        for part in inner.split(",")
        if (item := part.strip().strip('"').strip("'"))
    ]


def _parse_yaml_kv_line(line: str) -> Optional[Tuple[str, str]]:
    """Extract a ``(key, value)`` pair from a single simple YAML mapping line."""
    m = _QUOTED_YAML_KV_RE.match(line)
    if m:
        raw_k = m.group(1) or m.group(2) or ""
        raw_v = m.group(3)
    elif ":" in line:
        raw_k, raw_v = line.split(":", 1)
    else:
        return None
    k = raw_k.strip().strip('"').strip("'")
    v = raw_v.strip().strip('"').strip("'")
    return (k, v) if (k and v) else None


def _flush_regex_rule(result: Dict[str, Any], current_rule: Dict[str, str]) -> Dict[str, str]:
    """Append ``current_rule`` to ``result["regex_rules"]`` when complete and return an empty rule dict."""
    if "pattern" in current_rule and "account" in current_rule:
        result["regex_rules"].append(current_rule)
    return {}


def _consume_regex_rule_line(
    line: str, result: Dict[str, Any], current_rule: Dict[str, str]
) -> Dict[str, str]:
    """Process a single line inside the ``regex_rules`` section."""
    if line.startswith("-"):
        current_rule = _flush_regex_rule(result, current_rule)
        line = line[1:].strip()
    parts = line.split(":", 1)
    if len(parts) == 2:
        k = parts[0].strip().lower()
        v = parts[1].strip().strip('"').strip("'")
        if k in ("pattern", "account") and v:
            current_rule[k] = v
    return current_rule


def _consume_section_line(
    current_section: Optional[str],
    line: str,
    result: Dict[str, Any],
    current_rule: Dict[str, str],
) -> Dict[str, str]:
    """Dispatch a non-header line inside ``_parse_simple_yaml`` to its active section handler."""
    if current_section in ("accounts", "categories", "transaction_overrides"):
        kv = _parse_yaml_kv_line(line)
        if kv is not None:
            result[current_section][kv[0]] = kv[1]
    elif current_section in ("regex_rules", "regex_payee_rules"):
        current_rule = _consume_regex_rule_line(line, result, current_rule)
    elif current_section == "core_sweep_tickers" and line.startswith("-"):
        item = line[1:].strip().strip('"').strip("'")
        if item:
            result["core_sweep_tickers"].append(item)
    return current_rule


# Scalar types a parsed mapping entry may hold. Collections are rejected before ``str()``
# because YAML aliases can share one sub-collection many times, so a tiny file can describe
# a graph whose string form grows exponentially with nesting depth ("billion laughs").
_MAPPING_SCALAR_TYPES = (str, int, float, bool, type(None), datetime.date)


def _is_mapping_scalar(value: Any) -> bool:
    """Return True when a parsed mapping key or value is a scalar safe to stringify."""
    return isinstance(value, _MAPPING_SCALAR_TYPES)


def _warn_non_scalar_mapping_entry(section: str, value: Any) -> None:
    """Log that a mapping entry was ignored because it is not a scalar (never logs the value)."""
    logger.warning(
        "Ignoring Beancount mapping entry in '%s': expected a scalar value, got %s.",
        section,
        type(value).__name__,
    )


def _scalar_mapping_items(raw: Dict[Any, Any], section: str) -> Dict[str, str]:
    """Stringify a mapping section, skipping entries whose key or value is not a scalar."""
    items: Dict[str, str] = {}
    for k, v in raw.items():
        if not (_is_mapping_scalar(k) and _is_mapping_scalar(v)):
            _warn_non_scalar_mapping_entry(section, v if _is_mapping_scalar(k) else k)
            continue
        items[str(k)] = str(v)
    return items


def _parse_simple_yaml(content: str) -> Dict[str, Any]:
    """Lightweight fallback parser for basic YAML mapping files when PyYAML is not installed."""
    result: Dict[str, Any] = {
        "accounts": {},
        "categories": {},
        "regex_rules": [],
        "transaction_overrides": {},
        "core_sweep_tickers": [],
    }
    current_section: Optional[str] = None
    current_rule: Dict[str, str] = {}

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("core_sweep_tickers:") and not line.endswith(":"):
            current_rule = _flush_regex_rule(result, current_rule)
            result["core_sweep_tickers"].extend(_parse_flow_list(line.split(":", 1)[1]))
            current_section = None
        elif line.endswith(":") and not line.startswith("-"):
            current_rule = _flush_regex_rule(result, current_rule)
            current_section = line[:-1].strip().lower()
        else:
            current_rule = _consume_section_line(current_section, line, result, current_rule)

    _flush_regex_rule(result, current_rule)
    return result


def _build_account_lookup(balances: Optional[DashboardBalances]) -> Dict[str, Dict[str, Any]]:
    """Build a lookup dictionary from balances keyed by account_id, user_account_id, and account_name."""
    lookup: Dict[str, Dict[str, Any]] = {}
    if not balances or not balances.accounts:
        return lookup
    for acct in balances.accounts:
        aid = str(acct.get("account_id") or "")
        uaid = str(acct.get("user_account_id") or "")
        aname = str(acct.get("account_name") or "")
        if aid:
            lookup[aid] = acct
        if uaid:
            lookup[uaid] = acct
        if aname:
            lookup[aname] = acct
    return lookup


def _safe_float(val: Any) -> float:
    """Safely parse ``val`` as a signed finite float, returning 0.0 on None, bool, or invalid input."""
    if val is None or isinstance(val, bool):
        return 0.0
    try:
        parsed = float(val)
    except (ValueError, TypeError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _safe_positive_float(val: Any) -> float:
    """Safely parse ``val`` as a non-negative finite float, returning 0.0 on invalid input."""
    return abs(_safe_float(val))


def _is_negative_number(val: Any) -> bool:
    """Return True when ``val`` is a finite negative numeric value."""
    return _safe_float(val) < 0


def _clean_tx_description(tx: Dict[str, Any]) -> str:
    """Return normalized lowercase description, falling back to original_description when needed."""
    primary = clean_api_text(tx.get("description") or "").strip().lower()
    orig = clean_api_text(tx.get("original_description") or "").strip().lower()
    if not orig or orig == primary:
        return primary
    if any(p in primary for p in _CORE_BUY_PHRASES) or any(p in primary for p in _CORE_SELL_PHRASES):
        return primary
    return f"{primary} {orig}".strip()


def _has_core_sweep_evidence(
    ticker: str,
    price: float,
    desc_clean: str,
    custom_sweep_tickers: Optional[Set[str]] = None,
) -> bool:
    """True when a transaction carries core money market sweep evidence ($1.00 NAV + fund/sweep signal)."""
    if round(abs(price - 1.0), 9) > 0.01:
        return False
    ticker_upper = ticker.upper()
    return (
        any(p in desc_clean for p in _CORE_SWEEP_EVIDENCE_PHRASES)
        or bool(_MONEY_MARKET_MUTUAL_FUND_RE.fullmatch(ticker_upper))
        or ticker_upper in _BANK_SWEEP_TICKERS
        or bool(custom_sweep_tickers and ticker_upper in custom_sweep_tickers)
    )


def _is_dividend_signal(
    tx_type_clean: str,
    inv_type_clean: str,
    cat_clean: str,
    ticker: str,
) -> bool:
    """True when transaction, investment, or category fields denote an investment dividend."""
    return (
        "dividend" in tx_type_clean
        or "dividend" in inv_type_clean
        # A bare "dividend" category needs investment evidence (a ticker plus a
        # transaction/investment type) before it is treated as an investment
        # dividend; otherwise ordinary banking transactions labelled "dividend"
        # would skip category resolution.
        or ("dividend" in cat_clean and bool(ticker) and bool(tx_type_clean or inv_type_clean))
    )


def _classify_buy_sell(
    tx_type_clean: str,
    inv_type_clean: str,
    ticker: str,
    qty: float,
    price: float = 0.0,
    desc_clean: str = "",
    cat_clean: str = "",
    custom_sweep_tickers: Optional[Set[str]] = None,
) -> Tuple[bool, bool]:
    """Classify whether a security transaction is an investment (is_buy, is_sell)."""
    if not ticker or qty <= 0:
        return False, False
    is_explicit_buy = tx_type_clean in ("buy", "reinvest") or inv_type_clean in ("buy", "reinvest")
    is_explicit_sell = tx_type_clean in ("sell", "disposal") or inv_type_clean in ("sell", "disposal")
    if is_explicit_buy and is_explicit_sell:
        return False, False
    if is_explicit_buy or is_explicit_sell:
        return is_explicit_buy, is_explicit_sell
    if _is_dividend_signal(tx_type_clean, inv_type_clean, cat_clean, ticker) or price <= 0:
        return False, False
    raw_buy_phrase = any(p in desc_clean for p in _CORE_BUY_PHRASES)
    raw_sell_phrase = any(p in desc_clean for p in _CORE_SELL_PHRASES)
    has_core_buy_phrase = raw_buy_phrase and not raw_sell_phrase
    has_core_sell_phrase = raw_sell_phrase and not raw_buy_phrase
    has_core_evidence = _has_core_sweep_evidence(
        ticker, price, desc_clean, custom_sweep_tickers=custom_sweep_tickers
    )
    is_core_sell = (
        tx_type_clean != "shares out"
        and not raw_buy_phrase
        and (has_core_sell_phrase or (tx_type_clean == "shares in" and has_core_evidence))
    )
    is_core_buy = (
        not is_core_sell
        and tx_type_clean != "shares in"
        and not raw_sell_phrase
        and (has_core_buy_phrase or (tx_type_clean == "shares out" and has_core_evidence))
    )
    return is_core_buy, is_core_sell


def _is_commodity_trade_tx(
    transaction: Dict[str, Any],
    custom_sweep_tickers: Optional[Set[str]] = None,
) -> bool:
    """True when a transaction represents a security trade or core sweep with a ticker."""
    ticker = _clean_ticker(transaction.get("symbol"))
    if not ticker:
        return False
    tt = clean_api_text(transaction.get("transaction_type") or "").strip().lower()
    it = clean_api_text(transaction.get("investment_type") or "").strip().lower()
    qty = _safe_positive_float(transaction.get("quantity"))
    price = _safe_positive_float(transaction.get("price"))
    desc_clean = _clean_tx_description(transaction)
    cat_clean = clean_api_text(
        transaction.get("category") or transaction.get("category_name") or ""
    ).strip().lower()
    return any(
        _classify_buy_sell(
            tt,
            it,
            ticker,
            qty,
            price=price,
            desc_clean=desc_clean,
            cat_clean=cat_clean,
            custom_sweep_tickers=custom_sweep_tickers,
        )
    )


def _has_investment_account_signal(transaction: Dict[str, Any]) -> bool:
    """True when a transaction's account_type or tokenized account_name denotes an investment account."""
    acct_type = clean_api_text(transaction.get("account_type") or "").strip().lower()
    if any(w in acct_type for w in _INVESTMENT_SIGNAL_WORDS):
        return True
    t_name = clean_api_text(transaction.get("account_name") or "").strip().lower()
    name_tokens = re.findall(r"[a-z0-9]+", t_name)
    return any(tok in _INVESTMENT_NAME_TOKENS for tok in name_tokens)


def _is_investment_tx(
    transaction: Dict[str, Any],
    custom_sweep_tickers: Optional[Set[str]] = None,
) -> bool:
    """True when a transaction represents a security trade, core sweep, or investment dividend.

    A security trade (buy/sell/reinvest/disposal/core sweep) requires a ticker,
    matching the investment detection used when emitting postings. A dividend is
    recognised from its transaction/investment type independently of whether the
    upstream payload supplied a ticker — the canonical transaction schema permits
    a null symbol — so a symbol-less dividend still posts to the brokerage
    account rather than splitting into ``Assets:Institution``.
    """
    tt = clean_api_text(transaction.get("transaction_type") or "").strip().lower()
    it = clean_api_text(transaction.get("investment_type") or "").strip().lower()
    cat_clean = clean_api_text(
        transaction.get("category") or transaction.get("category_name") or ""
    ).strip().lower()
    ticker = _clean_ticker(transaction.get("symbol"))
    if _is_dividend_signal(tt, it, cat_clean, ticker):
        return True
    if _is_commodity_trade_tx(transaction, custom_sweep_tickers=custom_sweep_tickers):
        return True
    return _has_investment_account_signal(transaction)


def _resolve_account_from_tx(
    transaction: Dict[str, Any],
    acct_lookup: Dict[str, Dict[str, Any]],
    default_firm: str = _FIRM_INSTITUTION,
    default_type: str = _ACCOUNT_TYPE_BANK,
    default_name: str = _ACCOUNT_DEFAULT_NAME,
    custom_sweep_tickers: Optional[Set[str]] = None,
) -> Tuple[str, str, str, str]:
    """Resolve account details from transaction and lookup table.

    Returns: (firm, account_name, account_type, resolved_id)

    Investment transactions fall back to the same ``Brokerage``/``investment``
    identity that holdings reconciliation and balance assertions use, so an
    unresolved security trade, its reconstructed opening lot, and the final
    quantity assertion all land in one ``Assets:Brokerage:...`` account instead
    of splitting between ``Assets:Institution`` and ``Assets:Brokerage``.
    """
    aid = str(transaction.get("account_id") or "")
    uaid = str(transaction.get("user_account_id") or "")
    t_name = transaction.get("account_name") or ""
    acct_info = acct_lookup.get(aid) or acct_lookup.get(uaid) or acct_lookup.get(t_name)

    if _is_investment_tx(transaction, custom_sweep_tickers=custom_sweep_tickers) or (
        acct_info is not None and _has_investment_account_signal(acct_info)
    ):
        default_firm = _FIRM_BROKERAGE
        default_type = _ACCOUNT_TYPE_INVESTMENT
        default_name = _FIRM_BROKERAGE
    if acct_info:
        firm = acct_info.get("firm_name") or default_firm
        acct_name = acct_info.get("account_name") or t_name or default_name
        acct_type = acct_info.get("account_type") or default_type
        resolved_id = str(acct_info.get("account_id") or aid)
    else:
        firm = transaction.get("firm_name") or default_firm
        acct_name = t_name or default_name
        acct_type = transaction.get("account_type") or default_type
        resolved_id = aid

    return firm, acct_name, acct_type, resolved_id


def _resolve_account_from_holding(
    holding: Dict[str, Any],
    acct_lookup: Dict[str, Dict[str, Any]],
) -> Tuple[str, str, str, str]:
    """Resolve (firm, account_name, account_type, account_id) for a holding.

    Mirrors the account resolution used across accounts, balances, and holdings
    generation so a single position maps to one consistent brokerage account.
    """
    uaid = str(holding.get("user_account_id") or "")
    h_name = holding.get("account_name") or ""
    acct_info = acct_lookup.get(uaid) or acct_lookup.get(h_name)
    if acct_info:
        firm = acct_info.get("firm_name") or _FIRM_BROKERAGE
        acct_name = acct_info.get("account_name") or h_name or _FIRM_BROKERAGE
        acct_type = acct_info.get("account_type") or _ACCOUNT_TYPE_INVESTMENT
        acct_id = str(acct_info.get("account_id") or uaid)
    else:
        firm = holding.get("firm_name") or _FIRM_BROKERAGE
        acct_name = h_name or _FIRM_BROKERAGE
        acct_type = _ACCOUNT_TYPE_INVESTMENT
        acct_id = uaid
    return firm, acct_name, acct_type, acct_id


def _is_investment_account_type(acct_type: Any) -> bool:
    """True when an account type string denotes a commodity-bearing investment account."""
    type_lower = str(acct_type).lower()
    return any(word in type_lower for word in _INVESTMENT_ACCOUNT_WORDS)


def _balance_account_fields(acct: Dict[str, Any]) -> Tuple[str, str, str, str, str, float]:
    """Extract (firm, name, account_id, account_type, currency, balance) from a balances account."""
    is_inv = _has_investment_account_signal(acct)
    default_firm = _FIRM_BROKERAGE if is_inv else _FIRM_INSTITUTION
    default_name = _FIRM_BROKERAGE if is_inv else _ACCOUNT_DEFAULT_NAME
    default_type = _ACCOUNT_TYPE_INVESTMENT if is_inv else _ACCOUNT_TYPE_BANK
    return (
        acct.get("firm_name") or default_firm,
        acct.get("account_name") or default_name,
        str(acct.get("account_id") or ""),
        acct.get("account_type") or default_type,
        acct.get("currency") or "USD",
        _safe_float(acct.get("balance")),
    )


class BeancountMapper:
    """Handles mapping of Empower accounts, categories, and payee rules to Beancount accounts."""

    def __init__(self, mapping_path: Optional[Union[str, Path]] = None):
        self.accounts: Dict[str, str] = {}
        self.categories: Dict[str, str] = {}
        self.regex_rules: List[Dict[str, str]] = []
        self.transaction_overrides: Dict[str, str] = {}
        self.core_sweep_tickers: Set[str] = set()

        if mapping_path:
            self.load_mapping(mapping_path)
            self.validate_targets()

    def validate_targets(self) -> None:
        """Raise ``ValueError`` if any configured mapping target is not a valid Beancount account.

        Targets are emitted verbatim in ``open`` directives and postings, so an
        invalid one (e.g. containing a line break) is rejected loudly rather than
        written into the ledger. Called on load and before every generator run,
        which also covers targets assigned directly to the public attributes.
        """
        for key, target in self.accounts.items():
            _validate_account_name(target, f"mapping accounts[{key!r:.60}]")
        for key, target in self.categories.items():
            _validate_account_name(target, f"mapping categories[{key!r:.60}]")
        for index, rule in enumerate(self.regex_rules):
            # Rules without an account are ignored by resolve_category_or_payee.
            if rule.get("account"):
                _validate_account_name(rule["account"], f"mapping regex_rules[{index}].account")
        for key, target in self.transaction_overrides.items():
            _validate_account_name(target, f"mapping transaction_overrides[{key!r:.60}]")

    def load_mapping(self, mapping_path: Union[str, Path]) -> None:
        """Load mapping rules from a YAML or JSON configuration file.

        Gracefully catches YAML parse errors and rejects non-mapping structures (e.g. scalars or lists).
        """
        p = Path(mapping_path).expanduser().resolve()
        if not p.exists():
            logger.warning("Beancount mapping file not found: %s", p)
            return

        try:
            content = p.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning("Could not read Beancount mapping file %s: %s", p, e)
            return

        parsed: Any = None
        try:
            import yaml  # type: ignore

            parsed = yaml.safe_load(content)
        except ImportError:
            try:
                parsed = json.loads(content)
            except Exception:
                parsed = _parse_simple_yaml(content)
        except Exception as e:
            logger.warning("Failed to parse Beancount mapping configuration (%s): %s", p, e)
            parsed = {}

        if not isinstance(parsed, dict):
            logger.warning(
                "Beancount mapping configuration must be a mapping/dict, got %s. Ignoring rules.",
                type(parsed).__name__,
            )
            return

        raw_accounts = parsed.get("accounts")
        if isinstance(raw_accounts, dict):
            self.accounts = _scalar_mapping_items(raw_accounts, "accounts")
        else:
            self.accounts = {}

        raw_categories = parsed.get("categories")
        if isinstance(raw_categories, dict):
            self.categories = _scalar_mapping_items(raw_categories, "categories")
        else:
            self.categories = {}

        raw_rules = parsed.get("regex_rules")
        if isinstance(raw_rules, list):
            self.regex_rules = [
                _scalar_mapping_items(r, "regex_rules")
                for r in raw_rules
                if isinstance(r, dict)
            ]
        else:
            self.regex_rules = []

        raw_tx_overrides = parsed.get("transaction_overrides")
        if isinstance(raw_tx_overrides, dict):
            self.transaction_overrides = _scalar_mapping_items(raw_tx_overrides, "transaction_overrides")
        else:
            self.transaction_overrides = {}

        raw_sweep_tickers = parsed.get("core_sweep_tickers")
        if isinstance(raw_sweep_tickers, list):
            for t in raw_sweep_tickers:
                if not _is_mapping_scalar(t):
                    _warn_non_scalar_mapping_entry("core_sweep_tickers", t)
            self.core_sweep_tickers = {
                _clean_ticker(str(t)) for t in raw_sweep_tickers
                if _is_mapping_scalar(t) and _clean_ticker(str(t))
            }
        else:
            self.core_sweep_tickers = set()

    def resolve_account(
        self,
        firm_name: str,
        account_name: str,
        account_id: Optional[str] = None,
        account_type: str = "bank",
        **kwargs: Any,
    ) -> str:
        """Resolve Beancount account name using overrides or slugification."""
        actual_type = kwargs.get("acct_type", account_type)
        # Check explicit overrides by account_id, composite firm + account_name, then account_name
        if account_id and str(account_id) in self.accounts:
            return self.accounts[str(account_id)]
        composite_key = f"{firm_name}: {account_name}"
        if composite_key in self.accounts:
            return self.accounts[composite_key]
        if account_name and account_name in self.accounts:
            return self.accounts[account_name]

        return slugify_account_name(firm_name, account_name, actual_type, is_asset=kwargs.get("is_asset"))

    def resolve_category_or_payee(
        self,
        category: Optional[str] = None,
        description: Optional[str] = None,
        is_spending: bool = True,
        is_income: bool = False,
        category_id: Optional[Union[str, int]] = None,
        transaction_type: Optional[str] = None,
        memo: Optional[str] = None,
        tx_id: Optional[Union[str, int]] = None,
        investment_type: Optional[str] = None,
    ) -> str:
        """Resolve the offsetting balancing leg for a transaction.

        Order of precedence:
        0. Explicit transaction ID override (tx_id).
        1. Regex payee rules (matching description and memo).
        2. Category name overrides from mapping.
        3. Category ID overrides from mapping.
        4. Transfer detection (transfer/payment keywords in type, category, or description) -> Equity:Transfers.
        5. Income transactions -> Income:Uncategorized.
        6. Spending transactions -> Expenses:Uncategorized.
        7. Default fallback -> Expenses:Uncategorized.
        """
        # 0. Check explicit transaction ID override
        if tx_id is not None and str(tx_id) in self.transaction_overrides:
            return self.transaction_overrides[str(tx_id)]

        combined = f"{description or ''} {memo or ''}".strip()
        desc_clean = clean_api_text(combined)

        # 1. Match regex payee rules first
        for rule in self.regex_rules:
            pattern = rule.get("pattern", "")
            target_acct = rule.get("account", "")
            if pattern and target_acct:
                try:
                    if re.search(pattern, desc_clean):
                        return target_acct
                except re.error as e:
                    logger.warning("Invalid regex rule pattern '%s': %s", pattern, e)

        # 2. Match category name if available
        cat_clean = clean_api_text(category or "")
        if cat_clean and cat_clean in self.categories:
            return self.categories[cat_clean]

        # 3. Match category ID if available
        if category_id is not None and str(category_id) in self.categories:
            return self.categories[str(category_id)]

        # 4. Detect transfers (transfer/payment/cash-move indicators in type/category/memo)
        type_clean = clean_api_text(transaction_type or "").lower()
        inv_type_clean = clean_api_text(investment_type or "").lower()
        desc_lower = desc_clean.lower()
        cat_lower = cat_clean.lower()
        is_transfer = (
            "transfer" in type_clean
            or "transfer" in inv_type_clean
            or "transfer" in cat_lower
            or "transfer" in desc_lower
            or "payment" in type_clean
            or type_clean in ("cash in", "cash out")
            or inv_type_clean in ("cash in", "cash out")
            or cat_lower in ("cash in", "cash out")
            or "contribution" in type_clean
            or "contribution" in inv_type_clean
        )
        if is_transfer:
            return ACCT_EQUITY_TRANSFERS

        # 5. Fallbacks based on transaction type
        if is_income:
            return "Income:Uncategorized"
        if is_spending:
            return "Expenses:Uncategorized"

        return "Expenses:Uncategorized"


def _calculate_account_transaction_totals(
    transactions: Optional[DashboardTransactions],
    mapper: BeancountMapper,
    acct_lookup: Dict[str, Dict[str, Any]],
) -> Dict[str, float]:
    """Calculate accumulated net posting amounts for each primary account across transactions."""
    totals: Dict[str, float] = {}
    if not transactions or not transactions.transactions:
        return totals

    for tx in transactions.transactions:
        aid = str(tx.get("account_id") or "")
        uaid = str(tx.get("user_account_id") or "")
        t_name = tx.get("account_name") or ""

        acct_info = acct_lookup.get(aid) or acct_lookup.get(uaid) or acct_lookup.get(t_name)
        is_asset = acct_info.get("is_asset", True) if acct_info else True
        firm, name, acct_type, resolved_id = _resolve_account_from_tx(
            tx, acct_lookup, custom_sweep_tickers=mapper.core_sweep_tickers
        )

        primary_account = mapper.resolve_account(firm, name, resolved_id, acct_type)
        amount = _safe_positive_float(tx.get("amount"))
        tx_type_clean = clean_api_text(tx.get("transaction_type") or "").strip().lower()
        inv_type_clean = clean_api_text(tx.get("investment_type") or "").strip().lower()
        is_credit = bool(tx.get("is_credit"))
        is_cash_in = bool(tx.get("is_cash_in")) or tx_type_clean == "cash in" or inv_type_clean == "cash in"
        is_income = bool(tx.get("is_income"))
        is_liability = primary_account.startswith("Liabilities") or (not is_asset)

        if is_liability:
            acct_amount = amount if (is_credit or is_cash_in) else -amount
        else:
            acct_amount = amount if (is_credit or is_cash_in or is_income) else -amount

        totals[primary_account] = totals.get(primary_account, 0.0) + acct_amount

    return totals


def _determine_opening_date(
    transactions: Optional[DashboardTransactions] = None,
    balances: Optional[DashboardBalances] = None,
    opening_date: Optional[str] = None,
) -> Optional[str]:
    """Determine initial opening date for baseline holdings lots.

    If an explicit opening_date is provided, use it. Otherwise, look for the earliest
    transaction date and use min("2020-01-01", earliest_date - 1 day) so baseline lots
    strictly precede every trade, clamped to never fall before "2000-01-01" — the date
    every generated account ``open`` directive uses, so an inferred pre-2000 lot would
    otherwise post against an account Beancount considers not yet open. If no
    transactions exist but balances exist, fallback to "2020-01-01".
    """
    if opening_date:
        return opening_date

    if transactions and transactions.transactions:
        tx_dates = [
            t.get("transaction_date") or t.get("date")
            for t in transactions.transactions
            if (t.get("transaction_date") or t.get("date"))
        ]
        if tx_dates:
            earliest_tx = _offset_date(str(min(tx_dates))[:10], days=-1)
            return max(_ACCOUNT_OPEN_DATE, min("2020-01-01", earliest_tx))
        return "2020-01-01"

    if balances and balances.accounts:
        return "2020-01-01"

    return None


def _clamp_before_earliest_trade(opening: str, transactions: Optional[DashboardTransactions]) -> str:
    """Ensure reconstructed opening lots are dated strictly before the earliest trade.

    A caller-supplied ``opening_date`` later than an included investment trade would
    place the baseline inventory after the reduction that needs it, so the ledger
    could not book the sale. Clamp to the day before the earliest trade instead.
    """
    if not transactions or not transactions.transactions:
        return opening
    trade_dates = [
        str(t.get("transaction_date") or t.get("date"))[:10]
        for t in transactions.transactions
        if t.get("symbol") and (t.get("transaction_date") or t.get("date"))
    ]
    if not trade_dates:
        return opening
    cap = _offset_date(min(trade_dates), days=-1)
    if cap == min(trade_dates):
        # Fallback when date parsing fails.
        return opening
    # Never move the lot before the supported account-open date: postings preceding
    # their account's open directive are rejected by Beancount.
    return max(_ACCOUNT_OPEN_DATE, min(opening, cap))


def _ensure_fifo_booking_method(content: str) -> str:
    """Inject a FIFO ``booking_method`` option into an existing ledger header lacking one.

    Appending the newly supported sale transactions (whose reductions carry an
    empty ``{}`` cost spec) to a ledger generated by an earlier release — one
    written before FIFO was emitted — would otherwise fail: Beancount's strict
    default booking rejects an ambiguous reduction when a symbol has multiple
    open lots. The option is placed next to any existing ``option`` directives so
    the header stays readable; Beancount applies booking globally regardless of
    position. Content already declaring ``FIFO`` is returned unchanged; an
    existing *incompatible* method (e.g. ``STRICT``, under which the appended
    ``{}`` reductions remain ambiguous) is rewritten to ``FIFO`` rather than
    duplicated.
    """
    booking_re = re.compile(r'option\s+"booking_method"\s+"([^"]*)"')
    existing = booking_re.search(content)
    if existing:
        if existing.group(1) == "FIFO":
            return content
        return booking_re.sub('option "booking_method" "FIFO"', content, count=1)
    option_line = 'option "booking_method" "FIFO"\n'
    lines = content.splitlines(keepends=True)
    insert_at: Optional[int] = None
    for i, line in enumerate(lines):
        if line.lstrip().startswith('option "'):
            insert_at = i + 1
    if insert_at is not None:
        lines.insert(insert_at, option_line)
        return "".join(lines)
    # No existing option directives — prepend so the option precedes any usage.
    return option_line + content


def _is_bean_name(name: str) -> bool:
    """True for a ``*.bean`` name: case-insensitive on Windows, case-sensitive elsewhere."""
    return (name.lower() if os.name == "nt" else name).endswith(".bean")


def _prepare_ledger_path(filepath: Union[str, Path], *, is_dir: bool) -> Path:
    """Resolve and validate a user-supplied ledger path before any write.

    Guards against path-injection: rejects embedded NUL bytes in the raw input
    and refuses to follow a symlink at the resolved location (which could redirect
    the write outside the intended target). Returns the resolved absolute path.
    """
    raw = str(filepath)
    if "\x00" in raw:
        raise ValueError("Ledger path must not contain NUL bytes.")
    expanded = Path(filepath).expanduser()
    # Inspect the user-supplied location for a symlink *before* resolving it.
    # ``Path.resolve()`` follows symlinks, so a check on the resolved path can
    # never see one — the link has already been dereferenced to its target.
    # A symlinked target could redirect the write outside the intended path,
    # so refuse it up front, then return the resolved absolute path. A Windows
    # junction redirects just like a symlink but ``is_symlink()`` misses it,
    # so ``is_link_like_path`` checks for both.
    if is_link_like_path(expanded):
        kind = "directory" if is_dir else "target file"
        raise ValueError(f"Refusing to write to symlinked {kind}: {expanded}")
    # A symlink anywhere in the parent chain can redirect the write outside the
    # intended location just as a symlinked leaf can; ``resolve()`` would follow
    # it silently. Reject every symlinked parent before resolving, matching the
    # CLI's ``_safe_output_path`` guard.
    for parent in expanded.parents:
        if is_link_like_path(parent):
            raise ValueError(f"Refusing to write to path inside symlinked directory: {expanded}")
    return expanded.resolve()


def _contained_child_path(base: Path, filename: str) -> Path:
    """Return ``base/filename`` after proving the result stays inside ``base``.

    Path-traversal sanitizer for ledger component writes: ``filename`` is reduced
    to its final component (so ``../`` segments or absolute names cannot climb
    out), and the fully resolved candidate must remain under the resolved base
    directory — which also refuses a symlinked leaf pointing elsewhere.
    """
    if "\x00" in filename:
        raise ValueError("Ledger component filename must not contain NUL bytes.")
    name = os.path.basename(filename)
    if name in ("", ".", ".."):
        raise ValueError(f"Invalid ledger component filename: {filename!r}")
    base_real = os.path.realpath(base)
    candidate = os.path.realpath(os.path.join(base_real, name))
    if os.path.dirname(candidate) != base_real:
        raise ValueError(f"Refusing ledger write outside destination directory: {filename!r}")
    return Path(candidate)


def _verify_not_symlink(p: Path) -> None:
    """Refuse to write through a symlinked ledger component file."""
    if p.is_symlink():
        raise ValueError(f"Refusing to write to symlinked ledger target: {p}")


def _strip_bean_header(text: str) -> str:
    """Return ``text`` with its leading comment header (up to the first blank line) removed."""
    body_start = text.find("\n\n")
    return text[body_start + 2:] if body_start != -1 else text


# Body of a Beancount double-quoted string on one line, honouring ``\\`` and
# ``\"`` escapes so an escaped quote never ends the match early.
_BEAN_STRING_BODY = r'(?:[^"\\\n]|\\.)'

# ``empower_id`` metadata as ``_emit_tx_header`` writes it: an indented
# metadata line under a transaction. The captured value is still escaped.
_EMPOWER_ID_META_RE = re.compile(
    r'^[ \t]+empower_id:[ \t]*"(' + _BEAN_STRING_BODY + r'+)"', re.MULTILINE
)

# The persisted window boundary exactly as ``generate_holdings_bean`` writes it:
# a whole comment line ``;; empower_window_start: <date>``. Payees and
# narrations are single-line quoted strings, so text inside a transaction can
# never form this line.
_WINDOW_START_LINE_RE = re.compile(
    r"^[ \t]*;+[ \t]*" + re.escape(_WINDOW_START_MARKER) + r":[ \t]*(\S+)[ \t\r]*$",
    re.MULTILINE,
)

# Header of a transaction directive: date, ``*`` flag, quoted payee and narration.
_TXN_HEADER_RE = re.compile(
    r'^[ \t]*(\d{4}-\d{2}-\d{2})[ \t]+\*[ \t]+"(' + _BEAN_STRING_BODY + r'*)"'
    r'[ \t]+"(' + _BEAN_STRING_BODY + r'*)"',
    re.MULTILINE,
)

# ``_append_shortfall_reconciliation`` writes payee ``"<firm> Snapshot Shortfall
# Reconciliation"`` and narration ``"<TICKER> Deficit Floor Adjustment"``.
_RECONCILIATION_PAYEE_SUFFIX = "Snapshot Shortfall Reconciliation"
_RECONCILIATION_NARRATION_SUFFIX = " Deficit Floor Adjustment"


def _existing_empower_ids(text: str) -> Set[str]:
    """Return the ``empower_id`` metadata values in ``text``, in their escaped on-disk form."""
    return set(_EMPOWER_ID_META_RE.findall(text))


def _is_shortfall_reconciliation_block(block: str) -> bool:
    """Whether ``block``'s transaction header is one the exporter wrote as a shortfall reconciliation.

    Only the header's payee suffix and narration suffix identify it, so an
    institution name or narration that merely contains the phrase (for example
    an opening lot ``"<phrase> Securities Portfolio Snapshot"``) does not.
    """
    header = _TXN_HEADER_RE.search(block)
    if not header:
        return False
    payee, narration = header.group(2), header.group(3)
    return payee.endswith(_RECONCILIATION_PAYEE_SUFFIX) and narration.endswith(
        _RECONCILIATION_NARRATION_SUFFIX
    )


def _build_delta_transactions(
    transactions: DashboardTransactions,
    existing_ids: Set[str],
) -> Optional[DashboardTransactions]:
    """Build a container of transactions whose ids are not already present, or None if none are new.

    ``existing_ids`` holds ids as read back from the ledger, i.e. in the escaped
    form ``_emit_tx_header`` writes (see :func:`_existing_empower_ids`), so each
    incoming id is escaped the same way before comparing. A transaction whose
    id escapes to an empty string is never treated as a duplicate.
    """
    new_txs = []
    for t in transactions.transactions:
        escaped_id = _escape_beancount_string(str(t.get("user_transaction_id") or ""))
        if not escaped_id or escaped_id not in existing_ids:
            new_txs.append(t)
    if not new_txs:
        return None
    return DashboardTransactions(
        start_date=transactions.start_date,
        end_date=transactions.end_date,
        total_transactions=len(new_txs),
        money_in=transactions.money_in,
        money_out=transactions.money_out,
        net_cashflow=transactions.net_cashflow,
        transactions=new_txs,
    )


def _offset_date(date_str: str, days: int = 0) -> str:
    """Offset a date string by the given number of days, returning the original on parse error.

    Args:
        date_str: ISO format date string (YYYY-MM-DD).
        days: Number of days to add (negative to subtract).

    Returns:
        Offset date as ISO string, or the original date_str if parsing fails.
    """
    try:
        d = datetime.date.fromisoformat(date_str)
        return (d + datetime.timedelta(days=days)).isoformat()
    except (TypeError, ValueError):
        return date_str


def _reconciliation_date(snapshot_date: str) -> str:
    """Return the day after ``snapshot_date`` on which a shortfall reconciliation posts."""
    return _offset_date(snapshot_date, days=1)


class BeancountGenerator:
    """Generates Beancount directives and ledger files from Empower data models."""

    def __init__(self, mapper: Optional[BeancountMapper] = None):
        self.mapper = mapper or BeancountMapper()

    def _validate_inputs(
        self,
        balances: Optional[DashboardBalances] = None,
        holdings: Optional[DashboardHoldings] = None,
        transactions: Optional[DashboardTransactions] = None,
        opening_date: Optional[str] = None,
    ) -> None:
        """Fail closed on mapping targets or dates that would be emitted as unsafe ledger syntax."""
        self.mapper.validate_targets()
        _validate_ledger_dates(balances, holdings, transactions, opening_date)

    def generate_main_bean(self, additional_includes: Optional[List[str]] = None) -> str:
        """Generate the root main.bean linking modular components."""
        lines = [
            ";; ==============================================================================\n",
            ";; Empower Personal Dashboard - Root Beancount Ledger\n",
            ";; ==============================================================================\n\n",
            'option "title" "Empower Personal Dashboard Ledger"\n',
            'option "operating_currency" "USD"\n',
            'option "booking_method" "FIFO"\n',
            'option "render_commas" "TRUE"\n\n',
            'plugin "beancount.plugins.auto_accounts"\n\n',
            ';; Fava Web Dashboard Display Configuration\n',
            '1970-01-01 custom "fava-option" "invert-income-liabilities-equity" "true"\n',
            '1970-01-01 custom "fava-option" "locale" "en_US"\n\n',
            'include "accounts.bean"\n',
            'include "balances.bean"\n',
            'include "holdings.bean"\n',
            'include "prices.bean"\n',
            'include "transactions.bean"\n',
        ]
        if additional_includes:
            for inc in sorted(set(additional_includes)):
                lines.append(f"include {_quote_beancount_string(inc, 'include filename')}\n")
        return "".join(lines)

    def generate_accounts_bean(
        self,
        balances: Optional[DashboardBalances] = None,
        holdings: Optional[DashboardHoldings] = None,
        transactions: Optional[DashboardTransactions] = None,
        include_pads: bool = True,
    ) -> str:
        """Generate account open and pad directives across all provided datasets."""
        self._validate_inputs(balances, holdings, transactions)
        lines = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Account Declarations\n"
            ";; ==============================================================================\n\n"
            ";; Standard Equity & Suspense Accounts\n"
            "2000-01-01 open Equity:Opening-Balances USD\n"
            "2000-01-01 open Equity:Transfers USD\n"
            "2000-01-01 open Expenses:Uncategorized USD\n"
            "2000-01-01 open Expenses:Fees USD\n"
            "2000-01-01 open Income:Uncategorized USD\n"
            "2000-01-01 open Income:CapitalGains\n"
            "2000-01-01 open Income:Dividends USD\n\n"
            ";; Linked Institution Accounts & Pads\n"
        ]

        seen_accounts: Set[str] = {
            "Equity:Opening-Balances",
            ACCT_EQUITY_TRANSFERS,
            "Expenses:Uncategorized",
            "Expenses:Fees",
            "Income:Uncategorized",
            "Income:CapitalGains",
            "Income:Dividends",
        }
        acct_lookup = _build_account_lookup(balances)
        commodity_accounts = self._collect_commodity_accounts(holdings, acct_lookup)
        if transactions and transactions.transactions:
            commodity_accounts |= self._collect_commodity_tx_accounts(transactions, acct_lookup)

        # 1. Accounts from balances
        self._open_accounts_from_balances(
            balances, commodity_accounts, seen_accounts, lines, include_pads
        )
        # 2. Accounts from holdings
        self._open_accounts_from_holdings(
            holdings, acct_lookup, seen_accounts, lines, include_pads
        )
        # 3. Accounts from transactions
        self._open_accounts_from_transactions(
            transactions, acct_lookup, commodity_accounts, seen_accounts, lines
        )
        # 4 & 5. Custom/regex mapped accounts and transaction-derived categories
        self._open_custom_and_regex_accounts(seen_accounts, lines)
        self._open_category_accounts_from_transactions(transactions, seen_accounts, lines)

        return "".join(lines)

    def _collect_commodity_accounts(
        self,
        holdings: Optional[DashboardHoldings],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Set[str]:
        """Resolve the set of Beancount accounts that hold investment commodities."""
        commodity_accounts: Set[str] = set()
        if holdings and holdings.holdings:
            for h in holdings.holdings:
                firm, acct_name, acct_type, acct_id = _resolve_account_from_holding(h, acct_lookup)
                commodity_accounts.add(
                    self.mapper.resolve_account(firm, acct_name, acct_id, acct_type, is_asset=True)
                )
        return commodity_accounts

    def _open_accounts_from_balances(
        self,
        balances: Optional[DashboardBalances],
        commodity_accounts: Set[str],
        seen_accounts: Set[str],
        lines: List[str],
        include_pads: bool,
    ) -> None:
        if not (balances and balances.accounts):
            return
        for acct in balances.accounts:
            firm, name, acct_id, acct_type, curr, raw_bal = _balance_account_fields(acct)

            b_account = self.mapper.resolve_account(firm, name, acct_id, acct_type)
            if b_account in seen_accounts:
                continue
            seen_accounts.add(b_account)
            if b_account in commodity_accounts or _is_investment_account_type(acct_type):
                lines.append(f"2000-01-01 open {b_account}\n")
            else:
                _validate_currency(curr, f"balances account {acct_id!r:.40}")
                lines.append(f"2000-01-01 open {b_account} {curr}\n")
            if abs(raw_bal) > 0.001 and include_pads:
                lines.append(f"2000-01-01 pad {b_account} {ACCT_OPENING_BALANCES}\n")

    def _open_accounts_from_holdings(
        self,
        holdings: Optional[DashboardHoldings],
        acct_lookup: Dict[str, Dict[str, Any]],
        seen_accounts: Set[str],
        lines: List[str],
        include_pads: bool,
    ) -> None:
        if not (holdings and holdings.holdings):
            return
        for h in holdings.holdings:
            firm, name, acct_type, acct_id = _resolve_account_from_holding(h, acct_lookup)
            b_account = self.mapper.resolve_account(firm, name, acct_id, acct_type, is_asset=True)
            if b_account in seen_accounts:
                continue
            seen_accounts.add(b_account)
            lines.append(f"2000-01-01 open {b_account}\n")
            if include_pads:
                lines.append(f"2000-01-01 pad {b_account} {ACCT_OPENING_BALANCES}\n")

    def _collect_commodity_tx_accounts(
        self,
        transactions: DashboardTransactions,
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Set[str]:
        """Resolve transaction accounts that receive commodity (ticker) postings."""
        commodity_tx_accounts: Set[str] = set()
        custom_sweep_tickers = self.mapper.core_sweep_tickers
        for tx in transactions.transactions:
            if not _is_commodity_trade_tx(tx, custom_sweep_tickers=custom_sweep_tickers):
                continue
            firm, name, acct_type, resolved_id = _resolve_account_from_tx(
                tx, acct_lookup, custom_sweep_tickers=custom_sweep_tickers
            )
            commodity_tx_accounts.add(
                self.mapper.resolve_account(firm, name, resolved_id, acct_type)
            )
        return commodity_tx_accounts

    def _open_accounts_from_transactions(
        self,
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
        commodity_accounts: Set[str],
        seen_accounts: Set[str],
        lines: List[str],
    ) -> None:
        if not (transactions and transactions.transactions):
            return
        commodity_tx_accounts = self._collect_commodity_tx_accounts(transactions, acct_lookup)
        custom_sweep_tickers = self.mapper.core_sweep_tickers
        for tx in transactions.transactions:
            firm, name, acct_type, resolved_id = _resolve_account_from_tx(
                tx, acct_lookup, custom_sweep_tickers=custom_sweep_tickers
            )
            b_account = self.mapper.resolve_account(firm, name, resolved_id, acct_type)
            if b_account in seen_accounts:
                continue
            seen_accounts.add(b_account)
            # Investment accounts may hold ticker commodities, so leave them
            # currency-unconstrained; cash-only accounts stay USD.
            if (
                b_account in commodity_accounts
                or b_account in commodity_tx_accounts
                or _is_investment_account_type(acct_type)
            ):
                lines.append(f"2000-01-01 open {b_account}\n")
            else:
                lines.append(f"2000-01-01 open {b_account} USD\n")

    def _open_custom_and_regex_accounts(
        self,
        seen_accounts: Set[str],
        lines: List[str],
    ) -> None:
        """Open custom mapped accounts, categories, and regex rule accounts."""
        for custom_acct in self.mapper.accounts.values():
            if custom_acct not in seen_accounts:
                seen_accounts.add(custom_acct)
                lines.append(f"2000-01-01 open {custom_acct}\n")

        for cat_acct in self.mapper.categories.values():
            if cat_acct not in seen_accounts:
                seen_accounts.add(cat_acct)
                lines.append(f"2000-01-01 open {cat_acct}\n")

        for r in self.mapper.regex_rules:
            r_acct = r.get("account")
            if r_acct and r_acct not in seen_accounts:
                seen_accounts.add(r_acct)
                lines.append(f"2000-01-01 open {r_acct}\n")

    def _open_category_accounts_from_transactions(
        self,
        transactions: Optional[DashboardTransactions],
        seen_accounts: Set[str],
        lines: List[str],
    ) -> None:
        """Open category / balancing accounts resolved from transactions."""
        if not (transactions and transactions.transactions):
            return
        for tx in transactions.transactions:
            cat_acct = self.mapper.resolve_category_or_payee(
                category=tx.get("category") or tx.get("category_name"),
                description=tx.get("description"),
                is_spending=bool(tx.get("is_spending", False)),
                is_income=bool(tx.get("is_income", False)),
                category_id=tx.get("category_id"),
                transaction_type=tx.get("transaction_type"),
                memo=tx.get("original_description"),
                tx_id=tx.get("user_transaction_id"),
                investment_type=tx.get("investment_type"),
            )
            if cat_acct and cat_acct not in seen_accounts:
                seen_accounts.add(cat_acct)
                lines.append(f"2000-01-01 open {cat_acct}\n")

    def generate_balances_bean(
        self,
        balances: Optional[DashboardBalances] = None,
        holdings: Optional[DashboardHoldings] = None,
        transactions: Optional[DashboardTransactions] = None,
        existing_content: Optional[str] = None,
    ) -> str:
        """Generate balance assertions for cash, liabilities, and investment commodities."""
        self._validate_inputs(balances, holdings, transactions)
        lines = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Balance Assertions\n"
            ";; ==============================================================================\n\n"
        ]

        acct_lookup = _build_account_lookup(balances)
        commodity_accounts = self._collect_commodity_accounts(holdings, acct_lookup)
        # ``empower --transactions --beancount`` fetches balances but not holdings,
        # so holdings-derived commodity accounts are empty. Investment transactions
        # still create security lots in those accounts, whose reported balance is
        # portfolio value, not USD cash. Fold in the transaction-derived commodity
        # accounts so their value is asserted as units below rather than double-
        # counted as a cash assertion here.
        if transactions and transactions.transactions:
            commodity_accounts |= self._collect_commodity_tx_accounts(transactions, acct_lookup)

        self._emit_cash_liability_assertions(
            balances, transactions, acct_lookup, commodity_accounts, lines
        )
        reconciled_keys = self._shortfall_reconciled_keys(
            holdings, transactions, acct_lookup, existing_content=existing_content,
        )
        self._emit_commodity_unit_assertions(holdings, acct_lookup, lines, reconciled_keys)

        return "".join(lines)

    def _emit_cash_liability_assertions(
        self,
        balances: Optional[DashboardBalances],
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
        commodity_accounts: Set[str],
        lines: List[str],
    ) -> None:
        """Emit cash and liability balance assertions (and corrective pads)."""
        if not (balances and balances.accounts):
            return
        tx_totals = (
            _calculate_account_transaction_totals(transactions, self.mapper, acct_lookup)
            if transactions
            else {}
        )
        as_of = balances.as_of_date
        lines.append(f";; Cash & Liability Balances (as of {as_of})\n")
        for acct in balances.accounts:
            firm, name, acct_id, acct_type, curr, raw_bal = _balance_account_fields(acct)
            is_asset = acct.get("is_asset", True)

            b_account = self.mapper.resolve_account(firm, name, acct_id, acct_type)
            # If account holds commodities, its total balance is portfolio value rather than USD cash.
            # Commodity positions are asserted separately below to avoid double-counting.
            if b_account in commodity_accounts:
                continue

            # In Beancount, liabilities (credit cards, loans, mortgages) are represented as negative balances
            bal_amt = raw_bal if is_asset else -abs(raw_bal)
            accumulated = tx_totals.get(b_account, 0.0) if transactions else 0.0
            diff = bal_amt - accumulated
            _validate_currency(curr, f"balances account {acct_id!r:.40}")
            if abs(diff) > 0.005:
                lines.append(f"2020-01-01 pad {b_account} {ACCT_OPENING_BALANCES}\n")
            lines.append(f"{as_of} balance {b_account} {bal_amt:.2f} {curr}\n")

    def _shortfall_reconciled_keys(
        self,
        holdings: Optional[DashboardHoldings],
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
        existing_content: Optional[str] = None,
    ) -> Set[Tuple[str, str]]:
        """Return the (b_account, ticker) keys that have a shortfall reconciliation on D+1.

        Shares :meth:`_plan_holding_action` with :meth:`_emit_snapshot_lots` so
        a position's balance assertion is delayed to D+2 if and only if a
        shortfall reconciliation actually posts on D+1 (either newly emitted by
        this export or already present in ``existing_content`` for this snapshot
        date). When a later append requires no new reconciliation on D+1, its
        assertion stays at D+1 so subsequent D+1 trades do not invalidate it.
        """
        reconciled: Set[Tuple[str, str]] = set()
        if not (transactions and transactions.transactions):
            return reconciled
        if not (holdings and holdings.holdings and holdings.as_of_date):
            return reconciled
        existing_state = self._parse_existing_holdings_state(existing_content)
        net_buys, net_buy_meta = self._compute_net_buys(transactions, acct_lookup)
        aggregated = self._aggregate_snapshot_holdings(holdings, acct_lookup)
        lot_date = self._resolve_lot_date(holdings, None, transactions, None)
        trade_events = self._index_trade_events(transactions, acct_lookup)
        for key, pos in aggregated.items():
            plan = self._plan_holding_action(
                pos,
                transactions,
                net_buys,
                net_buy_meta,
                existing_state,
                lot_date,
                holdings.as_of_date,
                acct_lookup,
                trade_events=trade_events,
            )
            if plan and plan["has_reconciliation_on_d_plus_1"]:
                reconciled.add(key)
        return reconciled

    def _emit_commodity_unit_assertions(
        self,
        holdings: Optional[DashboardHoldings],
        acct_lookup: Dict[str, Dict[str, Any]],
        lines: List[str],
        reconciled_keys: Optional[Set[Tuple[str, str]]] = None,
    ) -> None:
        """Emit aggregated per-(account, ticker) commodity unit balance assertions.

        Beancount evaluates balance directives at the beginning of the day, so a
        trade dated on ``as_of`` has not yet posted when an assertion dated
        ``as_of`` is checked. Asserting the snapshot on the following day (D+1)
        therefore counts all same-day activity — the date used for an ordinary
        position.

        Only a position carrying a deficit-floor shortfall reconciliation (which
        posts on D+1, after same-day activity) has its assertion pushed one more
        day forward (D+2) so the reconciliation is applied before the balance is
        checked. Delaying *every* assertion to D+2 would make an unreconciled
        position wrongly absorb a genuine D+1 trade in that commodity, which on
        append invalidates the preserved assertion.
        """
        if not (holdings and holdings.holdings):
            return
        reconciled_keys = reconciled_keys or set()
        as_of = holdings.as_of_date
        next_day = _offset_date(as_of, days=1)
        reconciled_day = _offset_date(as_of, days=2)
        lines.append(
            f"\n;; Investment Commodity Unit Balances (snapshot as of {as_of}, "
            f"asserted D+1 — or D+2 for a position with a shortfall reconciliation)\n"
        )
        # Aggregate positions by (b_account, ticker) to avoid duplicate conflicting balance assertions
        holding_units: Dict[Tuple[str, str], float] = {}
        for h in holdings.holdings:
            ticker = _clean_ticker(h.get("ticker"))
            qty = _safe_float(h.get("quantity"))
            # A short position reports a negative quantity; assert it as-is so the
            # reconstructed inventory is checked end to end. Only a ticker-less or
            # zero-rounding row is skipped.
            if not ticker or abs(qty) < 1e-9:
                continue
            firm, acct_name, acct_type, acct_id = _resolve_account_from_holding(h, acct_lookup)
            b_account = self.mapper.resolve_account(firm, acct_name, acct_id, account_type=acct_type, is_asset=True)
            holding_units[(b_account, ticker)] = holding_units.get((b_account, ticker), 0.0) + qty

        for (b_account, ticker), total_qty in sorted(holding_units.items()):
            # Skip aggregates that cancel to zero at six-decimal precision: the
            # opening-lot emitter uses the same rounding rule, so asserting a
            # commodity whose lot was not created would fail the ledger. Negative
            # (short) aggregates are asserted as negative unit balances.
            if round(total_qty, 6) == 0:
                continue
            assert_date = reconciled_day if (b_account, ticker) in reconciled_keys else next_day
            lines.append(f"{assert_date} balance {b_account} {_format_quantity(total_qty)} {ticker}\n")

    def generate_prices_bean(
        self,
        holdings: Optional[DashboardHoldings] = None,
    ) -> str:
        """Generate price directives for investment commodities."""
        _validate_ledger_dates(holdings=holdings)
        lines = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Commodity Price Points\n"
            ";; ==============================================================================\n\n"
        ]

        if holdings and holdings.holdings:
            as_of = holdings.as_of_date
            seen_tickers: Set[str] = set()
            for h in holdings.holdings:
                ticker = _clean_ticker(h.get("ticker"))
                price = _safe_float(h.get("price"))
                if ticker and price > 0 and ticker not in seen_tickers:
                    seen_tickers.add(ticker)
                    lines.append(f"{as_of} price {ticker} {_format_price(price)} USD\n")

        return "".join(lines)

    @staticmethod
    def _guard_window_not_broadened(existing_content: Optional[str], lot_date: str) -> None:
        """Reject an append whose opening lot predates the persisted window start.

        The holdings section records its earliest reconstructed window boundary in
        a ``;; empower_window_start: <date>`` marker. When appending, a new opening
        lot dated before that boundary would broaden the window into the past, but
        the already-exported opening lot is never revised — so the historical
        inventory would be inconsistent. Such an append is rejected. Only that
        whole comment line counts: the same text inside a payee or narration is
        ignored, so transaction descriptions cannot move the boundary.

        The marker lives in the header, which ``_strip_bean_header`` removes from
        every appended body, so a ``holdings.bean`` first written by an older
        release (or by a prior append) never carries it. When it is absent we fall
        back to the earliest existing opening-lot date (directives posting to
        ``Equity:Opening-Balances``), so the guard still rejects a
        backward-broadening append instead of silently permitting it.
        """
        if not existing_content:
            return
        m = _WINDOW_START_LINE_RE.search(existing_content)
        if m:
            prior_start = m.group(1).strip()
        else:
            # No marker (legacy file, or a body stripped of its header): derive the
            # earliest existing *opening-lot* date instead. Restrict to blocks
            # carrying ``empower_holding:`` (excluding shortfall reconciliations)
            # so cash ``pad ... Equity:Opening-Balances`` directives in single-file
            # ledgers or later snapshot/price directives are not mistaken for the
            # reconstructed window boundary.
            opening_dates = [
                block_match.group(1)
                for block in re.split(r"\n\s*\n", existing_content)
                if (
                    ACCT_OPENING_BALANCES in block
                    and "empower_holding:" in block
                    and not _is_shortfall_reconciliation_block(block)
                )
                for block_match in [re.search(r"^\s*(\d{4}-\d{2}-\d{2})\s+\*", block, re.MULTILINE)]
                if block_match
            ]
            if not opening_dates:
                return
            prior_start = min(opening_dates)
        # ISO ``YYYY-MM-DD`` dates compare chronologically under a lexical compare.
        if lot_date and prior_start and lot_date < prior_start:
            raise LedgerAppendError(
                f"Refusing to append: opening lot date {lot_date!r} predates the "
                f"previously exported window start {prior_start!r}. Broadening the "
                f"window into the past would leave the existing opening lot stale; "
                f"regenerate the ledger instead of appending."
            )

    @staticmethod
    def _parse_reconciliation_postings(block: str) -> Tuple[float, float]:
        """Extract (long_disposed, short_adj) quantities from a shortfall reconciliation block."""
        long_disposed = 0.0
        short_adj = 0.0
        for line_match in re.finditer(
            r"^\s+(?:Assets|Liabilities):[^\s]+\s+(-?\d+(?:\.\d+)?)\s+[A-Z0-9.\-]+([^\n]*)",
            block,
            re.MULTILINE,
        ):
            qty_val = _safe_float(line_match.group(1))
            rest = line_match.group(2) or ""
            if "{}" in rest:
                long_disposed += abs(qty_val)
            else:
                short_adj += qty_val
        return long_disposed, short_adj

    @staticmethod
    def _parse_existing_holdings_state(
        existing_content: Optional[str],
    ) -> Tuple[
        Set[str],
        Dict[str, float],
        Dict[str, List[Tuple[str, float, float]]],
        Dict[str, str],
    ]:
        """Parse existing opening lots, shortfall reconciliations, and balance assertion dates."""
        existing_keys: Set[str] = set()
        existing_opening_qty: Dict[str, float] = {}
        existing_reconciliations: Dict[str, List[Tuple[str, float, float]]] = {}
        latest_balance_dates: Dict[str, str] = {}
        if not existing_content:
            return existing_keys, existing_opening_qty, existing_reconciliations, latest_balance_dates

        for match in re.finditer(
            r"^\s*(\d{4}-\d{2}-\d{2})\s+balance\s+(\S+)\s+-?\d+(?:\.\d+)?\s+([A-Z0-9.\-]+)\b",
            existing_content,
            re.MULTILINE,
        ):
            bal_date, b_acct, ticker = match.group(1), match.group(2), match.group(3)
            tag = f"{b_acct}:{ticker}"
            if bal_date > latest_balance_dates.get(tag, ""):
                latest_balance_dates[tag] = bal_date

        for block in re.split(r"\n\s*\n", existing_content):
            tag_match = re.search(r'empower_holding:\s*"([^"]+)"', block)
            if not tag_match:
                continue
            tag = tag_match.group(1)
            existing_keys.add(tag)
            date_match = re.search(r"^\s*(\d{4}-\d{2}-\d{2})\s+\*", block, re.MULTILINE)
            if not date_match:
                continue
            posting_date = date_match.group(1)
            if _is_shortfall_reconciliation_block(block):
                long_disposed, short_adj = BeancountGenerator._parse_reconciliation_postings(block)
                if round(long_disposed, 6) > 0 or round(abs(short_adj), 6) > 0:
                    existing_reconciliations.setdefault(tag, []).append(
                        (posting_date, long_disposed, short_adj)
                    )
                continue
            qty_match = re.search(
                r"^\s+(?:Assets|Liabilities):[^\s]+\s+(-?\d+(?:\.\d+)?)\s+[A-Z0-9.\-]+",
                block,
                re.MULTILINE,
            )
            if qty_match:
                qty_val = _safe_float(qty_match.group(1))
                existing_opening_qty[tag] = existing_opening_qty.get(tag, 0.0) + qty_val

        return existing_keys, existing_opening_qty, existing_reconciliations, latest_balance_dates

    def generate_holdings_bean(
        self,
        holdings: Optional[DashboardHoldings] = None,
        balances: Optional[DashboardBalances] = None,
        existing_content: Optional[str] = None,
        opening_date: Optional[str] = None,
        *,
        transactions: Optional[DashboardTransactions] = None,
    ) -> str:
        """Generate investment positions with lot cost-basis and price tracking.

        When appending to an existing holdings section, the previously exported
        window-start boundary is honoured: an append whose opening lot predates it
        broadens the window into the past, which would leave the already-written
        opening lot stale. That is rejected with :class:`LedgerAppendError` rather
        than silently producing an inconsistent historical inventory.
        """
        # Must reconstruct opening lots for fully-sold positions even if the holdings
        # snapshot is empty, or sells will reduce an empty inventory and the ledger
        # will fail to load. The emit helpers therefore run regardless of holdings.
        self._validate_inputs(balances, holdings, transactions, opening_date)
        lot_date = self._resolve_lot_date(holdings, opening_date, transactions, balances)

        self._guard_window_not_broadened(existing_content, lot_date)

        lines = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Portfolio Holdings & Lots\n"
            ";; " + _WINDOW_START_MARKER + ": " + lot_date + "\n"
            ";; ==============================================================================\n\n"
        ]

        acct_lookup = _build_account_lookup(balances)

        (
            existing_keys,
            existing_opening_qty,
            existing_reconciliations,
            latest_balance_dates,
        ) = self._parse_existing_holdings_state(existing_content)

        net_buys, net_buy_meta = self._compute_net_buys(transactions, acct_lookup)
        aggregated_holdings = self._aggregate_snapshot_holdings(holdings, acct_lookup)

        snapshot_date = holdings.as_of_date if holdings else None
        self._emit_snapshot_lots(
            aggregated_holdings, net_buys, net_buy_meta, transactions, existing_keys,
            lot_date, snapshot_date, lines,
            existing_opening_qty=existing_opening_qty,
            existing_reconciliations=existing_reconciliations,
            latest_balance_dates=latest_balance_dates,
            acct_lookup=acct_lookup,
        )
        self._emit_reconstructed_opening_lots(
            net_buys, net_buy_meta, aggregated_holdings, existing_keys, lot_date, transactions, lines
        )

        return "".join(lines)

    def _resolve_lot_date(
        self,
        holdings: Optional[DashboardHoldings],
        opening_date: Optional[str],
        transactions: Optional[DashboardTransactions],
        balances: Optional[DashboardBalances],
    ) -> str:
        """Determine the dated day used for reconstructed opening lots."""
        effective_opening = opening_date or _determine_opening_date(transactions, balances, None)
        if effective_opening:
            return _clamp_before_earliest_trade(effective_opening, transactions)
        # Date the holdings snapshot a day before the balance assertion date so
        # Beancount's beginning-of-day balance assertion on as_of passes cleanly.
        as_of = holdings.as_of_date if holdings else None
        if as_of:
            return _offset_date(as_of, days=-1)
        return "2020-01-01"

    def _compute_net_buys(
        self,
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Tuple[Dict[Tuple[str, str], float], Dict[Tuple[str, str], Dict[str, Any]]]:
        """Net buy quantity and representative pricing per (account, ticker).

        Returns ``(net_buys, net_buy_meta)``. ``net_buy_meta`` carries the firm
        plus a representative price used to reconstruct synthetic opening lots
        for securities fully sold within the transaction window.
        """
        net_buys: Dict[Tuple[str, str], float] = {}
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if not (transactions and transactions.transactions):
            return net_buys, net_buy_meta

        for tx in transactions.transactions:
            self._accumulate_net_buy(tx, acct_lookup, net_buys, net_buy_meta)

        # Second, chronological pass: record the deepest intermediate inventory
        # deficit per key so a reconstructed opening lot covers a sell-then-buy
        # sequence whose final net is non-negative (see _emit_reconstructed_opening_lots).
        self._accumulate_running_deficit(transactions, acct_lookup, net_buy_meta)

        return net_buys, net_buy_meta

    def _classify_trade(
        self,
        tx: Dict[str, Any],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Optional[Tuple[Tuple[str, str], float, bool, bool, str, float]]:
        """Resolve a trade to ``(key, qty, is_buy, is_sell, firm, price)`` or ``None``.

        ``None`` for non-trades (no ticker, zero quantity, or neither buy nor sell).
        """
        t_ticker = _clean_ticker(tx.get("symbol"))
        tx_qty = _safe_positive_float(tx.get("quantity"))
        if not t_ticker or tx_qty <= 0:
            return None

        tx_type = clean_api_text(tx.get("transaction_type") or "").strip().lower()
        inv_type = clean_api_text(tx.get("investment_type") or "").strip().lower()
        cat_clean = clean_api_text(
            tx.get("category") or tx.get("category_name") or ""
        ).strip().lower()
        tx_price = _safe_positive_float(tx.get("price"))
        desc_clean = _clean_tx_description(tx)
        custom_sweep_tickers = self.mapper.core_sweep_tickers
        is_tx_buy, is_tx_sell = _classify_buy_sell(
            tx_type,
            inv_type,
            t_ticker,
            tx_qty,
            price=tx_price,
            desc_clean=desc_clean,
            cat_clean=cat_clean,
            custom_sweep_tickers=custom_sweep_tickers,
        )
        if not (is_tx_buy or is_tx_sell):
            return None

        tx_firm, tx_acct_name, tx_acct_type, tx_aid = _resolve_account_from_tx(
            tx, acct_lookup, custom_sweep_tickers=custom_sweep_tickers
        )
        tx_b_account = self.mapper.resolve_account(
            tx_firm, tx_acct_name, tx_aid, account_type=tx_acct_type
        )
        # A valid trade may report quantity and amount but omit price. Derive the
        # per-unit price from amount / quantity — mirroring _emit_investment_sell /
        # _emit_investment_buy — so the reconstructed opening lot is costed and a
        # later ``{}`` sale reduction can book against it instead of hitting a bare
        # (uncosted) opening lot.
        if tx_price <= 0:
            tx_amount = _safe_positive_float(tx.get("amount"))
            if tx_amount > 0 and tx_qty > 0:
                tx_price = tx_amount / tx_qty
        return (tx_b_account, t_ticker), tx_qty, is_tx_buy, is_tx_sell, tx_firm, tx_price

    def _accumulate_net_buy(
        self,
        tx: Dict[str, Any],
        acct_lookup: Dict[str, Dict[str, Any]],
        net_buys: Dict[Tuple[str, str], float],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
    ) -> None:
        """Fold a single trade into the net-buys and opening-lot metadata maps."""
        classified = self._classify_trade(tx, acct_lookup)
        if classified is None:
            return
        key, tx_qty, is_tx_buy, is_tx_sell, tx_firm, tx_price = classified
        net_buys[key] = net_buys.get(key, 0.0) + (tx_qty if is_tx_buy else -tx_qty)

        meta = net_buy_meta.setdefault(
            key, {"firm": tx_firm, "buy_price": 0.0, "any_price": 0.0}
        )
        if is_tx_sell:
            # Mark that the baseline opening lot for this key must carry a cost
            # basis so an empty ``{}`` reduction can book against it.
            meta["has_sell"] = True
        self._update_net_buy_meta(meta, tx_price, is_tx_buy)

    def _accumulate_running_deficit(
        self,
        transactions: DashboardTransactions,
        acct_lookup: Dict[str, Dict[str, Any]],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
    ) -> None:
        """Record per-key ``max_deficit`` = the most-negative running inventory.

        Processing trades in chronological order yields the minimum running
        cumulative quantity; its negation is the opening quantity needed so the
        inventory never goes negative, even when the final net is non-negative.
        """
        def _tx_date(tx: Dict[str, Any]) -> str:
            return str(tx.get("transaction_date") or tx.get("date") or "")

        cumulative: Dict[Tuple[str, str], float] = {}
        for tx in sorted(transactions.transactions, key=_tx_date):
            classified = self._classify_trade(tx, acct_lookup)
            if classified is None:
                continue
            key, tx_qty, is_tx_buy, _is_sell, tx_firm, _price = classified
            cumulative[key] = cumulative.get(key, 0.0) + (tx_qty if is_tx_buy else -tx_qty)
            meta = net_buy_meta.setdefault(
                key, {"firm": tx_firm, "buy_price": 0.0, "any_price": 0.0}
            )
            deficit = -cumulative[key]
            if deficit > meta.get("max_deficit", 0.0):
                meta["max_deficit"] = deficit

    @staticmethod
    def _update_net_buy_meta(meta: Dict[str, Any], tx_price: float, is_tx_buy: bool) -> None:
        """Record the first positive price seen (and first buy price) for opening-lot reconstruction."""
        if tx_price <= 0:
            return
        if meta.get("any_price", 0.0) <= 0:
            meta["any_price"] = tx_price
        if is_tx_buy and meta.get("buy_price", 0.0) <= 0:
            meta["buy_price"] = tx_price

    def _aggregate_snapshot_holdings(
        self,
        holdings: Optional[DashboardHoldings],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Dict[Tuple[str, str], Dict[str, Any]]:
        """Aggregate the holdings snapshot by (account, ticker), summing quantities and cost basis."""
        aggregated: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if not (holdings and holdings.holdings):
            return aggregated

        for h in holdings.holdings:
            ticker = _clean_ticker(h.get("ticker"))
            qty = _safe_float(h.get("quantity"))
            # Preserve negative (short) quantities: only a ticker-less row or one
            # whose quantity rounds to zero at the emitted precision is dropped.
            if not ticker or abs(qty) < 1e-9:
                continue
            price = _safe_float(h.get("price"))
            cost_basis = h.get("cost_basis")
            firm, acct_name, acct_type, acct_id = _resolve_account_from_holding(h, acct_lookup)
            b_account = self.mapper.resolve_account(firm, acct_name, acct_id, account_type=acct_type)
            key = (b_account, ticker)
            if key not in aggregated:
                aggregated[key] = {
                    "firm": firm,
                    "b_account": b_account,
                    "ticker": ticker,
                    "quantity": qty,
                    "price": price,
                    "cost_basis": _safe_float(cost_basis) if cost_basis is not None else None,
                }
            else:
                self._merge_holding(aggregated[key], qty, price, cost_basis)
        return {k: v for k, v in aggregated.items() if round(v.get("quantity", 0.0), 6) != 0}

    @staticmethod
    def _merge_holding(agg: Dict[str, Any], qty: float, price: float, cost_basis: Any) -> None:
        """Fold an additional holding row of the same (account, ticker) into an aggregate."""
        agg["quantity"] = agg.get("quantity", 0.0) + qty
        if cost_basis is not None:
            curr_cb = agg.get("cost_basis") or 0.0
            agg["cost_basis"] = curr_cb + _safe_float(cost_basis)
        if price > 0:
            agg["price"] = price

    @staticmethod
    def _calculate_baseline_qty(
        snapshot_qty: float,
        has_tx: bool,
        key: Tuple[str, str],
        net_buys: Dict[Tuple[str, str], float],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
    ) -> Optional[float]:
        """Compute opening baseline quantity for a snapshot position.

        When the position has no in-window trades, its baseline is ``snapshot_qty``
        (positive for long, negative for short). When the position has in-window
        trades, all buy and sell postings use long costed booking syntax
        (``{{cost USD}}`` and ``{}``), so the pre-window opening lot must be a
        non-negative costed floor covering the deepest running deficit
        (``max(snapshot - net_buys, max_deficit, 0.0)`` for longs, or
        ``max(max_deficit, 0.0)`` for shorts); any resulting surplus or ending
        short balance is reconciled on the day after the snapshot.
        """
        if round(snapshot_qty, 6) == 0:
            return None
        has_tx_for_key = has_tx and (key in net_buy_meta or key in net_buys)
        if not has_tx_for_key:
            return snapshot_qty
        max_deficit = net_buy_meta.get(key, {}).get("max_deficit", 0.0)
        if snapshot_qty > 0:
            return max(snapshot_qty - net_buys.get(key, 0.0), max_deficit, 0.0)
        return max(max_deficit, 0.0)

    def _index_trade_events(
        self,
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Dict[Tuple[str, str], List[Tuple[str, int, float]]]:
        """Classify every trade once and group its signed quantity event by (account, ticker).

        Per-position append planning reads from this index so a ledger with P positions
        and T trades costs O(P + T) classifications instead of O(P * T).
        """
        index: Dict[Tuple[str, str], List[Tuple[str, int, float]]] = {}
        if transactions and transactions.transactions:
            for tx in transactions.transactions:
                classified = self._classify_trade(tx, acct_lookup)
                if classified is not None:
                    tx_key, tx_qty, is_tx_buy, _is_sell, _firm, _price = classified
                    tx_date = str(tx.get("transaction_date") or tx.get("date") or "")
                    index.setdefault(tx_key, []).append((tx_date, 0, tx_qty if is_tx_buy else -tx_qty))
        return index

    def _collect_holding_events(
        self,
        key: Tuple[str, str],
        recons: List[Tuple[str, float, float]],
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
        *,
        trade_events: Optional[Dict[Tuple[str, str], List[Tuple[str, int, float]]]] = None,
    ) -> List[Tuple[str, int, float]]:
        """Collect chronological trade and long-reconciliation delta events for a holding."""
        if trade_events is None:
            trade_events = self._index_trade_events(transactions, acct_lookup)
        events: List[Tuple[str, int, float]] = list(trade_events.get(key, ()))
        for r_date, r_long, _r_short in recons:
            if round(r_long, 6) > 0:
                events.append((r_date, 1, -r_long))
        events.sort(key=lambda e: (e[0], e[1]))
        return events

    def _compute_existing_holding_topup(
        self,
        key: Tuple[str, str],
        snapshot_qty: float,
        curr_opening_qty: float,
        recons: List[Tuple[str, float, float]],
        latest_balance_date: str,
        lot_date: str,
        net_buys: Dict[Tuple[str, str], float],
        transactions: Optional[DashboardTransactions],
        acct_lookup: Dict[str, Dict[str, Any]],
        *,
        trade_events: Optional[Dict[Tuple[str, str], List[Tuple[str, int, float]]]] = None,
    ) -> Tuple[float, str]:
        """Compute any post-cutoff opening-lot top-up needed for an existing holding.

        Raises :class:`LedgerAppendError` if the appended transactions introduce
        an inventory deficit before the already-exported snapshot cutoff, since
        backdating a lot before an existing balance assertion would invalidate it.
        """
        events = self._collect_holding_events(
            key, recons, transactions, acct_lookup, trade_events=trade_events,
        )
        last_recon_plus_one = _offset_date(max(r[0] for r in recons), days=1) if recons else ""
        cutoff_date = max(latest_balance_date, last_recon_plus_one)

        running = curr_opening_qty
        min_running = running
        min_before_cutoff = running
        for ev_date, _order, delta in events:
            running += delta
            min_running = min(min_running, running)
            if cutoff_date and ev_date < cutoff_date:
                min_before_cutoff = min(min_before_cutoff, running)

        already_reconciled_long_qty = sum(r_long for _, r_long, _ in recons)
        ending_without_topup = (
            curr_opening_qty + net_buys.get(key, 0.0) - already_reconciled_long_qty
        )
        target_long_end = max(snapshot_qty, 0.0)
        topup_qty = max(target_long_end - ending_without_topup, -min_running, 0.0)

        pre_cutoff_deficit = bool(cutoff_date) and min_before_cutoff < -1e-6
        missing_cutoff_for_topup = round(topup_qty, 6) > 0 and not cutoff_date
        if pre_cutoff_deficit or missing_cutoff_for_topup:
            raise LedgerAppendError(
                f"Refusing to append: transactions for {key[0]}:{key[1]} create an "
                f"inventory deficit before the existing snapshot cutoff "
                f"{cutoff_date or lot_date!r}; regenerate the ledger instead of appending."
            )
        return topup_qty, cutoff_date

    def _plan_holding_action(
        self,
        pos: Dict[str, Any],
        transactions: Optional[DashboardTransactions],
        net_buys: Dict[Tuple[str, str], float],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
        existing_state: Tuple[
            Set[str],
            Dict[str, float],
            Dict[str, List[Tuple[str, float, float]]],
            Dict[str, str],
        ],
        lot_date: str,
        snapshot_date: Optional[str],
        acct_lookup: Dict[str, Dict[str, Any]],
        *,
        trade_events: Optional[Dict[Tuple[str, str], List[Tuple[str, int, float]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Plan opening lot, top-up lot, and shortfall reconciliation for a single holding."""
        has_tx = transactions is not None and bool(transactions.transactions)
        (
            existing_keys,
            existing_opening_qty,
            existing_reconciliations,
            latest_balance_dates,
        ) = existing_state
        b_account = pos.get("b_account", "")
        ticker = pos.get("ticker", "")
        key = (b_account, ticker)
        holding_tag = f"{b_account}:{ticker}"
        snapshot_qty = pos.get("quantity", 0.0)
        has_tx_for_key = has_tx and (key in net_buy_meta or key in net_buys)
        baseline_qty = self._calculate_baseline_qty(
            snapshot_qty, has_tx, key, net_buys, net_buy_meta,
        )
        if baseline_qty is None:
            return None

        recons = existing_reconciliations.get(holding_tag, [])
        already_reconciled_long_qty = sum(r_long for _, r_long, _ in recons)
        already_reconciled_short_qty = sum(r_short for _, _, r_short in recons)

        emit_initial_lot = holding_tag not in existing_keys and round(baseline_qty, 6) != 0
        topup_qty = 0.0
        topup_date = ""

        if holding_tag not in existing_keys:
            total_opening_qty = baseline_qty if emit_initial_lot else 0.0
        else:
            default_opening = 0.0 if holding_tag in existing_reconciliations else baseline_qty
            curr_opening_qty = existing_opening_qty.get(holding_tag, default_opening)
            if has_tx_for_key:
                topup_qty, topup_date = self._compute_existing_holding_topup(
                    key, snapshot_qty, curr_opening_qty, recons,
                    latest_balance_dates.get(holding_tag, ""), lot_date,
                    net_buys, transactions, acct_lookup, trade_events=trade_events,
                )
                curr_opening_qty += max(topup_qty, 0.0)
            total_opening_qty = curr_opening_qty

        delta_long_surplus, delta_short_qty = self._compute_reconciliation_deltas(
            has_tx_for_key,
            snapshot_qty,
            total_opening_qty,
            net_buys.get(key, 0.0),
            already_reconciled_long_qty,
            already_reconciled_short_qty,
        )
        emits_reconciliation = bool(snapshot_date) and (
            round(delta_long_surplus, 6) > 0 or round(abs(delta_short_qty), 6) > 0
        )
        recon_day = _reconciliation_date(snapshot_date) if snapshot_date else ""
        has_reconciliation_on_d_plus_1 = emits_reconciliation or (
            bool(recon_day) and any(r_date == recon_day for r_date, _, _ in recons)
        )
        force_cost = bool(net_buy_meta.get(key, {}).get("has_sell")) or (
            snapshot_qty < 0 and has_tx_for_key
        )
        return {
            "key": key,
            "b_account": b_account,
            "ticker": ticker,
            "holding_tag": holding_tag,
            "snapshot_qty": snapshot_qty,
            "baseline_qty": baseline_qty,
            "has_tx_for_key": has_tx_for_key,
            "force_cost": force_cost,
            "emit_initial_lot": emit_initial_lot,
            "topup_qty": topup_qty,
            "topup_date": topup_date,
            "delta_long_surplus": delta_long_surplus,
            "delta_short_qty": delta_short_qty,
            "already_reconciled_short_qty": already_reconciled_short_qty,
            "emits_reconciliation": emits_reconciliation,
            "has_reconciliation_on_d_plus_1": has_reconciliation_on_d_plus_1,
        }

    @staticmethod
    def _compute_reconciliation_deltas(
        has_tx_for_key: bool,
        snapshot_qty: float,
        total_opening_qty: float,
        nb: float,
        already_reconciled_long_qty: float,
        already_reconciled_short_qty: float,
    ) -> Tuple[float, float]:
        """Compute (delta_long_surplus, delta_short_qty) to reconcile on D+1."""
        if not has_tx_for_key:
            return 0.0, 0.0
        if snapshot_qty > 0:
            total_surplus = total_opening_qty - (snapshot_qty - nb)
            return total_surplus - already_reconciled_long_qty, 0.0
        if snapshot_qty < 0:
            total_long_surplus = max(total_opening_qty, 0.0) + nb
            return (
                total_long_surplus - already_reconciled_long_qty,
                snapshot_qty - already_reconciled_short_qty,
            )
        return 0.0, 0.0

    def _emit_snapshot_lots(
        self,
        aggregated_holdings: Dict[Tuple[str, str], Dict[str, Any]],
        net_buys: Dict[Tuple[str, str], float],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
        transactions: Optional[DashboardTransactions],
        existing_keys: Set[str],
        lot_date: str,
        snapshot_date: Optional[str],
        lines: List[str],
        *,
        existing_opening_qty: Optional[Dict[str, float]] = None,
        existing_reconciliations: Optional[Dict[str, List[Tuple[str, float, float]]]] = None,
        latest_balance_dates: Optional[Dict[str, str]] = None,
        acct_lookup: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        """Emit the baseline opening lot for each snapshot position acquired before the window."""
        existing_state = (
            existing_keys,
            existing_opening_qty or {},
            existing_reconciliations or {},
            latest_balance_dates or {},
        )
        lookup = acct_lookup or {}
        trade_events = self._index_trade_events(transactions, lookup)

        for pos in sorted(
            aggregated_holdings.values(),
            key=lambda p: (p.get("b_account", ""), p.get("ticker", "")),
        ):
            plan = self._plan_holding_action(
                pos,
                transactions,
                net_buys,
                net_buy_meta,
                existing_state,
                lot_date,
                snapshot_date,
                lookup,
                trade_events=trade_events,
            )
            if plan is None:
                continue

            key = plan["key"]
            b_account = plan["b_account"]
            ticker = plan["ticker"]
            holding_tag = plan["holding_tag"]
            snapshot_qty = plan["snapshot_qty"]
            baseline_qty = plan["baseline_qty"]
            force_cost = plan["force_cost"]
            firm = pos.get("firm", _FIRM_BROKERAGE)
            raw_price = pos.get("price", 0.0)
            effective_price = (
                raw_price
                if raw_price > 0 or not plan["has_tx_for_key"]
                else (net_buy_meta.get(key, {}).get("any_price", 0.0) or 1.0)
            )
            cost_basis = pos.get("cost_basis")

            if plan["emit_initial_lot"]:
                self._append_snapshot_lot(
                    lines, lot_date, firm, ticker, holding_tag,
                    b_account, baseline_qty, snapshot_qty, effective_price, cost_basis,
                    force_cost,
                )
            elif round(plan["topup_qty"], 6) > 0:
                self._append_snapshot_lot(
                    lines, plan["topup_date"], firm, ticker, holding_tag,
                    b_account, plan["topup_qty"], snapshot_qty, effective_price, cost_basis,
                    force_cost,
                )

            if plan["emits_reconciliation"] and snapshot_date:
                naive_short_baseline = (
                    snapshot_qty - net_buys.get(key, 0.0)
                    if (
                        snapshot_qty < 0
                        and round(plan["already_reconciled_short_qty"], 6) == 0
                    )
                    else 0.0
                )
                self._append_shortfall_reconciliation(
                    lines, snapshot_date, firm, ticker,
                    holding_tag, b_account, plan["delta_long_surplus"], effective_price,
                    short_qty=plan["delta_short_qty"],
                    snapshot_qty=snapshot_qty,
                    naive_short_baseline=naive_short_baseline,
                    cost_basis=cost_basis,
                )

    def _append_shortfall_reconciliation(
        self,
        lines: List[str],
        snapshot_date: str,
        firm: str,
        ticker: str,
        holding_tag: str,
        b_account: str,
        surplus: float,
        price: float = 0.0,
        *,
        short_qty: float = 0.0,
        snapshot_qty: float = 0.0,
        naive_short_baseline: float = 0.0,
        cost_basis: Optional[float] = None,
    ) -> None:
        """Dispose a deficit-floor surplus and/or establish a traded short position on D+1.

        When the running-deficit floor lifts the opening lot above
        ``snapshot - net_buys``, the reconstructed inventory ends the window with
        ``surplus`` extra units that the snapshot assertion does not expect. The
        exact timing is unknowable (same-day sell/buy ordering), so the surplus is
        reconciled explicitly against ``Equity:Opening-Balances`` on the day after
        the snapshot — after same-day activity — rather than silently breaking
        the ledger. For a short position with in-window trades, any remaining
        positive costed lot is reduced to zero via ``{}`` and the negative short
        position is established on the same D+1 entry.
        """
        payee_esc = _escape_beancount_string(f"{firm} Snapshot Shortfall Reconciliation")
        narration_esc = _escape_beancount_string(f"{ticker} Deficit Floor Adjustment")
        reconciliation_date = _reconciliation_date(snapshot_date)
        lines.append(f'{reconciliation_date} * "{payee_esc}" "{narration_esc}"\n')
        lines.append(f'  empower_holding: "{holding_tag}"\n')
        effective_price = price if price > 0 else 1.0
        price_str = f" @ {_format_price(effective_price)} USD" if price > 0 else ""
        if round(surplus, 6) > 0:
            lines.append(
                f"  {b_account:<36} -{_format_quantity(surplus)} {ticker} {{}}{price_str}\n"
            )
        if round(abs(short_qty), 6) > 0:
            cb_val = _safe_float(cost_basis)
            has_valid_cb = cost_basis is not None and abs(cb_val) > 0
            if (
                has_valid_cb
                and snapshot_qty < 0
                and naive_short_baseline < 0
                and abs(naive_short_baseline) <= abs(short_qty) + 1e-6
            ):
                scale_ratio = abs(naive_short_baseline) / abs(snapshot_qty)
                scaled_cb = abs(cb_val) * scale_ratio
                lines.append(
                    f"  {b_account:<36} {_format_quantity(naive_short_baseline):>10} {ticker} "
                    f"{{{{{_format_cost(scaled_cb)} USD}}}}\n"
                )
                rem_short = short_qty - naive_short_baseline
                if round(abs(rem_short), 6) > 0:
                    lines.append(
                        f"  {b_account:<36} {_format_quantity(rem_short):>10} {ticker} "
                        f"@ {_format_price(effective_price)} USD\n"
                    )
            else:
                lines.append(
                    f"  {b_account:<36} {_format_quantity(short_qty):>10} {ticker} "
                    f"@ {_format_price(effective_price)} USD\n"
                )
        lines.append(f"  {ACCT_OPENING_BALANCES:<36}\n\n")

    def _append_snapshot_lot(
        self,
        lines: List[str],
        lot_date: str,
        firm: str,
        ticker: str,
        holding_tag: str,
        b_account: str,
        qty: float,
        snapshot_qty: float,
        price: float,
        cost_basis: Optional[float],
        force_cost: bool = False,
    ) -> None:
        """Append a single snapshot opening-lot directive, scaling cost basis when present."""
        payee_esc = _escape_beancount_string(f"{firm} Portfolio Snapshot")
        narration_esc = _escape_beancount_string(f"{ticker} Position")
        lines.append(f'{lot_date} * "{payee_esc}" "{narration_esc}"\n')
        lines.append(f'  empower_holding: "{holding_tag}"\n')
        # Only scale reported cost basis if the baseline opening lot has the same sign
        # as the snapshot quantity (both long or both short). If the position flipped
        # signs across the transaction window, the snapshot cost basis represents the
        # current position rather than the historical baseline lot.
        has_same_sign = (qty > 0 and snapshot_qty > 0) or (qty < 0 and snapshot_qty < 0)
        cb_val = _safe_float(cost_basis)
        if qty > 0:
            has_valid_cost_basis = cost_basis is not None and cb_val > 0
        else:
            has_valid_cost_basis = cost_basis is not None and abs(cb_val) > 0
        if has_valid_cost_basis and has_same_sign:
            scale_ratio = abs(qty) / abs(snapshot_qty)
            scaled_cost_basis = abs(cb_val) * scale_ratio
            lines.append(
                f"  {b_account:<36} {_format_quantity(qty):>10} {ticker} "
                f"{{{{{_format_cost(scaled_cost_basis)} USD}}}}\n"
            )
        elif force_cost and price > 0:
            # No reported cost basis, but a sale will reduce this lot: estimate the
            # lot cost from the snapshot price so an empty ``{}`` reduction matches.
            lines.append(
                f"  {b_account:<36} {_format_quantity(qty):>10} {ticker} "
                f"{{{_format_cost(price)} USD}}\n"
            )
        else:
            lines.append(
                f"  {b_account:<36} {_format_quantity(qty):>10} {ticker} @ {_format_price(price)} USD\n"
            )
        lines.append(f"  {ACCT_OPENING_BALANCES:<36}\n\n")

    def _emit_reconstructed_opening_lots(
        self,
        net_buys: Dict[Tuple[str, str], float],
        net_buy_meta: Dict[Tuple[str, str], Dict[str, Any]],
        aggregated_holdings: Dict[Tuple[str, str], Dict[str, Any]],
        existing_keys: Set[str],
        lot_date: str,
        transactions: Optional[DashboardTransactions],
        lines: List[str],
    ) -> None:
        """Reconstruct opening lots for securities traded before the window and absent from the snapshot.

        Such a position is absent from the current holdings snapshot, yet the
        transaction window reduces its inventory below zero at some point; without
        a synthetic opening lot the reconstructed sales would reduce an empty
        inventory and the historical ledger would fail to load. The opening
        quantity must cover the *maximum running deficit*, not merely the final
        net: a sequence that sells 10 then later buys 10 nets to zero yet the
        earlier sale still needs 10 opening units to book.
        """
        if not (transactions is not None and transactions.transactions):
            return
        for key in sorted(net_buy_meta):
            if key in aggregated_holdings:
                continue
            nb = net_buys.get(key, 0.0)
            meta = net_buy_meta.get(key, {})
            # Opening units needed = the larger of the net sold quantity and the
            # deepest intermediate shortfall over the chronological trade sequence.
            baseline_qty = max(-nb, meta.get("max_deficit", 0.0))
            # Use the same six-decimal rounding test as the snapshot-lot path
            # (_emit_snapshot_lots / _emit_commodity_unit_assertions): a reconstructed
            # micro-lot (e.g. a 0.000001-share sale) must still be emitted so the
            # equally sized sale has inventory to reduce and the ledger books.
            if round(baseline_qty, 6) <= 0:
                continue
            b_account, ticker = key
            holding_tag = f"{b_account}:{ticker}"
            if holding_tag in existing_keys:
                continue
            firm = meta.get("firm") or _FIRM_BROKERAGE
            opening_price = meta.get("buy_price") or meta.get("any_price") or 0.0

            payee_esc = _escape_beancount_string(f"{firm} Portfolio Snapshot")
            narration_esc = _escape_beancount_string(f"{ticker} Opening Position")
            lines.append(f'{lot_date} * "{payee_esc}" "{narration_esc}"\n')
            lines.append(f'  empower_holding: "{holding_tag}"\n')
            if opening_price <= 0:
                lines.append("  unknown_cost_basis: TRUE\n")
            lines.append(
                f"  {b_account:<36} {_format_quantity(baseline_qty):>10} {ticker} "
                f"{{{_format_cost(opening_price)} USD}}\n"
            )
            lines.append(f"  {ACCT_OPENING_BALANCES:<36}\n\n")

    def generate_transactions_bean(
        self,
        transactions: DashboardTransactions,
        balances: Optional[DashboardBalances] = None,
    ) -> str:
        """Generate balanced double-entry transaction directives."""
        self._validate_inputs(balances, None, transactions)
        lines = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Double-Entry Transactions\n"
            ";; ==============================================================================\n\n"
        ]

        if not transactions or not transactions.transactions:
            return "".join(lines)

        acct_lookup = _build_account_lookup(balances)

        for tx in transactions.transactions:
            self._emit_transaction(tx, acct_lookup, lines)

        return "".join(lines)

    def _emit_transaction(
        self,
        tx: Dict[str, Any],
        acct_lookup: Dict[str, Dict[str, Any]],
        lines: List[str],
    ) -> None:
        """Emit one transaction, dispatching to investment or standard handling."""
        ctx = self._build_tx_context(tx, acct_lookup)
        if ctx["is_buy"]:
            self._emit_investment_buy(ctx, lines)
        elif ctx["is_sell"]:
            self._emit_investment_sell(ctx, lines)
        elif ctx["is_dividend"]:
            self._emit_investment_dividend(ctx, lines)
        else:
            self._emit_standard_tx(ctx, lines)

    def _resolve_is_asset(
        self,
        tx: Dict[str, Any],
        acct_type: str,
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> bool:
        """Determine whether a transaction's primary account is an asset (vs liability)."""
        acct_id = str(tx.get("account_id") or "")
        uaid = str(tx.get("user_account_id") or "")
        t_name = tx.get("account_name") or ""
        acct_info = acct_lookup.get(acct_id) or acct_lookup.get(uaid) or acct_lookup.get(t_name)
        if acct_info:
            return acct_info.get("is_asset", True)
        type_lower = acct_type.lower()
        return not (
            "credit" in type_lower
            or "loan" in type_lower
            or "mortgage" in type_lower
            or "liabilit" in type_lower
        )

    @staticmethod
    def _classify_investment_tx(
        tx_type_clean: str,
        inv_type_clean: str,
        cat_clean: str,
        ticker: str,
        qty: float,
        price: float = 0.0,
        desc_clean: str = "",
        custom_sweep_tickers: Optional[Set[str]] = None,
    ) -> Tuple[bool, bool, bool]:
        """Classify a transaction as (is_buy, is_sell, is_dividend)."""
        is_buy, is_sell = _classify_buy_sell(
            tx_type_clean,
            inv_type_clean,
            ticker,
            qty,
            price=price,
            desc_clean=desc_clean,
            cat_clean=cat_clean,
            custom_sweep_tickers=custom_sweep_tickers,
        )
        is_dividend = _is_dividend_signal(tx_type_clean, inv_type_clean, cat_clean, ticker)
        return is_buy, is_sell, is_dividend

    @staticmethod
    def _tx_tag_str(tx_id: str) -> str:
        """Build the ``^empower-tx-<id>`` link tag for a transaction, or '' when unavailable."""
        link_id = tx_id[3:] if tx_id.startswith("tx-") else tx_id
        link_id_clean = re.sub(r"[^A-Za-z0-9\-]", "", link_id)
        return f" ^empower-tx-{link_id_clean}" if link_id_clean else ""

    @staticmethod
    def _investment_payee_narration(tx: Dict[str, Any], firm: str) -> Tuple[str, str]:
        """Resolve the payee and narration strings for an investment transaction."""
        if firm and firm != _FIRM_INSTITUTION:
            inv_payee = _escape_beancount_string(firm)
        else:
            inv_payee = _escape_beancount_string(tx.get("description") or _FIRM_BROKERAGE)
        inv_narration = _escape_beancount_string(tx.get("description") or "")
        return inv_payee, inv_narration

    def _build_tx_context(
        self,
        tx: Dict[str, Any],
        acct_lookup: Dict[str, Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Compute the shared per-transaction fields used by every emit handler."""
        tx_id = str(tx.get("user_transaction_id") or "")
        acct_id = str(tx.get("account_id") or "")
        custom_sweep_tickers = self.mapper.core_sweep_tickers

        # Use _resolve_account_from_tx so investment transactions consistently fall
        # back to the brokerage identity (matching holdings reconciliation and
        # assertions) so their postings reconcile in one account.
        firm, acct_name, acct_type, resolved_id = _resolve_account_from_tx(
            tx, acct_lookup, custom_sweep_tickers=custom_sweep_tickers
        )
        is_asset = self._resolve_is_asset(tx, acct_type, acct_lookup)

        date = tx.get("transaction_date") or "2000-01-01"
        cat_name = tx.get("category") or tx.get("category_name")
        amount = _safe_positive_float(tx.get("amount"))
        primary_account = self.mapper.resolve_account(firm, acct_name, resolved_id, acct_type)

        tx_type_clean = clean_api_text(tx.get("transaction_type") or "").strip().lower()
        inv_type_clean = clean_api_text(tx.get("investment_type") or "").strip().lower()
        desc_clean = _clean_tx_description(tx)
        cat_clean = clean_api_text(cat_name or "").lower()
        ticker = _clean_ticker(tx.get("symbol"))
        qty = _safe_positive_float(tx.get("quantity"))
        price = _safe_positive_float(tx.get("price"))

        tag_str = self._tx_tag_str(tx_id)

        is_buy, is_sell, is_dividend = self._classify_investment_tx(
            tx_type_clean,
            inv_type_clean,
            cat_clean,
            ticker,
            qty,
            price=price,
            desc_clean=desc_clean,
            custom_sweep_tickers=custom_sweep_tickers,
        )

        # Payee/narration for investment transactions (unused by standard handling).
        inv_payee, inv_narration = self._investment_payee_narration(tx, firm)

        return {
            "tx": tx,
            "tx_id": tx_id,
            "acct_id": acct_id,
            "firm": firm,
            "primary_account": primary_account,
            "is_asset": is_asset,
            "date": date,
            "cat_name": cat_name,
            "amount": amount,
            "is_credit": bool(tx.get("is_credit")),
            "is_cash_in": bool(tx.get("is_cash_in")) or tx_type_clean == "cash in" or inv_type_clean == "cash in",
            "is_income": bool(tx.get("is_income")),
            "is_spending": bool(tx.get("is_spending", False)),
            "tx_type_clean": tx_type_clean,
            "inv_type_clean": inv_type_clean,
            "ticker": ticker,
            "qty": qty,
            "price": price,
            "tag_str": tag_str,
            "is_buy": is_buy,
            "is_sell": is_sell,
            "is_dividend": is_dividend,
            "inv_payee": inv_payee,
            "inv_narration": inv_narration,
        }

    @staticmethod
    def _emit_tx_header(
        lines: List[str],
        date: str,
        payee: str,
        narration: str,
        tag_str: str,
        tx_id: str,
        acct_id: str,
    ) -> None:
        """Append the transaction header line plus optional id metadata lines."""
        lines.append(f'{date} * "{payee}" "{narration}"{tag_str}\n')
        if tx_id:
            lines.append(f'  empower_id: "{_escape_beancount_string(tx_id)}"\n')
        if acct_id:
            lines.append(f'  empower_account_id: "{_escape_beancount_string(acct_id)}"\n')

    def _emit_investment_buy(self, ctx: Dict[str, Any], lines: List[str]) -> None:
        primary_account = ctx["primary_account"]
        qty = ctx["qty"]
        price = ctx["price"]
        amount = ctx["amount"]
        ticker = ctx["ticker"]

        reported_amount = amount
        if price == 0 and reported_amount > 0 and qty > 0:
            price = reported_amount / qty
        # A valid Buy/Reinvest may omit ``amount`` while supplying quantity and
        # price (fetch_transactions normalizes the missing amount to zero). Derive
        # the reported cash outflow from qty × price — mirroring the sell path —
        # so the lot and funding leg are nonzero instead of inventing free shares.
        if reported_amount == 0 and price > 0 and qty > 0:
            reported_amount = round(qty * price, 2)
        # Book the lot at an explicit *total* cost so it balances exactly against
        # the cash leg. Per-unit cost syntax ({price USD}) drifts for derived
        # prices and large fractional quantities because Beancount recomputes
        # qty × rounded-price, which need not equal the reported amount.
        # Derive the lot cost from qty × price, but never let it exceed the
        # reported cash outflow: when the computed cost is unusable (≤ 0) or
        # larger than reported (which would otherwise leave a dropped negative
        # fee and an unbalanced entry), fall back to the full reported amount and
        # record no fee. Any positive remainder becomes an Expenses:Fees posting.
        calculated_cost = round(qty * price, 2) if price > 0 and qty > 0 else 0.0
        if calculated_cost <= 0 or calculated_cost > reported_amount:
            lot_cost = reported_amount
            fee = 0.0
        else:
            lot_cost = calculated_cost
            fee = round(reported_amount - calculated_cost, 2)
        # Reinvested dividends are funded by dividend income, not by brokerage cash;
        # routing them through the cash-outflow leg would wrongly drain USD and omit
        # the dividend income.
        is_reinvest = ctx["tx_type_clean"] == "reinvest" or ctx["inv_type_clean"] == "reinvest"
        funding_account = (
            (self.mapper.categories.get("Dividends") or ACCT_INCOME_DIVIDENDS)
            if is_reinvest
            else primary_account
        )
        self._emit_tx_header(
            lines, ctx["date"], ctx["inv_payee"], ctx["inv_narration"],
            ctx["tag_str"], ctx["tx_id"], ctx["acct_id"],
        )
        lines.append(
            f"  {primary_account:<36} {_format_quantity(qty):>10} {ticker} "
            f"{{{{{_format_cost(lot_cost)} USD}}}}\n"
        )
        lines.append(f"  {funding_account:<36} {-reported_amount:>8.2f} USD\n")
        if fee > 0:
            fees_acct = self.mapper.categories.get("Fees") or ACCT_EXPENSES_FEES
            lines.append(f"  {fees_acct:<36} {fee:>8.2f} USD\n")
        lines.append("\n")

    def _emit_investment_sell(self, ctx: Dict[str, Any], lines: List[str]) -> None:
        """Emit postings for an investment sale or disposal."""
        primary_account = ctx["primary_account"]
        qty = ctx["qty"]
        price = ctx["price"]
        amount = ctx["amount"]
        ticker = ctx["ticker"]

        if price == 0 and amount > 0 and qty > 0:
            price = amount / qty
        if amount == 0 and price > 0 and qty > 0:
            amount = round(qty * price, 2)
        cap_gains_acct = self.mapper.categories.get("Capital Gains") or ACCT_INCOME_CAPITAL_GAINS
        self._emit_tx_header(
            lines, ctx["date"], ctx["inv_payee"], ctx["inv_narration"],
            ctx["tag_str"], ctx["tx_id"], ctx["acct_id"],
        )
        if price <= 0 and amount <= 0:
            lines.extend([
                f"  {primary_account:<36} -{_format_quantity(qty)} {ticker} {{}}\n",
                f"  {ACCT_EQUITY_TRANSFERS}\n\n",
            ])
            return
        lines.append(
            f"  {primary_account:<36} -{_format_quantity(qty)} {ticker} {{}} "
            f"@ {_format_price(price)} USD\n"
        )
        lines.extend([
            f"  {primary_account:<36} {amount:>8.2f} USD\n",
            f"  {cap_gains_acct}\n\n",
        ])

    def _emit_investment_dividend(self, ctx: Dict[str, Any], lines: List[str]) -> None:
        dividend_acct = self.mapper.categories.get("Dividends") or ACCT_INCOME_DIVIDENDS
        self._emit_tx_header(
            lines, ctx["date"], ctx["inv_payee"], ctx["inv_narration"],
            ctx["tag_str"], ctx["tx_id"], ctx["acct_id"],
        )
        # The shared context stores the magnitude (abs) of the amount, so the
        # posting direction must come from the transaction flags. A debit or
        # correction — a negative raw amount, or an explicit cash-out that is not
        # a credit — reverses a normal dividend receipt: cash leaves the account
        # and dividend income is reduced, instead of overstating both.
        is_debit = _is_negative_number(ctx["tx"].get("amount")) or (
            bool(ctx["tx"].get("is_cash_out")) and not ctx["is_credit"]
        )
        sign = -1.0 if is_debit else 1.0
        cash = sign * ctx["amount"]
        lines.append(f"  {ctx['primary_account']:<36} {cash:>8.2f} USD\n")
        lines.append(f"  {dividend_acct:<36} {-cash:>8.2f} USD\n\n")

    def _emit_standard_tx(self, ctx: Dict[str, Any], lines: List[str]) -> None:
        """Emit postings for a standard (non-trade, non-dividend) transaction."""
        tx = ctx["tx"]
        cat_name = ctx["cat_name"]
        amount = ctx["amount"]
        primary_account = ctx["primary_account"]

        payee = _escape_beancount_string(tx.get("description") or "Unknown Payee")
        narration = _escape_beancount_string(cat_name or tx.get("original_description") or "")

        category_account = self.mapper.resolve_category_or_payee(
            category=cat_name,
            description=tx.get("description"),
            is_spending=ctx["is_spending"],
            is_income=ctx["is_income"],
            category_id=tx.get("category_id"),
            transaction_type=tx.get("transaction_type"),
            memo=tx.get("original_description"),
            tx_id=ctx.get("tx_id"),
            investment_type=tx.get("investment_type"),
        )

        # Determine double-entry posting signs
        is_credit = ctx["is_credit"]
        is_cash_in = ctx["is_cash_in"]
        is_income = ctx["is_income"]
        is_liability = primary_account.startswith("Liabilities") or (not ctx["is_asset"])

        if is_liability:
            if is_credit or is_cash_in:
                acct_amount = amount
                bal_amount = -amount
            else:
                acct_amount = -amount
                bal_amount = amount
        elif is_credit or is_cash_in or is_income:
            acct_amount = amount
            bal_amount = -amount
        else:
            acct_amount = -amount
            bal_amount = amount

        self._emit_tx_header(
            lines, ctx["date"], payee, narration,
            ctx["tag_str"], ctx["tx_id"], ctx["acct_id"],
        )
        lines.append(f"  {primary_account:<36} {acct_amount:>8.2f} USD\n")
        lines.append(f"  {category_account:<36} {bal_amount:>8.2f} USD\n\n")

    @staticmethod
    def _stage_append_components(dest_dir: Optional[PinnedDir], stage: Path) -> None:
        """Copy existing appendable modular ledger components from the pinned destination into stage."""
        if dest_dir is None:
            return
        for fname in (BEAN_MAIN, BEAN_HOLDINGS, BEAN_TRANSACTIONS):
            st = dest_dir.lstat(fname)
            if st is not None and stat.S_ISREG(st.st_mode):
                with dest_dir.open_text(fname) as src:
                    (stage / fname).write_text(src.read(), encoding="utf-8")

    @staticmethod
    def _extra_bean_names(dest_dir: Optional[PinnedDir]) -> List[str]:
        """Non-standard, non-hidden, non-symlinked ``*.bean`` names already in the destination."""
        if dest_dir is None:
            return []
        names = []
        try:
            entries = dest_dir.listdir()
        except PermissionError:
            return []
        for name in entries:
            if not _is_bean_name(name) or name in STANDARD_MODULAR_BEANS or name.startswith("."):
                continue
            st = dest_dir.lstat(name)
            if st is not None and not is_link_like(st):
                names.append(name)
        return names

    @staticmethod
    def _rollback_committed_files(
        dest_dir: PinnedDir,
        backups: List[Tuple[str, str]],
        created_files: List[str],
        temp_files: List[Tuple[str, str]],
    ) -> None:
        """Roll back partially committed files on failure, relative to the pinned destination."""
        for backup_name, target_name in backups:
            try:
                dest_dir.replace(backup_name, target_name)
            except Exception:
                logger.warning("Ledger rollback could not restore %s from %s", target_name, backup_name, exc_info=True)
        backed_up = {target for _, target in backups}
        for name in created_files + [tmp for tmp, _ in temp_files]:
            if name in backed_up:
                continue
            try:
                dest_dir.unlink(name)
            except Exception:
                logger.warning("Ledger rollback could not remove %s", name, exc_info=True)

    @staticmethod
    def _commit_staged_files(
        staged_files: List[Path],
        dest: Path,
        pinned_dir: Optional[PinnedDir] = None,
    ) -> List[Path]:
        """Commit staged files to the destination directory, one rename per file.

        This is not an atomic commit of the whole ledger: ``main.bean`` is moved
        to a backup before its replacement is installed, so a concurrent reader
        can briefly see no ``main.bean`` or a mix of old and new files. A failure
        triggers a best-effort rollback. Do not use it where atomic visibility of
        the complete ledger is required.

        Every write, rename and rollback happens relative to the pinned
        destination (``pinned_dir``, or ``dest`` pinned here and created if
        missing). With a descriptor-backed pin a symlink swapped in at the path
        after pinning cannot redirect the commit (#167); on the pathname
        fallback (no ``dir_fd``) a swap is detected between operations only.
        """
        if pinned_dir is not None:
            return BeancountGenerator._commit_into_pinned(staged_files, pinned_dir)
        try:
            dest_dir = PinnedDir(dest, create=True)
        except ValueError as e:
            raise ValueError(f"Refusing to write to non-directory or symlinked destination: {dest} ({e})") from e
        with dest_dir:
            return BeancountGenerator._commit_into_pinned(staged_files, dest_dir)

    @staticmethod
    def _commit_into_pinned(staged_files: List[Path], dest_dir: PinnedDir) -> List[Path]:
        """Move staged files into the pinned destination, returning the committed paths."""
        for sf in staged_files:
            st = dest_dir.lstat(sf.name)
            if st is None:
                continue
            if is_link_like(st):
                raise ValueError(f"Refusing to write to symlinked ledger target: {dest_dir.path / sf.name}")
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing to replace non-file ledger target: {dest_dir.path / sf.name}")
        temp_files: List[Tuple[str, str]] = []
        backups: List[Tuple[str, str]] = []
        created_files: List[str] = []
        try:
            for sf in staged_files:
                st = dest_dir.lstat(sf.name)
                # Keep an existing ledger file's permission bits; a new file (or
                # anything planted since the check above) gets owner-only.
                target_mode = stat.S_IMODE(st.st_mode) & 0o600 if st is not None and stat.S_ISREG(st.st_mode) else 0o600
                content = sf.read_text(encoding="utf-8")
                tmp_name = dest_dir.write_temp(sf.name, lambda f, text=content: f.write(text), mode=target_mode)
                temp_files.append((tmp_name, sf.name))
            for tmp_name, target_name in temp_files:
                if dest_dir.lstat(target_name) is not None:
                    backup_name = f".{target_name}.{uuid.uuid4().hex}.bak"
                    dest_dir.replace(target_name, backup_name)
                    backups.append((backup_name, target_name))
                dest_dir.replace(tmp_name, target_name)
                created_files.append(target_name)
        except BaseException:  # includes KeyboardInterrupt: always roll back
            BeancountGenerator._rollback_committed_files(dest_dir, backups, created_files, temp_files)
            raise
        # Commit succeeded; backup cleanup is best-effort and must never trigger a rollback.
        for backup_name, _ in backups:
            try:
                dest_dir.unlink(backup_name)
            except (OSError, ValueError):
                logger.warning("Ledger backup cleanup could not remove %s", backup_name, exc_info=True)
        return [dest_dir.path / name for name in created_files] if created_files else []

    def export_modular_ledger(
        self,
        destination_dir: Union[str, Path],
        balances: Optional[DashboardBalances] = None,
        holdings: Optional[DashboardHoldings] = None,
        transactions: Optional[DashboardTransactions] = None,
        append: bool = True,
        opening_date: Optional[str] = None,
        *,
        parent_dir: Optional[PinnedDir] = None,
    ) -> List[Path]:
        """Export complete modular ledger directory (main.bean, accounts.bean, etc.).

        Safely avoids overwriting existing ledgers when append=True by preserving existing
        transactions and accounts. Writes are staged in a temporary directory so a failure
        during generation leaves the destination directory untouched.

        ``destination_dir`` is validated by pathname first (a symlinked or
        junctioned leaf or ancestor is refused). It is then pinned (see
        :class:`PinnedDir`) before anything is read, or when it is created at
        commit time if it does not exist yet, and every read, write and
        rollback goes relative to the pin, so swapping the path after the check
        cannot redirect the ledger (#167). A caller that already pinned the
        parent directory passes it as ``parent_dir``; the destination is then
        pinned relative to it instead of being looked up by path again.

        The no-redirection guarantee holds for descriptor-backed pins; on the
        pathname fallback a swap is detected between operations, not within one.
        """
        dest = _prepare_ledger_path(destination_dir, is_dir=True)
        if parent_dir is not None and dest.parent != parent_dir.path:
            raise ValueError(f"Ledger directory {dest} is not inside pinned directory {parent_dir.path}")

        def pin(create: bool) -> PinnedDir:
            if parent_dir is not None:
                return parent_dir.subdir(dest.name, create=create)
            return PinnedDir(dest, create=create)

        try:
            dest_dir: Optional[PinnedDir] = pin(False)
        except FileNotFoundError:
            dest_dir = None
        try:
            return self._export_modular_into(
                dest, dest_dir, pin, balances, holdings, transactions, append, opening_date,
            )
        finally:
            if dest_dir is not None:
                dest_dir.close()

    def _export_modular_into(
        self,
        dest: Path,
        dest_dir: Optional[PinnedDir],
        pin: Callable[[bool], PinnedDir],
        balances: Optional[DashboardBalances],
        holdings: Optional[DashboardHoldings],
        transactions: Optional[DashboardTransactions],
        append: bool,
        opening_date: Optional[str],
    ) -> List[Path]:
        """Write the modular ledger into ``dest``; ``dest_dir`` is its pin (``None`` if it does not exist yet)."""
        effective_opening_date = _determine_opening_date(transactions, balances, opening_date)
        extra_beans = self._extra_bean_names(dest_dir)

        existing_state = self._read_modular_existing_state(dest_dir, append)

        # Pre-flight the backward-broadening and pre-cutoff deficit guards *before*
        # any file is written. Validating up front makes the export all-or-nothing.
        self._preflight_modular_append_guard(
            append, holdings, balances, transactions, effective_opening_date,
            existing_state=existing_state,
        )

        with tempfile.TemporaryDirectory() as tmp_stage:
            stage = Path(tmp_stage) / "modular_ledger"
            stage.mkdir(parents=True, exist_ok=True)

            if append:
                self._stage_append_components(dest_dir, stage)

            staged_files: List[Path] = [
                self._write_modular_main(stage, append, extra_beans=extra_beans),
                self._write_modular_section(
                    stage, BEAN_ACCOUNTS,
                    self.generate_accounts_bean(balances, holdings, transactions, include_pads=False),
                ),
                self._write_modular_section(
                    stage, BEAN_BALANCES,
                    self.generate_balances_bean(
                        balances, holdings, transactions=transactions,
                        existing_content=existing_state,
                    ),
                ),
                self._write_modular_holdings(
                    stage, append, holdings, balances, transactions, effective_opening_date,
                    existing_state=existing_state,
                ),
                self._write_modular_section(
                    stage, BEAN_PRICES, self.generate_prices_bean(holdings),
                ),
                self._write_modular_transactions(stage, append, transactions, balances),
            ]

            if dest_dir is not None:
                return self._commit_staged_files(staged_files, dest, pinned_dir=dest_dir)
            # The destination did not exist at the start: create and pin it now.
            with pin(True) as created:
                return self._commit_staged_files(staged_files, dest, pinned_dir=created)

    @staticmethod
    def _read_modular_existing_state(dest_dir: Optional[PinnedDir], append: bool) -> Optional[str]:
        """Read combined existing holdings.bean and balances.bean content for append planning."""
        if not append or dest_dir is None:
            return None
        holdings_st = dest_dir.lstat(BEAN_HOLDINGS)
        if holdings_st is None:
            return None
        if is_link_like(holdings_st):
            raise ValueError(f"Refusing to write to symlinked ledger target: {dest_dir.path / BEAN_HOLDINGS}")
        with dest_dir.open_text(BEAN_HOLDINGS) as f:
            parts = [f.read()]
        balances_st = dest_dir.lstat(BEAN_BALANCES)
        if balances_st is not None and stat.S_ISREG(balances_st.st_mode):
            with dest_dir.open_text(BEAN_BALANCES) as f:
                parts.append(f.read())
        return "\n".join(parts)

    def _preflight_modular_append_guard(
        self,
        append: bool,
        holdings: Optional[DashboardHoldings],
        balances: Optional[DashboardBalances],
        transactions: Optional[DashboardTransactions],
        effective_opening_date: Optional[str],
        *,
        existing_state: Optional[str] = None,
    ) -> None:
        """Reject a backward-broadening or pre-cutoff-deficit append before any modular file is touched.

        ``existing_state`` is the content read by ``_read_modular_existing_state``;
        ``None`` means there is no existing holdings.bean to guard.
        """
        if not append or existing_state is None:
            return
        lot_date = self._resolve_lot_date(
            holdings, effective_opening_date, transactions, balances,
        )
        self._guard_window_not_broadened(existing_state, lot_date)
        if holdings and holdings.holdings and transactions and transactions.transactions:
            acct_lookup = _build_account_lookup(balances)
            self._shortfall_reconciled_keys(
                holdings, transactions, acct_lookup, existing_content=existing_state,
            )

    def _write_modular_section(self, dest: Path, filename: str, content: str) -> Path:
        """Write a freshly generated modular component file (always overwritten)."""
        path = dest / filename
        _verify_not_symlink(path)
        path.write_text(content, encoding="utf-8")
        return path

    def _write_modular_main(
        self,
        dest: Path,
        append: bool,
        extra_beans: Optional[List[str]] = None,
    ) -> Path:
        """Write or patch main.bean, ensuring the holdings include and FIFO booking option."""
        _verify_not_symlink(dest / BEAN_MAIN)
        main_path = _contained_child_path(dest, BEAN_MAIN)
        if extra_beans is None:
            extra_beans = [p.name for p in dest.glob("*.bean") if p.name not in STANDARD_MODULAR_BEANS and not p.name.startswith(".")]

        if not main_path.exists() or not append:
            main_path.write_text(self.generate_main_bean(additional_includes=extra_beans), encoding="utf-8")
            return main_path
        current_main = main_path.read_text(encoding="utf-8")
        updated_main = current_main
        # Ensure holdings.bean include is present if missing
        if f'include "{BEAN_HOLDINGS}"' not in updated_main:
            updated_main += f'\ninclude "{BEAN_HOLDINGS}"\n'
        for b in sorted(set(extra_beans)):
            include_line = f"include {_quote_beancount_string(b, 'include filename')}"
            if include_line not in updated_main:
                updated_main += include_line + "\n"
        # Ensure a FIFO booking method is declared so appended sale transactions
        # resolve against the oldest lot even when the ledger was created by an
        # earlier release that omitted the option.
        updated_main = _ensure_fifo_booking_method(updated_main)
        if updated_main != current_main:
            # pythonsecurity:S2083 is a false positive here. ``main_path`` is
            # built by _contained_child_path from the constant BEAN_MAIN
            # (realpath-contained in ``dest``, a private staging directory) and
            # was checked by _verify_not_symlink; the taint engine mislabels the
            # ledger's own read-back content as a path source. The write target
            # is never derived from untrusted content.
            main_path.write_text(updated_main, encoding="utf-8")  # NOSONAR(S2083) path is a contained constant child of dest, not tainted
        return main_path

    def _write_modular_holdings(
        self,
        dest: Path,
        append: bool,
        holdings: Optional[DashboardHoldings],
        balances: Optional[DashboardBalances],
        transactions: Optional[DashboardTransactions],
        effective_opening_date: Optional[str],
        *,
        existing_state: Optional[str] = None,
    ) -> Path:
        """Write holdings.bean, appending only the new lot body when appending to an existing file."""
        holdings_path = dest / BEAN_HOLDINGS
        _verify_not_symlink(holdings_path)
        existing_h_text = (
            (existing_state if existing_state is not None else holdings_path.read_text(encoding="utf-8"))
            if (holdings_path.exists() and append)
            else None
        )
        # Reconstructed opening lots are derived from transactions too, so emit
        # the holdings section whenever holdings exist *or* there are trades —
        # otherwise sells would reduce an empty inventory and the ledger fails to
        # load. Price points remain gated on a holdings snapshot elsewhere.
        has_txns = bool(transactions and transactions.transactions)
        holdings_content = (
            self.generate_holdings_bean(
                holdings,
                balances=balances,
                transactions=transactions,
                existing_content=existing_h_text,
                opening_date=effective_opening_date,
            )
            if (holdings or has_txns)
            else ""
        )
        if holdings_path.exists() and append:
            if holdings_content:
                to_append = _strip_bean_header(holdings_content)
                if to_append.strip():
                    with open(holdings_path, "a", encoding="utf-8") as f:
                        f.write(to_append)
        else:
            holdings_path.write_text(holdings_content, encoding="utf-8")
        return holdings_path

    def _write_modular_transactions(
        self,
        dest: Path,
        append: bool,
        transactions: Optional[DashboardTransactions],
        balances: Optional[DashboardBalances],
    ) -> Path:
        """Write transactions.bean, appending only non-duplicate transactions on append."""
        tx_path = dest / BEAN_TRANSACTIONS
        _verify_not_symlink(tx_path)
        if transactions and transactions.transactions:
            if tx_path.exists() and append:
                existing_ids = _existing_empower_ids(tx_path.read_text(encoding="utf-8"))
                delta_container = _build_delta_transactions(transactions, existing_ids)
                if delta_container:
                    delta_text = self.generate_transactions_bean(delta_container, balances=balances)
                    to_append = _strip_bean_header(delta_text)
                    with open(tx_path, "a", encoding="utf-8") as f:
                        f.write(to_append)
            else:
                tx_content = self.generate_transactions_bean(transactions, balances=balances)
                tx_path.write_text(tx_content, encoding="utf-8")
        elif not tx_path.exists():
            tx_path.write_text("", encoding="utf-8")
        return tx_path

    def export_single_file(
        self,
        filepath: Union[str, Path],
        balances: Optional[DashboardBalances] = None,
        holdings: Optional[DashboardHoldings] = None,
        transactions: Optional[DashboardTransactions] = None,
        append: bool = True,
        opening_date: Optional[str] = None,
    ) -> Path:
        """Export directives into a single comprehensive .bean ledger file.

        When append=True and the file exists, preserves prior accounting entries and appends
        new balance assertions and non-duplicate transactions.

        Note: Single-file exports use point-in-time pathname validation by
        ``_prepare_ledger_path`` (which refuses symlinked targets and parents). They
        do not provide descriptor-relative protection against a later path swap, and
        the write is not an atomic replace. Use ``export_modular_ledger`` when
        descriptor-pinned commits are required (per-file renames, not an atomic
        commit of the whole ledger).
        """
        target = _prepare_ledger_path(filepath, is_dir=False)
        target.parent.mkdir(parents=True, exist_ok=True)

        effective_opening_date = _determine_opening_date(transactions, balances, opening_date)

        if target.exists() and append:
            self._append_single_file(
                target, balances, holdings, transactions, effective_opening_date,
            )
        else:
            self._write_new_single_file(
                target, balances, holdings, transactions, effective_opening_date,
            )
        return target

    def _append_single_file(
        self,
        target: Path,
        balances: Optional[DashboardBalances],
        holdings: Optional[DashboardHoldings],
        transactions: Optional[DashboardTransactions],
        effective_opening_date: Optional[str],
    ) -> None:
        """Append new assertions, lots, prices, and non-duplicate transactions to an existing ledger."""
        existing_content = target.read_text(encoding="utf-8")
        existing_ids = _existing_empower_ids(existing_content)

        # Validate that the append won't broaden the transaction window into the
        # past before writing any patches to the file. The guard must run with
        # the same lot_date resolution as generate_holdings_bean.
        if holdings or (transactions and transactions.transactions):
            lot_date = self._resolve_lot_date(holdings, effective_opening_date, transactions, balances)
            self._guard_window_not_broadened(existing_content, lot_date)

        delta_chunks: List[str] = [
            "\n\n;; ------------------------------------------------------------------------------\n"
            ";; Empower Personal Dashboard Append Export\n"
            ";; ------------------------------------------------------------------------------\n\n"
        ]

        # Append balance assertions if available
        if balances or holdings:
            delta_chunks.append(
                self.generate_balances_bean(
                    balances,
                    holdings,
                    transactions=transactions,
                    existing_content=existing_content,
                )
            )
            delta_chunks.append("\n")

        # Append commodity holdings lots when holdings exist or transactions
        # imply lots to reconstruct (so appended sells resolve against a
        # non-empty inventory). Price points stay gated on a holdings snapshot —
        # there are no market prices to emit without one.
        if holdings or (transactions and transactions.transactions):
            delta_chunks.append(
                self.generate_holdings_bean(
                    holdings,
                    balances=balances,
                    transactions=transactions,
                    existing_content=existing_content,
                    opening_date=effective_opening_date,
                )
            )
            delta_chunks.append("\n")
        if holdings:
            delta_chunks.append(self.generate_prices_bean(holdings))
            delta_chunks.append("\n")

        # Append non-duplicate transactions
        if transactions and transactions.transactions:
            delta_container = _build_delta_transactions(transactions, existing_ids)
            if delta_container:
                delta_chunks.append(self.generate_transactions_bean(delta_container, balances=balances))

        # Ensure a FIFO booking method is declared so appended sale transactions
        # resolve against the oldest lot even when the file was created by an
        # earlier release that omitted the option.
        patched_content = _ensure_fifo_booking_method(existing_content)
        if patched_content != existing_content:
            # pythonsecurity:S2083 is a false positive here. ``target`` is the
            # path already validated by _prepare_ledger_path (NUL rejection +
            # leaf-and-parent symlink refusal + resolve()); the taint engine
            # mislabels the ledger's own read-back content as a path source. The
            # write target is never derived from untrusted content.
            target.write_text(patched_content, encoding="utf-8")  # NOSONAR(S2083) target validated by _prepare_ledger_path, not tainted

        with open(target, "a", encoding="utf-8") as f:
            f.write("".join(delta_chunks))

    def _write_new_single_file(
        self,
        target: Path,
        balances: Optional[DashboardBalances],
        holdings: Optional[DashboardHoldings],
        transactions: Optional[DashboardTransactions],
        effective_opening_date: Optional[str],
    ) -> None:
        """Write a fresh, complete single-file ledger."""
        chunks = [
            ";; ==============================================================================\n"
            ";; Empower Personal Dashboard - Single Ledger Export\n"
            ";; ==============================================================================\n\n"
            'option "title" "Empower Personal Dashboard Ledger"\n'
            'option "operating_currency" "USD"\n'
            'option "booking_method" "FIFO"\n\n',
            'plugin "beancount.plugins.auto_accounts"\n\n',
            ';; Fava Web Dashboard Display Configuration\n',
            '1970-01-01 custom "fava-option" "invert-income-liabilities-equity" "true"\n\n',
            self.generate_accounts_bean(balances, holdings, transactions, include_pads=False),
            "\n",
            self.generate_holdings_bean(
                holdings,
                balances=balances,
                transactions=transactions,
                opening_date=effective_opening_date,
            ),
            "\n",
            self.generate_balances_bean(balances, holdings, transactions=transactions),
            "\n",
            self.generate_prices_bean(holdings),
            "\n",
        ]
        if transactions:
            chunks.append(self.generate_transactions_bean(transactions, balances=balances))

        target.write_text("".join(chunks), encoding="utf-8")
