# Developer Quick Reference

Read this before running local commands, navigating the package modules, or setting environment variables.
The sections below were moved word for word from the former `CLAUDE.md` and
`.github/copilot-instructions.md` (#244). [AGENTS.md](../AGENTS.md) stays the canonical standard;
where the two disagree, `AGENTS.md` wins.

## Development Standards

Read [AGENTS.md](../AGENTS.md) before making any changes. It defines the project-specific and organization-wide engineering standards, including:
- **Zero-PII & Privacy Strict Mandate**: Never introduce real credentials, names, accounts, or financial figures. Use synthetic mock data only.
- **TDD Mandate**: Write tests first; keep unit tests hermetic, fast (<1s), and deterministic.
- **Code Quality**: Maintain compatibility across Python 3.9 through 3.13.

## Quick Commands

```bash
# Run all unit tests
PYTHONPATH=. python3 -m unittest discover tests

# Run OpenAPI contract tests specifically (requires pip install -e ".[test]")
PYTHONPATH=. python3 -m unittest tests/test_openapi_contract.py

# Validate OpenAPI 3.1 specification
npx --yes @redocly/cli@2.57.0 lint docs/openapi.yaml

# Syntax and byte-compilation check
python3 -m compileall empower_personal_dashboard tests

# Run CLI in offline sandbox mode
python3 -m empower_personal_dashboard.cli --sandbox --all --format table

# Run MCP server in offline sandbox mode
python3 -m empower_personal_dashboard.mcp_server --sandbox
```

## Repository Architecture

- `empower_personal_dashboard/client.py`: Core client managing sessions, 2FA bootstrap, Code 920 routing, cookie jar persistence.
- `empower_personal_dashboard/mcp_server.py`: Model Context Protocol (MCP) server with FastMCP tools, resources, and prompts.
- `empower_personal_dashboard/models.py`: Strongly typed dataclasses (`DashboardBalances`, `DashboardHoldings`, `DashboardTransactions`).
- `empower_personal_dashboard/sanitizers.py`: Text cleaning and `\ufffd` stripping.
- `empower_personal_dashboard/exceptions.py`: Domain exception hierarchy.
- `empower_personal_dashboard/beancount.py`: Pure-Python Beancount Plain-Text Accounting (PTA) export engine.
- `empower_personal_dashboard/cli.py`: Interactive CLI with formatted tables, markdown, JSON, CSV, and Beancount exports.
- `docs/openapi.yaml`: Canonical OpenAPI 3.1 specification for upstream RPC wire protocol and canonical domain schemas.
- `docs/adr/`: Architectural Decision Records (ADR-0001 FastMCP, ADR-0002 OpenAPI 3.1, ADR-0003 Beancount Export).
- `tests/`: Offline test suite verifying models, sanitizers, client flows, CLI options, FastMCP server, Beancount exports, and OpenAPI contract tests.

## About

`empower-personal-dashboard` is an open-source, standalone Python client, CLI, and Model Context Protocol (FastMCP) server for Empower Personal Dashboard (formerly Personal Capital). It allows users and unattended automated systems to aggregate linked financial institution data—including bank balances, investment holdings, net worth, and historical transactions—and export data to Beancount, CSV, and JSON.

## Tech Stack

- **Runtime:** Python 3.9, 3.10, 3.11, 3.12, 3.13
- **Core Library:** `requests>=2.28.0` (zero heavyweight framework dependencies for the core client)
- **MCP Server:** FastMCP via `mcp>=1.23.0` (Python 3.10+)
- **API Specification:** OpenAPI 3.1.0 (`docs/openapi.yaml`) linted via Redocly CLI
- **Testing:** `unittest`, `unittest.mock`, `jsonschema>=4.20.0`, `coverage>=7.0`
- **Packaging:** PEP 621 build system via `setuptools>=68.0`, `build`, `twine`

## Project Structure

```
empower-personal-dashboard/
├── .github/
│   ├── workflows/            # GitHub Actions CI, packaging, and org automation stubs
│   ├── CODEOWNERS            # Org team ownership
│   ├── copilot-instructions.md
│   └── dependabot.yml        # Security-focused dependency management
├── empower_personal_dashboard/
│   ├── __init__.py           # Public exports (Client, Models, Exceptions)
│   ├── client.py             # Session management, 2FA bootstrap, API communication
│   ├── models.py             # Strongly typed dataclasses for financial payloads
│   ├── sanitizers.py         # Unicode text sanitization (\ufffd stripping, normalization)
│   ├── exceptions.py         # Domain error hierarchy (EmpowerError, 2FA, SessionExpired)
│   ├── beancount.py          # Pure-Python Beancount PTA export engine
│   ├── cli.py                # Command-line interface (tables, JSON, CSV, Beancount)
│   └── mcp_server.py         # Model Context Protocol (FastMCP) server
├── docs/
│   ├── adr/                  # Architecture Decision Records
│   └── openapi.yaml          # Authoritative OpenAPI 3.1 specification
├── scripts/
│   └── pypi_onboard.py       # PyPI packaging & verification tooling
└── tests/                    # Hermetic, offline unit and contract tests
```

## Local Dev Commands

- Install: `pip install -e ".[all]"`
- Test: `PYTHONPATH=. python3 -m unittest discover tests -v`
- Coverage: `coverage run -m unittest discover tests && coverage report`
- Contract tests: `PYTHONPATH=. python3 -m unittest tests/test_openapi_contract.py`
- OpenAPI lint: `npx --yes @redocly/cli@2.57.0 lint docs/openapi.yaml`
- Byte-compile check: `python3 -m compileall empower_personal_dashboard tests`
- Build package: `python3 -m build`

## Required Environment Variables

- `EMPOWER_USERNAME`: (Optional) User login email for Empower Personal Dashboard bootstrap.
- `EMPOWER_PASSWORD`: (Optional) User password for Empower Personal Dashboard bootstrap.
- `EMPOWER_SESSION_FILE`: (Optional) Custom session cache path (defaults to `~/.empower_personal_dashboard_session.json`).

> **Security Mandate:** Never commit real credentials, API tokens, session files, or personal financial data. All test fixtures must be 100% synthetic placeholders.

## Testing Framework

- Runner: Python standard library `unittest`
- Hermetic & offline: Tests must pass in under 1 second without real network requests.
- Contract validation: `jsonschema` validates API mocks against `docs/openapi.yaml`.
- Zero-PII policy: All test fixtures use generic synthetic placeholders.

## Repo-Specific Overrides

- Transport Cleanliness: Passes `"Accept-Encoding": "identity"` to prevent edge gzip corruption.
- Text Sanitization: Always use `clean_api_text()` in `empower_personal_dashboard/sanitizers.py` to scrub unicode replacement characters (`\ufffd`).
- Session Security: Session files are written with POSIX `0600` permissions.
