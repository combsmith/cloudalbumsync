# ADR-0002: Dual-Mode Metadata Bridge, Two-Phase WAL Confirmation, and XMP Anti-Loop Boundary

- **Status:** Accepted
- **Date:** 2026-12-23
- **Amended:** 2026-12-26 (per-write tracking, #64)

## Context

External users running self-hosted Immich do not run custom database triggers, so the default bridge must query Immich's REST API directly (`immich_api`), while preserving an adapter (`jsonl_queue`) for external ML pipelines. Two subtle loop hazards exist:

1. Async `photolibraryd` SQLite WAL flush lag causes either phantom tombstones (optimistic baseline updates) or infinite 15-minute re-add loops (immediate post-JXA SQLite snapshots).
2. Mounting an Immich External Library read-write (`:rw`) lets Immich rewrite `.xmp` sidecars produced by `osxphotos`.

## Decision

1. **NFC container-relative path index:** Strip `immich.external_root` and normalize both `export.db` paths and Immich `originalPath` values with `unicodedata.normalize("NFC", ...)` to bridge macOS NFD vs. Linux NFC mismatches. Cross-verify embedded `_{uuid8}` filename suffixes when present.
2. **Two-phase ledger confirmation:** JXA writes append `pending_sqlite_visibility` entries to `bridge_writes.jsonl`. Only writes subsequently observed in `Photos.sqlite` promote to `confirmed_in_sqlite`. User-deletion tombstones are recorded exclusively when a previously confirmed managed field disappears. Unobservable pending writes are quarantined (`quarantined_unwritable`) after two watermark advances.
3. **Scoped namespaces & conflict policy:** Default to `managed_album_prefixes: ["Immich/"]`, `managed_keyword_prefixes: ["immich:"]`, and `conflict_policy: "fill_empty_only"`. Read-only (`:ro`) Immich External Library mounts are an operator deployment requirement surfaced by bridge warnings when `immich.expect_readonly_mount` is enabled. The warning is a standing reminder; when the last saved `--probe-remote` result found changed `.xmp` sidecars on the NAS, it cites that evidence and its age instead. The cost of `:ro` is that Immich edits to tags, ratings and descriptions may not be saved, so such tags never reach the bridge.
4. **Multi-asset UUID merge:** Collapse RAW+JPEG and Live Photo pairs per Apple UUID, selecting scalar `favorite` by newest `updatedAt` with media-type tie-breaking (`edited still > original still > RAW > Live video`).

## Amendment (2026-12-26): one ledger row per write

An operation used to carry albums, favorite and keywords under one `op_hash` with one status, which cannot describe a partial result.

1. **Split before execution:** `reconcile_operations` still plans one operation per asset. Just before the write, `split_operation` turns it into one write per album to add, one for the favorite and one for the whole keyword set. Each write is hashed with the unchanged `compute_op_hash` over its own field only, and has its own intent, ledger row, status and parked state. An operation with a single field keeps the hash it always had.
2. **Results per write:** JXA results are matched by UUID and `op_hash`. A failed write keeps its intent and is sent again only after a newer Photos snapshot shows that it was not applied; the asset's other writes are recorded normally. All writes of an asset stay in one batch, and `batch_size` and the `ops_*` counts of `BridgeRunResult` still count assets. An asset is applied when all of its writes sent in that run succeeded.
3. **Rows from earlier versions:** The row format is unchanged and old rows are never rewritten. A combined row (or intent) that is pending or quarantined blocks its own hash and every single write it covers, even when the asset has since gained another change and its combined hash is different. It is confirmed or quarantined as a whole, as before, and pending and confirmed combined rows still prove which albums the bridge may remove. New rows are never written under a combined hash, because only the last row per `(uuid, op_hash)` counts and a partial row would hide the albums of an earlier one.
4. **Parked writes:** `missing_state.json` maps an asset to one hash (the earlier format, still used for a single write) or to a list of hashes. All of them are dropped when the asset appears in a snapshot again.
5. **Tombstones:** These rules do not change. A failed, pending or partly applied write never creates a tombstone.
