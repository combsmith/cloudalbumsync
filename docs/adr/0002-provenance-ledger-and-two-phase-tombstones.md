# ADR-0002: Dual-Mode Metadata Bridge, Two-Phase WAL Confirmation, and XMP Anti-Loop Boundary

- **Status:** Accepted
- **Date:** 2026-12-23

## Context

External users running self-hosted Immich do not run custom database triggers, so the default bridge must query Immich's REST API directly (`immich_api`), while preserving an adapter (`jsonl_queue`) for external ML pipelines. Two subtle loop hazards exist:

1. Async `photolibraryd` SQLite WAL flush lag causes either phantom tombstones (optimistic baseline updates) or infinite 15-minute re-add loops (immediate post-JXA SQLite snapshots).
2. Mounting an Immich External Library read-write (`:rw`) lets Immich rewrite `.xmp` sidecars produced by `osxphotos`.

## Decision

1. **NFC container-relative path index:** Strip `immich.external_root` and normalize both `export.db` paths and Immich `originalPath` values with `unicodedata.normalize("NFC", ...)` to bridge macOS NFD vs. Linux NFC mismatches. Cross-verify embedded `_{uuid8}` filename suffixes when present.
2. **Two-phase ledger confirmation:** JXA writes append `pending_sqlite_visibility` entries to `bridge_writes.jsonl`. Only writes subsequently observed in `Photos.sqlite` promote to `confirmed_in_sqlite`. User-deletion tombstones are recorded exclusively when a previously confirmed managed field disappears. Unobservable pending writes are quarantined (`quarantined_unwritable`) after two watermark advances.
3. **Scoped namespaces & conflict policy:** Default to `managed_album_prefixes: ["Immich/"]`, `managed_keyword_prefixes: ["immich:"]`, and `conflict_policy: "fill_empty_only"`. Read-only (`:ro`) Immich External Library mounts are an operator deployment requirement surfaced by bridge warnings when `immich.expect_readonly_mount` is enabled.
4. **Multi-asset UUID merge:** Collapse RAW+JPEG and Live Photo pairs per Apple UUID, selecting scalar `favorite` by newest `updatedAt` with media-type tie-breaking (`edited still > original still > RAW > Live video`).
