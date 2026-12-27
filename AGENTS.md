# AGENTS.md — Agent Guidelines & Project Standards

This file defines project-specific development standards for **cloudalbumsync**.
It follows the [AGENTS.md convention](https://agents.md/) and inherits organization-wide engineering standards from [`combsmith/.github/AGENTS.md`](https://github.com/combsmith/.github/blob/main/AGENTS.md).

## Agent Instruction Files & Topic Docs

This file is the single source of project-specific agent instructions, complemented by organization path-scoped rules under `.github/instructions/`. `CLAUDE.md` and `GEMINI.md` are exactly the one line `@AGENTS.md`, and `.github/copilot-instructions.md` is the verbatim org pointer file. Do not add rules to them; place guidance here or under `docs/`.

- Read [docs/developer-quick-reference.md](docs/developer-quick-reference.md) before running local commands, editing modules, or regenerating dependency locks.
- Read [docs/claude-code-settings.md](docs/claude-code-settings.md) before modifying `.claude/settings.json`.
- Read [docs/beta-soak-checklist.md](docs/beta-soak-checklist.md) before changing `cas` commands, status names or the canary message that beta testers are told to expect.
- Read [docs/adr/README.md](docs/adr/README.md) before changing spool pruning, dynamic skip-list logic, two-phase ledger confirmation, the JXA/PhotoKit bridge, incremental Immich polling (ADR-0005), album ownership or the `forward_mirror` settings ([ADR-0007](docs/adr/0007-forward-album-mirror.md)), or macOS test/hardware gating (ADR-0004).

## Project Overview & Architecture

`cloudalbumsync` (`cas` CLI and `cloudalbumsync-mcp` stdio server) provides a resilient, local-first bridge from a macOS Photos library (including libraries synced via the iCloud service) to a NAS and self-hosted Immich External Library.

- `src/cloudalbumsync/_safe_io.py`: `PinnedDir` (`O_NOFOLLOW`, `dir_fd`), bounded JSONL reader, SSH/host/path validators, SQLite URI escaping, and trusted-binary resolution.
- `src/cloudalbumsync/sanitizers.py`: ANSI/OSC stripping, SwiftBar `|` neutralization, MCP `Cf` stripping, CSV formula escaping, and log redaction.
- `src/cloudalbumsync/credentials.py`: Hierarchical API-key resolution (env → `0600` secrets file → verified `shell=False` helper → macOS Keychain → `keyring`); a named profile never uses the environment variable. Heartbeat ping URLs (`resolve_heartbeat_url`) and the administrator scan key (`resolve_scan_api_key`) use the same sources except the helper, which must never run for them; errors never repeat a value, and the bridge key lookup must never return the scan key.
- `src/cloudalbumsync/config.py`, `lock.py`, `canary.py`: XDG config validation, boot-time/PID-start run lock, `flock` run slot shared by all configs of a macOS user (taken after the run lock), WAL-safe `Photos.sqlite` canary, and System Photo Library + TCC checks.
- `src/cloudalbumsync/profiles.py`: Named profiles (`cas --profile`): strict name validation, per-profile default paths and Keychain account, config-path-to-profile mapping, the list of the default config plus all named profiles, and the local-only check that no two of them share folders, a Photos library or a NAS path.
- `src/cloudalbumsync/photos_contract.py`: Declarative contract of the `Photos.sqlite` tables and columns a sync depends on (join tables matched by pattern), the missing-item check used by the canary, and the display-only `PLModelVersion` reader.
- `src/cloudalbumsync/schema_fingerprint.py`: Allow-list manifest of the `Photos.sqlite` layout for `cas doctor --schema-fingerprint` (canonical JSON, SHA-256 digest, fixed path-free errors); never add row values, row counts, SQL defaults or paths, and never call it from MCP, `cas status` or a LaunchAgent.
- `src/cloudalbumsync/tcc_identity.py`: Interpreter code-signing identity (real path, `Python.app`, `cdhash`, designated requirement, team ID) captured via trusted `codesign`, `0600` `tcc_identity.json` baseline, and path/requirement drift detection; never opens `TCC.db`.
- `src/cloudalbumsync/pause.py`: `cas pause` / `cas resume` state in `pause_state.json` (atomic, mode `0600`), with expiry evaluated at read time and no writes from status, doctor, or MCP.
- `src/cloudalbumsync/run_gate.py`: Gate (`full`, `flush_only`, `pause`) combining the user pause, the `power` policy (battery, Low Power Mode) and the `network` policy (hotspot, Low Data Mode), checked by `cas sync`, `export` and `flush` before the state store and run lock, and again during an export. Also holds the `export_hold.json` record of automatic holds, written only by `cas sync` and `cas export`.
- `src/cloudalbumsync/sync_db.py`, `spool.py`, `transfer.py`: Signature-aware dynamic skip lists, exponential backoff quarantine, disk guard, `openrsync` transfer, skip-list-before-prune invariant, TOCTOU-safe pruning, post-prune `cas-manifest.json` upload (`update_archive_manifest`, which never raises and keeps host, user and album names out of its warnings), and DR backup.
- `src/cloudalbumsync/power.py`: Failure-tolerant `pmset` reader for the power source and Low Power Mode (`unknown` off macOS or on any failure).
- `src/cloudalbumsync/network_cost.py`: Failure-tolerant reader for metered connections (`None` off macOS or on any failure) through the bundled Swift helper. Only the first gate check of a run may compile it, after `xcode-select -p` succeeds; status, doctor and MCP never compile or run it. Never read or store interface names, SSIDs or addresses.
- `src/cloudalbumsync/swift_helper.py`: Shared compile-and-cache code for the bundled Swift helpers (`state_dir/bin`, mode `0700`, name keyed by source hash, built in a temporary folder and moved into place).
- `src/cloudalbumsync/remote_probe.py`: Opt-in `--probe-remote` NAS probe with a fixed read-only remote program allow-list, a shared 20-second SSH time budget, probe results free of host, user, and remote path, and the last result saved as `remote_probe.json` (mode `0600`, counts and states only) for doctor, MCP, and the bridge mount warning.
- `src/cloudalbumsync/remediation.py`: The one table of fixed remediation hints for NAS probe states, drift issues, Immich canary warnings, and heartbeat problems; every new state needs a hint.
- `src/cloudalbumsync/remote_sample.py`: Pure helpers for the probe's weekly rotating archive sample (selection, path screening, size-bounded batches, GNU/BusyBox/FreeBSD `stat` parsing, example-path redaction).
- `src/cloudalbumsync/archive_manifest.py`: Immutable records, pure builder and merge (carry-over of photos that left the library), deterministic writer, content digest and strict, size-limited reader of `cas-manifest.json` (ADR-0006). Keep it free of network, SSH and Photos access, keep file content out of its errors, and raise `SCHEMA_VERSION` for any change to the fields.
- `src/cloudalbumsync/restore_check.py`: Pure comparison (no network, file or Photos access) of manifest, file check, sidecar keywords and live snapshot, with the text report of `cas restore --verify` (ADR-0006 section 5). Anything the caller could not read counts as not verified, never as recovered.
- `src/cloudalbumsync/restore_verify.py`: Collects the data for `cas restore --verify`: library marker, manifest, live library, a `stat` of every listed file and the keywords of every sidecar found, within one 30-minute budget. `cat` replies for several sidecars carry no names, so keep the size check of `split_reply` before assigning keywords. It takes no run lock, never writes to `state_dir` (so never call `refresh_photos_snapshot` or open `SyncStateStore` for writing), uses only `READ_ONLY_PROGRAMS`, and keeps the NAS host, user and path out of its errors.
- `src/cloudalbumsync/sidecar_xmp.py`: Pure parser of the `dc:subject` keywords in an XMP sidecar, and splitter of a `cat` reply for several of them. Sidecars are untrusted: it refuses document type and entity declarations, NUL bytes and files above 1 MiB, and returns `None` instead of raising.
- `src/cloudalbumsync/ledger.py`, `immich.py`, `reconciler.py`, `photos_jxa.py`: NFC `export.db` path index, dual `immich_api`/`jsonl_queue` intake, two-phase WAL-lag confirmation, tombstones, non-interpolated JXA batches, and PhotoKit removal wrapper.
- `src/cloudalbumsync/forward_mirror.py`: Read-only plan of the Photos-to-Immich album mirror (ADR-0007) for `cas bridge --forward-albums --dry-run`: pure album selection, asset map, match rate and photo counts, plus `plan_mirror`, which may send only version, asset search, album list and album member requests. `forward_mirror.json` (mode `0600`) is a report with counts only; never plan from it or put album names, paths or ids in it.
- `src/cloudalbumsync/stacks.py`: Pure planner (no network, file or clock access) that groups the timeline assets of one Apple photo into Immich stacks by UUID (not file names), with cover first by `media_priority` and `_edited` stem from `reconciler.py`, file type by name/extension, and counts skipped photos by reason.
- `src/cloudalbumsync/bridge_state.py`: `bridge_sync_state.json` (last full sweep, config fingerprint, asset watermark, album membership cache without names or paths) and the pure full-or-incremental decision; the watermark is the newest `updatedAt` from Immich, never the local clock, and only full sweeps plan album removals (ADR-0005).
- `src/cloudalbumsync/heartbeat.py`: `Heartbeat` payload (status, fixed codes and version only), the one table from exception class to layer and reason code, one request builder per provider (Healthchecks, Uptime Kuma, ntfy) that returns `None` for an event the provider does not send, and the sender, which returns `sent`, `unsent`, `rejected` or `skipped` and never raises. A library module without config, output or state files. Never put exception text, a profile name or any part of the ping URL in a payload, result or log line; a new class in `exceptions.py`, held status or health layer needs a code. `_RunHeartbeats` in `cli.py` sends the pings of `cas sync` and `cas flush`: `start` once the run has its locks, and one final ping after the run lock is released. Nothing about a ping may change the exit code, standard output or notifications of a run, and `health.py` must not import the sender.
- `src/cloudalbumsync/heartbeat_state.py`: `heartbeat_sync.json` and `heartbeat_flush.json` (mode `0600`): time, outcome and fixed text of the last final ping, plus the payload while it is `unsent`; never the URL. Read as untrusted: an unlisted code or a time in the future drops the record. `_RunHeartbeats.prepare` in `cli.py` first deletes the `unsent` result of its own command, then resends the other command's, if it is at most 24 hours old. A file problem never fails a run. The doctor `heartbeat` check only reads, and its top-level `state` must stay `ok`, `not_available` or `not_applicable`.
- `src/cloudalbumsync/health.py`, `notify.py`, `launchd.py`, `sandbox.py`, `mcp_server.py`, `cli.py`: Four-layer observability, `Aqua` LaunchAgents, sandbox demo, and read-only `stdio` MCP server. `evaluate_profiles` in `health.py` serves `cas status --all` and `cas_list_profiles`: it catches errors per profile and redacts reports and reasons; keep per-profile logic out of `evaluate_health`.
- `src/cloudalbumsync/templates/`: `AlbumRemoveHelper.swift`, `NetworkCostHelper.swift`, `swiftbar.15m.sh`, CSP-protected `dashboard.html`, and `xmp_sidecar_no_persons.mako` (osxphotos' XMP template without person names and faces, used for `spool.xmp_person_names: false`). Mako templates run code: always pass osxphotos the packaged file, never one from `state_dir` or the config. Keep the MIT notice and compare changes with the pinned osxphotos copy in `tests/fixtures/sidecars/`.

## Local Development Commands

- Install (hash-locked): `python -m pip install --require-hashes -r requirements/ci.txt && python -m pip install --no-deps --no-build-isolation -e .`
- Lint: `ruff check .`
- Format check: `ruff format --check .`
- Type check: `mypy src tests scripts`
- Test & coverage: `pytest --cov=cloudalbumsync --cov-report=term-missing --cov-fail-under=90`
- Wheel build & verify: `python -m build --no-isolation && twine check --strict dist/*`
- Sandbox demo: `cas status --sandbox`

## Required Environment Variables

- `CLOUDALBUMSYNC_IMMICH_API_KEY`: Optional at runtime (recommended via `~/.config/cloudalbumsync/secrets.env` mode `0600` or macOS Keychain for unattended `launchd` runs). Not needed for unit tests or `--sandbox`.
- `CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY`: Optional administrator key for `immich.scan_after_transfer` (no effect yet), stored like the ping URLs below (Keychain account `library-scan`, plus `-<name>` for a named profile).
- `CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL`, `CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL`: Optional secret ping URLs for every `monitoring.provider` except `disabled`, stored like the API key (Keychain accounts `heartbeat-sync` and `heartbeat-flush`, plus `-<name>` for a named profile). LaunchAgents do not receive environment variables, so use the secrets file for scheduled runs.
- `CLOUDALBUMSYNC_SANDBOX`: Set to `1` to serve deterministic synthetic data from `cloudalbumsync-mcp`.
- Never commit real API keys, personal library paths, household names, or private LAN/Tailscale IP addresses.

## Security & Secrets Hygiene

- Keep runtime credentials (`CLOUDALBUMSYNC_IMMICH_API_KEY`, SSH keys) in environment variables, `~/.config/cloudalbumsync/secrets.env` (mode `0600`), or macOS Keychain; API-key resolution may also use the verified `shell=False` helper or `keyring` — never in YAML config, logs, or commits.
- Use `PinnedDir` (`O_NOFOLLOW`, `dir_fd`), `shell=False` subprocess calls, strict SSH host-key verification (`BatchMode=yes`, `StrictHostKeyChecking=yes`), and `cas doctor --redact` / `sanitizers.py` before surfacing dynamic strings or diagnostics.
- Keep every workflow dependency installation hash-locked via `requirements/*.txt` (`--require-hashes`); local package installs outside those locks are allowed only with `--no-deps`, and keep `gitleaks` green on committed history before pushing.
- Never commit real API keys, personal library paths, household names, or private LAN/Tailscale IP addresses.

## Testing Approach & Code Style

- Hermetic unit and compliance tests live under `tests/` (`pytest`, branch coverage `>= 90%`).
- Every workflow `pip install` must stay hash-locked via `requirements/*.txt` (`tests/test_pinned_dependencies.py`).
- Do not add inline suppression markers without rule IDs and reasons (`tests/test_nosonar_markers.py`), and prefer refactoring over suppressions.
- Keep `src/cloudalbumsync/` functions small, strictly typed (`mypy --strict`), and formatted with `ruff` (`line-length = 100`, Python 3.11 target).
- Do **not** put `osxphotos` into `pyproject.toml` runtime `dependencies`; it ships macOS-only `pyobjc-*` wheels that break Linux CI hash-locked installs.
- Follow [ADR-0004](docs/adr/0004-macos-testing-and-hardware-gating-strategy.md) for macOS test gating: keep multi-version checks hermetic in Linux/hosted-macOS CI, treat personal Mac validation as single latest-macOS milestone gates only, and never register a personal Mac as a public-repo self-hosted runner.
