# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Added `cas pause [--hours N | --indefinite] [--reason TEXT]` (4 hours by default) and `cas resume`. The pause is saved in `pause_state.json` and shown by `cas status`, `cas doctor` and MCP `cas_health_status` (`checks.pause` and the freshness summary); an indefinite pause of 7 days or more, or an invalid file, sets the freshness layer to `warn`. Sync runs do not honor the pause yet (#49).
- Recognize managed albums inside Photos folders: new `album_paths.split_album_path` (NFC-normalized, one folder per slash), the Photos snapshot now also lists foldered albums under their joined path (`Immich/Travel/2026-Alps`) next to the plain title, snapshot confirmation and tombstone diffs compare album names NFC-normalized, and `ProvenanceLedger(folder_albums=True)` opt-in guards the full path, every parent path and the leaf title against `protected_albums`.
- Added opt-in `--probe-remote` to `cas doctor` and `cas status` (`remote_probe.py`): a read-only SSH probe that reports a `nas_probe` check (`ok`, `offline`, `auth_failed`, `path_missing`, `marker_missing`, `marker_mismatch`, `marker_corrupt`, `unknown`) plus remote free space, sets the `transfer` layer to `warn` on any non-`ok` state, runs only allow-listed `test`/`cat`/`df` commands within a shared 20-second budget, and never creates `.cas-library.json`. `cas doctor --redact` now also scrubs the configured `nas.host`, `nas.user` and `nas.remote_path` as whole tokens.
- `--probe-remote` now compares a bounded sample of synced files with the NAS when the probe state is `ok`: 200 assets that rotate each ISO week plus the 25 most recently synced, checked with `uname` and `stat` only. `nas_probe.drift` reports checked, missing, size mismatch, no baseline and not verified counts with up to five example paths (`cas doctor --redact` keeps only date directories and extension); a missing or resized file sets the `transfer` layer to `warn`.
- `--probe-remote` now also hashes the sampled `.xmp` sidecars on the NAS (`sha256sum` on Linux, `sha256` on FreeBSD) and compares them with the SHA-256 recorded at transfer. `nas_probe.drift.sidecars` reports `ok`, `changed`, `unknown` or `not_available` with counts; a changed sidecar sets the `transfer` layer to `warn` and names an Immich library mounted read-write as the likely cause. Sidecars exported again while the probe runs are not flagged (#36).
- Added `tcc_identity.py` to capture the Python interpreter's code-signing identity via `codesign`, persist a `0600` `tcc_identity.json` baseline in `state_dir`, and report drift when the real path or designated requirement changes (ad-hoc signatures are flagged as not surviving upgrades).
- `run_transfer` now records a per-file baseline (relpath, asset UUID, byte size, mtime in nanoseconds, and SHA-256 of raw `.xmp` bytes) in a new `sync_state.db` `file_expectations` table, committed before any spool file is pruned; adds `PinnedDir.open_bytes` for symlink-safe binary reads.
- `cas setup` guided wizard (`setup_wizard.py`) that prompts for the Photos library, `state_dir`, `spool.dir`, NAS and Immich settings, re-asks on invalid answers using the same rules as `load_config` (including spool overlap and `.example.invalid` placeholder rejection), reads the Immich API key with echo off, and writes `config.yaml` and the secrets file with mode `0600` only after the whole configuration validates. `cas setup --answers FILE` runs unattended and rejects unknown or secret-like keys.
- `cas setup` now checks the NAS and Immich settings before it writes anything (`setup_checks.py`): it shows the SHA256 fingerprint of an unknown NAS host key and adds that key to `known_hosts` only after a typed `yes`, stops on a conflicting host key, checks SSH access, the remote path and its library marker without changing the NAS, and reports the Immich `external_root` as verified, mismatch or unverified. After a failed check you can edit, retry, save anyway or cancel; with `--answers`, a failed check, a mismatch or an unknown host key exits non-zero and writes nothing.
- Immich mount canary: each non-dry-run `immich_api` bridge tick records offline, live and `export.db`-matched asset counts in `state_dir/immich_canary.json` (mode `0600`, no paths or IDs) using one extra Immich request. `cas status` and `cas doctor` show the result and its age without any HTTP request, and set the `bridge` layer to `warn` on an offline spike, a path mismatch, or no live assets after files were synced (#33).
- Public `validate_setup_field`, `validate_settings`, `render_config` (`yaml.safe_dump`) and `starter_settings` helpers in `config.py`, and `write_secrets_file` / `validate_api_key_value` / `read_stored_api_key` in `credentials.py`.
- `cas doctor`, `cas status`, SwiftBar and MCP `cas_doctor_report` now warn when an upgrade changed the Python binary that holds the macOS privacy grants. The doctor `tcc_identity` check lists the old and new paths, every binary to grant again and the System Settings locations; drift sets the `freshness` layer to `warn`. `cas launchd install` records the baseline (printing the re-grant steps after drift), and `cas doctor` saves one only when none exists and no check failed. Ad-hoc signed interpreters get a doctor-only warning.
- Added `power.read_power_state()`, which reads the power source (`ac`, `battery`, `unknown`) and Low Power Mode (`on`, `off`, `unknown`) from `pmset`, supports both the `lowpowermode` and `powermode` keys, and returns `unknown` off macOS or on any failure. Nothing calls it yet (#51).
- Added the experimental, default-off `photos.nested_album_folders` setting: new managed albums are created inside Photos folders (one folder per slash), existing albums are reused by recorded album id, full title, or exact folder path, and `AlbumRemoveHelper.swift` removes from nested albums only by recorded album id.
- `TransferRunResult.warnings`, which reports when the check for other libraries in the subfolders of `nas.remote_path` could not finish (#60).
- Report Immich traffic per bridge run: `BridgeRunResult` and the `bridge` JSON now carry `immich_requests`, `immich_retries` and `immich_request_seconds` (time in HTTP requests, excluding retry waits); all are zero in `jsonl_queue` and `disabled` modes. A synthetic Immich server and frozen v0.1.0 request-count baselines (`tests/immich_benchmark.py`, `tests/fixtures/`) back later request optimizations (#15).
- The `Photos.sqlite` canary now checks the columns a sync depends on, not only three tables (`photos_contract.py`). If a macOS update renames or removes one, commands that read the library, including `cas sync` and `cas export`, stop before any work starts and name every missing `TABLE.COLUMN` plus the Photos model version; `cas doctor` shows the same message. Unknown model versions and extra tables or columns are accepted (#78).
- Tests that follow Shared Library, hidden, recently deleted, burst, Live Photo and RAW+JPEG photos through the skip list, the Immich path index and the reconciler (#82).

### Changed

- Metadata write-back finds each photo by id (`<uuid>/L0/001`) and scans the library only when that id does not exist, looks up each album once per batch, and returns `elapsed_ms` per operation (#62).
- The folder-aware `protected_albums` guard (parent paths and leaf title) now applies only when `photos.nested_album_folders` is `true`.
- `cas transfer`, `cas flush` and `cas sync` (including `--dry-run`) now stop before copying anything when `nas.remote_path` sits inside, or directly contains, a folder whose `.cas-library.json` names another library or cannot be trusted (#60). This intentionally stops existing v0.1.0 setups that are already nested: move each library to its own folder, such as `<remote_root>/<name>`.
- The Full Disk Access error now points to `cas doctor` for the exact binary to re-authorize.
- Immich requests now retry on 429 and every 5xx status with increasing delay and honour `Retry-After` (seconds or HTTP date); waiting is capped at 10 seconds per request, and a longer server-requested wait fails with `ImmichApiError` instead of sleeping (#15).
- Write-back is now off by default for a library that is confirmed not to be the macOS System Photo Library: when `photos.writeback_enabled` is not set, `cas sync` exports and transfers such a library and reports the bridge as `disabled` instead of failing with `SystemLibraryMismatchError`, and `cas status` / `cas doctor` give the reason in the `bridge` summary. An explicit `writeback_enabled: true` is still refused for such a library. `cas init` and `cas setup` no longer write `writeback_enabled: true`; replacing an existing config with `cas setup` drops an explicit `true` and keeps an explicit `false` (#61).

### Fixed

- Redaction no longer turns Homebrew `/python@3.x/` path segments into `<USER>@<HOST>`.
- The `Photos.sqlite` canary's WAL-copy fallback now opens macOS 27 libraries, whose FTS5 table uses Apple's private `_CoreDataTokenizer`: when that tokenizer stops the whole-database `quick_check`, the required tables are checked one by one. Integrity and other SQLite errors are no longer reported as a concurrent change, and the source files are copied through `PinnedDir`, which refuses symlinks and non-regular files (#77).
- Read Immich album membership via `POST /api/search/metadata` (`albumIds`, following `assets.nextPage`) when `GET /api/albums/{id}` omits `assets` (Immich 3.x/4.x), so the bridge no longer plans removal of every album it wrote; albums whose search comes back empty despite `assetCount` > 0 are left untouched and reported in `BridgeRunResult.warnings` (#14).
- Compare album names NFC-normalized when planning write-back, so a Photos NFD spelling of an Immich NFC name no longer bypasses the unverified-album removal block, re-plans albums that are already present, skips removals, or removes a still-wanted album (#92).
- Stop Immich album search paging after `MAX_ALBUM_SEARCH_PAGES` (10,000) pages with an `ImmichApiError` instead of following an ever-advancing `nextPage` forever (#92).
- `capture_identity` no longer raises on a symlink loop or permission error under `Resources/Python.app` (#92).
- `cas doctor --redact` keeps the fixed `overall`, `status`, `layer` and `state` values intact when `nas.host` or `nas.user` happens to match one of them (#92).
- Treat an empty `.cas-library.json` on the NAS as corrupt: transfers refuse to run instead of overwriting it, and `--probe-remote` reports `marker_corrupt` (#92).
- `cas setup` with an existing custom `--config` that omits `secrets_file` now stores the API key in `secrets.env` next to that config instead of the default secrets file (#92).
- Stop exporting and transferring unselected burst frames again on every run: the Photos snapshot now lists every frame of a burst, so a synced frame stays in `skip_uuids.txt` until it changes. Frames synced by earlier versions are exported one more time and then settle (#80).

## [0.1.0] - 2026-12-23

### Added

- Bootstrapped repository from `combsmith/repo-template` (`STACK=backend-python`) with hash-locked `requirements/{ci,copilot,build}.txt`, OIDC PyPI publishing workflow, and macOS wheel/Swift/shell CI smoke job.
- Implemented Phase 1 local APFS spooler (`spool.py`, `sync_db.py`) with collision-proof `{original_name}_{uuid|slice(0:8)}` filenames, signature-aware dynamic skip lists, adaptive stall watchdog, offline pause guard, and disk circuit breakers.
- Implemented Phase 2 hardened SSH/`openrsync` transfer (`transfer.py`) with skip-list-before-prune invariant, `.cas-library.json` multi-library collision protection, TOCTOU-safe pre-manifest pruning, and post-prune consistent `sqlite3.backup()` DR snapshots.
- Implemented Phase 3 dual-mode (`immich_api` / `jsonl_queue`) metadata reconciler (`immich.py`, `reconciler.py`, `ledger.py`, `photos_jxa.py`) with NFC path indexing, two-phase WAL-lag confirmation, tombstones, non-interpolated JXA batches, and bundled `AlbumRemoveHelper.swift`.
- Implemented four-layer observability (`health.py`, `notify.py`, `launchd.py`, `sandbox.py`, `mcp_server.py`, `cli.py`), CSP-protected static HTML dashboard, SwiftBar plugin wrapper, ADRs, and onboarding skill.

[Unreleased]: https://github.com/combsmith/cloudalbumsync/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/combsmith/cloudalbumsync/releases/tag/v0.1.0
