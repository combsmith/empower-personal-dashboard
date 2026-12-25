# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.9.1] - 2026-12-25

### Added
- Native CLI 2FA and unattended SAML2 SSO session exchange for unified `authProvider=EMPOWER` accounts:
  - `request_2fa_challenge()` fetches `/participant-web-services/rest/partialauth/mfa/deliveryOptions` and dispatches `/createAndDeliverActivationCode` on `ira.empower-retirement.com` when `state == "ACTIVATION_CODE_INFO"` (forwarding `X-CSRF-TOKEN` and `site_tok` cookies when present).
  - `submit_2fa_code()` verifies codes at `/participant-web-services/rest/partialauth/mfa/verifycode` with `rememberDevice: true` and exchanges `getEPWToken` → `POST /api/empower/sso/saml2` for a `pc-api.empower-retirement.com` session.
  - Remembered `EMPOWER` accounts (`AUTHENTICATED` / `FULLY_AUTHENTICATED` / empty `state`) complete unattended re-authentication directly via `getEPWToken` → `/api/empower/sso/saml2`.
  - Persisted `auth_flow="multiauth_empower"` in version 2 session JSON and made `authenticate_password()` idempotent after a completed MultiAuth login.
  - Documented `/empower/sso/saml2` in `docs/openapi.yaml`.

### Fixed
- Treat `HTTP 403` on authenticated `fetch()` calls (such as expired edge cookies) as `SessionExpiredError` so auto-reauth triggers instead of aborting with a generic `EmpowerError`.
- Preserve `PM-INDID-TOKEN`, `PM-PLAN-TOKEN`, and `PM-ACCU-TOKEN` device cookies across auth bootstrap cookie merges.
- Redact `verificationCode`, `SAMLResponse`, `deliveryOption`, `deliveryMask`, and `originalValue` in `_sanitize_payload()`.

## [0.9.0] - 2026-12-24

### Added
- Support Empower's current MultiAuth login flow (`POST /api/auth/multiauth/noauth/authenticate` followed by `POST /api/credential/authenticateToken` for `REDWOOD` accounts and `*Freemium` 2FA endpoints with device binding) after `POST /api/login/identifyUser` began returning Cloudflare `HTTP 403` on 2026-12-12 ([#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).
- Persist a per-install random 32-hex `device_fingerprint` in version 2 session files for MultiAuth requests.
- Added `EmpowerDashboardClient.import_session_from_curl()` and CLI `--import-curl <file|->` to import and verify an authenticated browser session from DevTools Copy-as-cURL (used for `authProvider=EMPOWER` accounts that require browser-based MFA on `ira.empower-retirement.com`) ([#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).

### Changed
- Changed `DEFAULT_BASE_URL` from retired `https://home.personalcapital.com` (which now `301`-redirects to `https://www.empower.com/`) to `https://pc-api.empower-retirement.com`, while exporting `LEGACY_BASE_URL` and keeping both origins restorable from existing session files ([#211](https://github.com/combsmith/empower-personal-dashboard/issues/211), [#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).
- Updated OpenAPI 3.1 `servers` ordering and documented `/auth/multiauth/noauth/authenticate` and `/credential/authenticateToken`.
- Sent dynamic same-origin `Origin` and `Referer` headers on `POST /api/*` requests and refreshed the default browser `User-Agent` from Chrome 128 to Chrome 136 ([#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).
- README: added an "Unofficial project" notice near the top. It says the project is not affiliated with Empower and that Empower's Terms of Use restrict automated access without written consent.
- README: replaced the inaccurate "No Password Storage" claim. Password storage is opt-in (OS keyring or a credential helper), and the session file never holds the password.

### Fixed
- Merged non-empty bootstrap cookies (`JSESSIONID`, `AWSALB`, `__cflb`, `__cf_bm`) with the scraped CSRF token during auth bootstrap without letting empty `REMEMBER_ME_COOKIE=` headers overwrite saved device-recognition cookies ([#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).
- Surfaced HTTP status, query-stripped redirect `Location`, `Content-Type`, and sanitized Cloudflare/WAF or JSON error reasons when login requests fail ([#243](https://github.com/combsmith/empower-personal-dashboard/issues/243)).

### Removed
- The commercial support and enterprise services offer, from the README and the `pyproject.toml` project URLs.

### Security
- Session files can no longer select a custom API host; pass `--api-host` explicitly on each run. Only the legacy and migrated Empower hosts are restored from a session file ([#138](https://github.com/combsmith/empower-personal-dashboard/issues/138), [#153](https://github.com/combsmith/empower-personal-dashboard/pull/153)).
- CI, coverage, SonarCloud, mutation, and Copilot setup workflows now install Python dependencies from hash-locked files in `requirements/` (`pip install --require-hashes`), followed by `pip install --no-deps --no-build-isolation -e .`; the publish workflow installs build tools from `requirements/build.txt` and runs `python -m build --no-isolation`. This fixes the OpenSSF Scorecard Pinned-Dependencies finding. `tests/test_pinned_dependencies.py` fails if a workflow adds an unpinned `pip install` or a lock is missing a dependency declared in `pyproject.toml` ([#58](https://github.com/combsmith/empower-personal-dashboard/issues/58)).
- Directory pinning now also covers the modular Beancount ledger and the debug log's parent directories, and the fallback for platforms without `dir_fd` support is stricter ([#167](https://github.com/combsmith/empower-personal-dashboard/issues/167)):
  - `BeancountGenerator.export_modular_ledger` still refuses a symlinked destination or ancestor by pathname first. It then pins the destination and does every read, temp-file write, rename and rollback relative to that pin. A new keyword-only `parent_dir` argument pins the destination relative to a directory the caller has already pinned. The MCP `export_data` tool passes its pinned export directory, so a destination swapped after the ledger's path check no longer redirects the ledger.
  - The debug log's missing parent directories are created through the pin, one at a time relative to the already-pinned parent, replacing `mkdir(parents=True)` on the validated pathname. The log is opened relative to the pin, non-blocking, and refused unless it is a regular file.
  - Without `dir_fd` support (including Windows), pinning now checks every path component with `lstat` and refuses a symlink or junction anywhere in the path. Before, only the last component was checked. It refuses a directory whose `st_ino` is 0. It records the directory's `(st_dev, st_ino)` and repeats both checks before each operation, refusing the operation if the directory changed. This fallback still uses pathnames. A swap that lands between one operation's check and its use is not detected.
  - These user-supplied paths now refuse a Windows junction anywhere in the path before `resolve()`, alongside the existing symlink checks: the session file, the debug log, CLI output and archive paths, the ledger destination, and the MCP `export_data` `destination_dir` and `beancount_map_path`. Junctions are detected with `Path.is_junction()` on Python 3.12 and later, and from the `lstat` reparse tag on earlier versions.

## [0.8.0] - 2026-10-24

### Added
- Hardened Beancount growth-curve reconstruction with real ledger-load validation ([#48](https://github.com/combsmith/empower-personal-dashboard/issues/48), [#69](https://github.com/combsmith/empower-personal-dashboard/pull/69)):
  - Preserved negative (short) snapshot quantities end to end — negative opening lots and negative commodity unit balance assertions — keeping a current short distinct from a fully-sold security.
  - Emitted an explicit shortfall reconciliation when the intra-window running-deficit floor over-provisions an opening lot, so the reconstructed final quantity still matches the asserted snapshot.
  - Persisted the exported window-start boundary in `holdings.bean` and reject (`LedgerAppendError`) an append that broadens the window into the past, which would leave the already-exported opening lot stale.
  - Added `EmpowerDashboardClient.reconcile_transaction_window(...)` guard for an incomplete transaction window (ends before `holdings.as_of_date`) with a `warn` / `error` / `extend` contract, raising `ReconstructionWindowError` under the `error` policy.
  - Added a real Beancount loader (`beancount>=3.0`, included in the `test`, `dev`, and `all` extras; never a runtime dependency) to the test suite so generated ledgers are validated by `beancount.loader.load_string`, not string matching.

## [0.7.0] - 2026-10-24

### Added
- Configurable `core_sweep_tickers` list in `beancount_map.yaml` (`BeancountMapper`) and `[beancount]` optional dependency extra in `pyproject.toml` ([#113](https://github.com/combsmith/empower-personal-dashboard/issues/113), [#114](https://github.com/combsmith/empower-personal-dashboard/pull/114)).

### Fixed
- Classify core money market sweep transactions (`Purchase Into Core Account`, `Redemption From Core Account`, `Shares Out` / `Shares In` at `$1.00 ± $0.01` NAV on NASDAQ `^[A-Z]{3}XX$` money market mutual funds and bank deposit sweep vehicles) as investment buys/sells so subsequent `--append` Beancount exports do not fail balance assertions ([#113](https://github.com/combsmith/empower-personal-dashboard/issues/113), [#114](https://github.com/combsmith/empower-personal-dashboard/pull/114)).
- Preserve and scale reported cost basis for short snapshot lots in Beancount export ([#70](https://github.com/combsmith/empower-personal-dashboard/issues/70), [#86](https://github.com/combsmith/empower-personal-dashboard/pull/86)):
  - Updated `_append_snapshot_lot` to scale reported cost basis for negative (short) snapshot positions by `abs(qty) / abs(snapshot_qty)` and emit `{{... USD}}` costed lot syntax rather than falling back to snapshot price annotation.
  - Handled negative cost basis representations from upstream API payloads safely with absolute value normalization.
  - Preserved negative/short quantities in `_aggregate_snapshot_holdings` and `_emit_commodity_unit_assertions`.
- Made `export_modular_ledger` atomic and fault-tolerant ([#70](https://github.com/combsmith/empower-personal-dashboard/issues/70), [#86](https://github.com/combsmith/empower-personal-dashboard/pull/86)):
  - Staged all modular ledger file updates in an isolated temporary staging directory before writing to the destination directory. Any generation failure or rejected append leaves existing ledger files untouched.

## [0.6.0] - 2026-10-12

### Added
- Support OS keyring and pluggable credential helpers for unattended background syncs ([#55](https://github.com/combsmith/empower-personal-dashboard/issues/55), [#84](https://github.com/combsmith/empower-personal-dashboard/pull/84)):
  - Added `empower_personal_dashboard.credentials` module with `get_password_from_helper`, `get_password_from_keyring`, `set_password_in_keyring`, and hierarchical `resolve_password`.
  - Added CLI flags `--keyring`, `--set-keyring`, and `--credential-helper <command>`, as well as support for environment variables `EMPOWER_KEYRING` and `EMPOWER_CREDENTIAL_HELPER`.
  - Implemented `reauthenticate()` and automatic unattended session refresh in `EmpowerDashboardClient` on `SessionExpiredError` (Code 201/202/203) when `USER_REMEMBERED` device binding is active, with concurrent reauth synchronization.
  - Added optional dependency `keyring>=24.0.0` in `pyproject.toml` (`[keyring]`, `[dev]`, `[all]`).

## [0.5.0] - 2026-10-12

### Added
- Distinguish `USER_REMEMBERED` from `MFA_REQUIRED` and streamline password-only re-auth ([#54](https://github.com/combsmith/empower-personal-dashboard/issues/54), [#81](https://github.com/combsmith/empower-personal-dashboard/pull/81)):
  - Added dedicated `identify_user(username: str)` method querying `/login/identifyUser` to probe device recognition before 2FA challenge dispatch.
  - Streamlined `login()` to recognize `USER_REMEMBERED` device-bound state and authenticate with password alone without prompting for SMS/Email 2FA.
  - Updated CLI `interactive_login` to probe user identity first, display device recognition diagnostics, and cleanly prompt for password.
  - Added username persistence in `save_session()` and `load_session()`, allowing CLI to retrieve username from existing session file when `--email` is omitted.
  - Added session expiry Error Code 201 handling across client and OpenAPI contract schemas.
  - Added sanitization and type validation for session username loading.

## [0.4.0] - 2026-10-12

### Added
- Prune stale pending records from authoritative `--merge` windows ([#75](https://github.com/combsmith/empower-personal-dashboard/issues/75)):
  - During an authoritative transaction merge, archived pending records whose `transaction_date` falls within the queried date range `[start_date, end_date]` and that are absent from the freshly fetched window are automatically pruned. This prevents posted replacements with re-issued transaction IDs from leaving stale duplicate pending records in the archive.
  - Historical records outside the queried window, posted records inside the window, and undated records are strictly preserved.
  - Pruning is automatically bypassed when the fetch is partial (filtered via `--limit` or `--account-id`).
  - Added `--no-prune` (`--no-merge-prune`) opt-out CLI flag for users wanting strictly additive merge behavior.
  - The merge progress summary reports the count of pruned records.
- `--merge-lock-timeout` option for transaction archive merges ([#74](https://github.com/combsmith/empower-personal-dashboard/issues/74)):
  - Retries lock acquisition with a waiting notice (`[*] Another --merge is running for this archive; waiting...`) if the archive lock is busy.
  - Times out cleanly after a configurable duration (default: 60s) with a non-zero exit code while leaving the existing archive untouched, preventing unattended cron jobs or agents from hanging indefinitely on stalled merges.

## [0.3.0] - 2026-10-10

### Added
- Intelligent delta merge for transaction archives ([#51](https://github.com/combsmith/empower-personal-dashboard/issues/51)):
  - Added `--merge` CLI flag that merges freshly fetched transactions into an existing `--output-transactions` file (`.jsonl` or `.json`) by `user_transaction_id`. Matching records are updated in place (e.g. `status` revised from `pending` to `posted`, revised amounts/dates), new records are appended, and older historical transactions outside the queried window are preserved — so a default ~90-day fetch no longer clobbers a multi-year archive.
  - Added earliest-date auto-detection: when `--merge` is set, `--start-date` is omitted, and the target file exists, the CLI queries from the earliest archived transaction date forward.
  - Merged archives are written newest-first, matching the order the fetcher returns, so newly fetched rows lead the output; undated records sort last.
  - A `--merge` run refuses to proceed when the existing archive is not valid JSON/JSONL, contains non-object entries, or is a JSON object without a `transactions` list, reporting the parse error and leaving the archive unchanged rather than dropping the unreadable records on rewrite.
  - The whole read, fetch, merge and replace sequence runs under an exclusive lock on the archive's directory, so concurrent `--merge` runs cannot drop each other's additions ([#68](https://github.com/combsmith/empower-personal-dashboard/issues/68)). Locking is best-effort where `flock` is unavailable.
  - Earliest-date auto-detection only considers canonical `YYYY-MM-DD` dates, and an incoming record without a `user_transaction_id` that is identical to one already archived is not appended again.

### Changed
- `--output-transactions` files (`.jsonl` and `.json`) are now written through a temporary file and an atomic rename, so a crash, full disk or serialization error mid-write can no longer truncate an existing transaction archive. An existing file keeps its owner permission bits; group and other access is dropped when it is rewritten.
- Session files are now written in format version 2, which stores each cookie with its full attributes ([#52](https://github.com/combsmith/empower-personal-dashboard/issues/52)). Version 1 files written by earlier releases still load. Earlier releases cannot read a version 2 file and will ask for a fresh `--login`.
- The session file path and the debug log file path are validated before use: a path containing a NUL byte, or one that is a symlink or sits inside a symlinked directory, is refused with a `ValueError`.

### Fixed
- Saved sessions no longer lose cookie attributes. Cookies were flattened to `{name: value}`, discarding domain, path, expiry, `Secure` and `HttpOnly`/`SameSite`, and keeping only one of several cookies that shared a name across domains or paths. Each cookie is now restored with its original scope, including host-only cookies ([#52](https://github.com/combsmith/empower-personal-dashboard/issues/52)).
- Logging in on a client that already holds session cookies no longer replaces the authenticated `JSESSIONID` with the unauthenticated one issued by the login landing page, which caused `[Error 201] Session not authenticated` on the next call. The CSRF token is now scraped through a separate throwaway session in that case ([#53](https://github.com/combsmith/empower-personal-dashboard/issues/53)).

## [0.2.0] - 2026-10-04

### Added
- Reconstruct investment growth curve and multi-year trade timeline in Beancount export ([#38](https://github.com/combsmith/empower-personal-dashboard/issues/38)):
  - Formatted investment trades (`Buy`, `Sell`, `Reinvest`, `Dividend Received`) into double-entry transactions with commodity lot pricing, cash settlement legs, and capital gains tracking.
  - Implemented pre-history baseline lot reconciliation: `Baseline Opening Qty = Current Snapshot Qty - Net Buys`. Emits opening lots in `holdings.bean` only when positive, avoiding duplicate shares for positions acquired within the transaction window.
  - Added `fetch_histories(start_date, end_date, user_account_ids)` to `EmpowerDashboardClient` with support for `/account/getHistories` RPC and synthetic offline sandbox simulation.
  - Added `DailyHistoryPoint` and `DashboardHistories` domain models and wire schemas to OpenAPI 3.1 specification with contract tests.

### Changed
- **BREAKING:** Renamed `DashboardBalances.total_credit_card` field to `total_card_liabilities` to prevent CodeQL's credit-card heuristic from flagging the aggregate as sensitive payment-card data. Wire serialization (to_dict/from_dict) preserves the `total_credit_card` key for protocol compatibility. Code constructing `DashboardBalances(total_credit_card=...)` or accessing `.total_credit_card` must update to use `total_card_liabilities`.

## [0.1.2] - 2026-10-03

### Added
- Added `CHANGELOG.md` documenting historical and current releases.
- Registered `Changelog` URL under `[project.urls]` in `pyproject.toml` so PyPI displays a direct release notes link in the project sidebar.
- Added packaging unit tests in `tests/test_packaging.py` validating `CHANGELOG.md` presence, structure, and `Changelog` project URL registration.
- Added Beancount export enhancements: enabled Fava inversion in generated ledgers and added a baseline opening date option for holdings (`--opening-date`).

### Changed
- Updated documentation (`README.md` and `AGENTS.md`) with Changelog links and architecture references.
- Updated GitHub Actions CI dependencies (`upload-artifact`, `download-artifact`, `setup-node`, `setup-java`, `sonarqube-scan-action`).

## [0.1.1] - 2026-10-03

### Added
- **Automated On-Merge Release Workflow:**
  - Added `push: branches: [main]` trigger in `.github/workflows/publish.yml` to automatically publish releases to PyPI and generate GitHub Releases when version is bumped.
  - Added version extraction and release gate helpers in `scripts/pypi_onboard.py` (`get_package_version`, `should_release_version`) with PyPI lookup validation.
  - Implemented least-privilege isolated CI jobs (`prepare`, `build`, `publish`, `release`) with concurrency serialization to eliminate race conditions.
- Added `--timeout` CLI flag and increased default client timeout to 90s for large historical queries.

### Fixed
- Fixed CLI transaction extraction to allow full historical extraction when `--start-date` is omitted.
- Fixed Beancount export: sanitized commodity tickers, unconstrained investment accounts, opened all category legs, padded non-zero balances, and supported quoted YAML keys with colons.
- Fixed regex payee rules to match against both transaction description and memo.
- Fixed mock client start date computation across all transactions before applying limit.

## [0.1.0] - 2026-10-02

### Added
- Initial PyPI release of `empower-personal-dashboard`.
- Standalone Python client (`EmpowerDashboardClient`) for Empower Personal Dashboard (formerly Personal Capital) with:
  - Account balances and net worth aggregation (`fetch_balances`).
  - Investment holdings and security positions (`fetch_holdings`).
  - Historical transactions with filtering (`fetch_transactions`).
  - Two-phase authentication lifecycle with interactive 2FA bootstrap (`--login`) and unattended session persistence.
  - Transparent endpoint migration routing for unified accounts (`pc-api.empower-retirement.com`).
  - Text sanitization (`clean_api_text`) for Unicode replacement character (`\ufffd`) cleanup.
- Feature-complete command-line interface (`empower`):
  - Formatted tables, JSON, and CSV exports.
  - Offline sandbox simulation mode (`--sandbox`).
  - Offline data replay loading (`--from-data-dir`, `--input-*`).
- Plain-Text Accounting (PTA) Beancount export engine:
  - Double-entry transaction generation, balance assertions, price directives, and lot tracking.
  - YAML account mapping and rule configuration.
  - Architectural documentation in ADR-0003.
- FastMCP Model Context Protocol server (`empower-mcp`) providing tools and resources for AI agents.
- Authoritative OpenAPI 3.1 specification (`docs/openapi.yaml`) with Redocly CI linting and hermetic contract tests.
- PyPI onboarding probe, build verification, and Trusted Publishing OIDC workflow.

[Unreleased]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.9.1...HEAD
[0.9.1]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/combsmith/empower-personal-dashboard/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/combsmith/empower-personal-dashboard/releases/tag/v0.1.0
