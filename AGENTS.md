# AGENTS.md — Agent Guidelines & Project Standards

This file defines project-specific development standards for **cloudalbumsync**.
It follows the [AGENTS.md convention](https://agents.md/) and inherits organization-wide engineering standards from [`combsmith/.github/AGENTS.md`](https://github.com/combsmith/.github/blob/main/AGENTS.md).

## Agent Instruction Files & Topic Docs

This file is the single source of project-specific agent instructions, complemented by organization path-scoped rules under `.github/instructions/`. `CLAUDE.md` and `GEMINI.md` are exactly the one line `@AGENTS.md`, and `.github/copilot-instructions.md` is the verbatim org pointer file. Do not add rules to them; place guidance here or under `docs/`.

- Read [docs/developer-quick-reference.md](docs/developer-quick-reference.md) before running local commands, editing modules, or regenerating dependency locks.
- Read [docs/claude-code-settings.md](docs/claude-code-settings.md) before modifying `.claude/settings.json`.
- Read [docs/beta-soak-checklist.md](docs/beta-soak-checklist.md) before changing `cas` commands, status names or the canary message that beta testers are told to expect.
- Read [docs/adr/README.md](docs/adr/README.md) before changing spool pruning, dynamic skip-list logic, two-phase ledger confirmation, the JXA/PhotoKit bridge, incremental Immich polling (ADR-0005), album ownership or the `forward_mirror` settings ([ADR-0007](docs/adr/0007-forward-album-mirror.md)), how hidden photos are exported, archived or shown ([ADR-0008](docs/adr/0008-hidden-photos-policy.md)), Immich requests or version checks ([ADR-0009](docs/adr/0009-supported-immich-versions.md)), or macOS test/hardware gating (ADR-0004).

## Project Overview & Architecture

`cloudalbumsync` (`cas` CLI and `cloudalbumsync-mcp` stdio server) provides a resilient, local-first bridge from a macOS Photos library (including libraries synced via the iCloud service) to a NAS and self-hosted Immich External Library.

- `src/cloudalbumsync/_safe_io.py`: `PinnedDir` (`O_NOFOLLOW`, `dir_fd`), bounded JSONL reader, SSH/host/path validators, SQLite URI escaping, and trusted-binary resolution.
- `src/cloudalbumsync/sanitizers.py`: ANSI/OSC stripping, SwiftBar `|` neutralization, MCP `Cf` stripping, CSV formula escaping, and log redaction.
- `src/cloudalbumsync/credentials.py`: Hierarchical API-key resolution (env → `0600` secrets file → verified `shell=False` helper → Keychain → `keyring`); named profiles skip env. `resolve_heartbeat_url` and `resolve_scan_api_key` omit the helper; errors hide values; bridge key lookup never returns the scan key.
- `src/cloudalbumsync/config.py`, `lock.py`, `canary.py`: XDG config validation, boot/PID-start run lock, cross-config `flock` run slot (after run lock), WAL-safe `Photos.sqlite` canary, and System Photo Library + TCC checks.
- `src/cloudalbumsync/profiles.py`: Named profiles (`cas --profile`): strict name validation, per-profile paths/Keychain account, config mapping, profile listing, and local isolation check (no shared dirs, library, or NAS path).
- `src/cloudalbumsync/photos_contract.py`: Declarative `Photos.sqlite` table/column contract (pattern join tables), canary missing-item check, and display-only `PLModelVersion` reader.
- `src/cloudalbumsync/immich_contract.py`: Declarative contract of the Immich endpoints `cas` calls: API key permission, the fields it sends, the answer fields it reads (null, missing, compared values) and their version limits, which are defined only here. Add every new Immich call, sent field or answer field to it, wherever it is read; `tests/test_immich_contract.py` checks the requests only. Never use Immich schema names, and keep it free of network, file and clock access.
- `src/cloudalbumsync/schema_fingerprint.py`: Allow-list `Photos.sqlite` layout manifest for `cas doctor --schema-fingerprint` (canonical JSON, SHA-256, fixed path-free errors); no values/counts/defaults/paths; never called from MCP, status, or LaunchAgent.
- `src/cloudalbumsync/tcc_identity.py`: Interpreter code-signing identity (`Python.app`, `cdhash`, requirement, team ID) via trusted `codesign`, `0600` `tcc_identity.json` baseline, drift check; never opens `TCC.db`.
- `src/cloudalbumsync/pause.py`: `cas pause`/`resume` in atomic `0600` `pause_state.json`; expiry evaluated on read; no writes from status/doctor/MCP.
- `src/cloudalbumsync/run_gate.py`: `full`/`flush_only`/`pause` gate (pause, `power`, `network`), checked before store/lock and during export; owns `export_hold.json` (`sync`/`export` only).
- `src/cloudalbumsync/sync_db.py`, `spool.py`, `transfer.py`: Dynamic skip lists, backoff quarantine, disk guard, `openrsync` transfer, skip-list-before-prune, TOCTOU-safe pruning, `sent_photos` (30-day send/first-seen; failures ignored; `measure_visibility` delay never changes status), `library_presence` (per-library/photo leave time & Shared Library flag via `update_library_presence` after forced `sync`/`export` snapshot; failures emit one fixed warning; check `synced_assets` too — never derive missing photos from `synced_assets` alone), post-prune `cas-manifest.json` upload (`update_archive_manifest`, non-raising, redacted warnings), and DR backup.
- `src/cloudalbumsync/power.py`: Failure-tolerant `pmset` power/Low Power Mode reader (`unknown` off macOS or on failure).
- `src/cloudalbumsync/network_cost.py`: Metered-network reader (`None` off macOS/failure) via bundled Swift helper; only first gate check compiles (after `xcode-select -p`); status/doctor/MCP never compile/run; no interface names, SSIDs, or addresses.
- `src/cloudalbumsync/swift_helper.py`: Compile-and-cache helper (`state_dir/bin`, `0700`, source-hash name, atomic move).
- `src/cloudalbumsync/remote_probe.py`: Opt-in `--probe-remote` NAS probe (fixed read-only allow-list, 20s SSH budget, host/user/path-free); saves `0600` `remote_probe.json` (counts/states only) for doctor, MCP, and mount warning.
- `src/cloudalbumsync/remediation.py`: Single table of fixed hints for NAS probe, drift, Immich canary, and heartbeat states; every new state needs a hint.
- `src/cloudalbumsync/remote_sample.py`: Pure weekly rotating sample helpers (selection, screening, bounded batches, `stat` parsing, path redaction).
- `src/cloudalbumsync/archive_manifest.py`: Immutable records, pure build/merge (carries over departed photos), deterministic writer, digest, and strict size-limited `cas-manifest.json` reader (ADR-0006; no network/SSH/Photos; content-free errors). Bump `SCHEMA_VERSION` on field changes; older versions stay readable with their own fields. `persons` is `None` when unknown; `spool.xmp_person_names: false` drops names after merge.
- `src/cloudalbumsync/restore_check.py`: Pure `cas restore --verify` comparison/report (ADR-0006 §5; no network/file/Photos); unread inputs count as not verified, never recovered.
- `src/cloudalbumsync/restore_verify.py`: Read-only `cas restore --verify` collector (30-min budget, `READ_ONLY_PROGRAMS`, no lock/state writes, redacted errors); keep `split_reply` size checks.
- `src/cloudalbumsync/sidecar_xmp.py`: Pure `dc:subject` XMP parser and multi-reply splitter; untrusted input (rejects DTD/entities/NUL/>1 MiB), returns `None` instead of raising.
- `src/cloudalbumsync/ledger.py`, `immich.py`, `reconciler.py`, `photos_jxa.py`: NFC `export.db` index, dual `immich_api`/`jsonl_queue` intake, two-phase WAL-lag confirmation, tombstones, non-interpolated JXA batches, and PhotoKit removal wrapper.
- `src/cloudalbumsync/library_scan.py`: Post-transfer library match and single scan request (`immich.scan_after_transfer`, scan key only); non-raising, saves `0600` `immich_scan.json` (time/outcome only) with one fixed warning. `load_scan_request` serves bridge layer; `immich_scan_key` doctor check reuses lookup/match and never scans.
- `src/cloudalbumsync/forward_mirror.py`: Read-only `cas bridge --forward-albums --dry-run` planner (ADR-0007; read-only Immich calls only). `forward_mirror.json` (`0600`) holds counts only — never plan from it or store names, paths or ids.
- `src/cloudalbumsync/stacks.py`: Pure planner (no network, file or clock access) that groups the timeline assets of one Apple photo into Immich stacks by UUID (not file names), with cover first by `media_priority` and `_edited` stem from `reconciler.py`, file type by name/extension, and counts skipped photos by reason.
- `src/cloudalbumsync/people.py`: Pure count (no network, file or Photos access) for `cas bridge --plan-people`: names of archived photos against the people in Immich. Compare names with `str.lower()` only, as Immich does, and return numbers, never names; the command's errors must hold no names or paths.
- `src/cloudalbumsync/hidden_photos.py`: Pure count (no network, file or Photos access) of the photos hidden in Apple Photos that Immich shows, with the states and fixed hints of the `hidden_exposure` check of `cas doctor --probe-immich`. `health.py` collects its data and must never refresh the snapshot for it. Anything that could not be read gets its own state, never `ok`.
- `src/cloudalbumsync/deleted_photos.py`: Pure count (no network, file or Photos access) of the photos that are archived but gone from Apple Photos and that Immich shows, with the states and fixed hints of the `deleted_exposure` check of `cas doctor --probe-immich`. A photo is gone only if the local manifest and the saved snapshot both say so. `health.py` collects its data, shares one Immich scan with `hidden_exposure`, and must never refresh the snapshot for it. Anything that could not be read or looked up gets its own state, never `ok`.
- `src/cloudalbumsync/bridge_state.py`: `bridge_sync_state.json` (last full sweep, config fingerprint, asset watermark, album membership cache without names or paths) and the pure full-or-incremental decision; the watermark is the newest `updatedAt` from Immich, never the local clock, and only full sweeps plan album removals (ADR-0005).
- `src/cloudalbumsync/heartbeat.py`: Pure `Heartbeat` payload (fixed codes/version only), exception-to-code table, provider builders (Healthchecks, Uptime Kuma, ntfy), and non-raising sender (`sent`/`unsent`/`rejected`/`skipped`). Never log exception text, profile, or URL; new exceptions/statuses/layers need a code. `_RunHeartbeats` pings `sync`/`flush` without altering exit code/stdout/notifications; `health.py` must not import sender.
- `src/cloudalbumsync/heartbeat_state.py`: `0600` `heartbeat_{sync,flush}.json` (never the URL; untrusted reads drop unlisted codes/future times). `_RunHeartbeats.prepare` clears its own `unsent` and retries the other's (≤24h); I/O errors never fail runs. Doctor `heartbeat` is read-only (`ok`/`not_available`/`not_applicable`).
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
- `CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY`: Optional administrator key for `immich.scan_after_transfer`, stored like the ping URLs below (Keychain account `library-scan`, plus `-<name>` for a named profile).
- `CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL`, `CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL`: Optional ping URLs (Keychain `heartbeat-{sync,flush}[-<profile>]`; use `0600` secrets file for `launchd`).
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
