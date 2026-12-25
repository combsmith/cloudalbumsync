# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Read Immich album membership via `POST /api/search/metadata` (`albumIds`, following `assets.nextPage`) when `GET /api/albums/{id}` omits `assets` (Immich 3.x/4.x), so the bridge no longer plans removal of every album it wrote; albums whose search comes back empty despite `assetCount` > 0 are left untouched and reported in `BridgeRunResult.warnings` (#14).

## [0.1.0] - 2026-12-23

### Added

- Bootstrapped repository from `combsmith/repo-template` (`STACK=backend-python`) with hash-locked `requirements/{ci,copilot,build}.txt`, OIDC PyPI publishing workflow, and macOS wheel/Swift/shell CI smoke job.
- Implemented Phase 1 local APFS spooler (`spool.py`, `sync_db.py`) with collision-proof `{original_name}_{uuid|slice(0:8)}` filenames, signature-aware dynamic skip lists, adaptive stall watchdog, offline pause guard, and disk circuit breakers.
- Implemented Phase 2 hardened SSH/`openrsync` transfer (`transfer.py`) with skip-list-before-prune invariant, `.cas-library.json` multi-library collision protection, TOCTOU-safe pre-manifest pruning, and post-prune consistent `sqlite3.backup()` DR snapshots.
- Implemented Phase 3 dual-mode (`immich_api` / `jsonl_queue`) metadata reconciler (`immich.py`, `reconciler.py`, `ledger.py`, `photos_jxa.py`) with NFC path indexing, two-phase WAL-lag confirmation, tombstones, non-interpolated JXA batches, and bundled `AlbumRemoveHelper.swift`.
- Implemented four-layer observability (`health.py`, `notify.py`, `launchd.py`, `sandbox.py`, `mcp_server.py`, `cli.py`), CSP-protected static HTML dashboard, SwiftBar plugin wrapper, ADRs, and onboarding skill.

[Unreleased]: https://github.com/combsmith/cloudalbumsync/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/combsmith/cloudalbumsync/releases/tag/v0.1.0
