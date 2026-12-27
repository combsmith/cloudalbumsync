# ADR-0001: Two-Phase APFS Spool, Collision-Proof Filenames, and Dynamic Skip Lists

- **Status:** Accepted
- **Date:** 2026-12-23

## Context

Exporting a large macOS Photos library directly over SMB/SSH fails during laptop travel, stalls when `iCloud` downloads hang, and loses incremental state when local spool files are pruned. Static append-only `--skip-uuid-from-file` lists create two severe failure modes:

1. Distinct assets sharing `IMG_0001.HEIC` on the same date silently overwrite each other on the NAS once the first local file is pruned.
2. Edits and metadata changes made later in Apple Photos are permanently skipped.

## Decision

1. **Disjoint `spool_dir` and `state_dir`:** `export.db` and `sync_state.db` live strictly outside `spool_dir` so databases are never rsynced into Immich or pruned.
2. **Collision-resistant filenames:** Default `osxphotos` export template is `{original_name}_{uuid|slice(0:8)}`.
3. **Signature-aware dynamic skip lists:** `sync_state.db` stores `(uuid, apple_mod_ts, metadata_sig, exported_relpaths_json)`. `skip_uuids.txt` includes only assets whose current Apple Photos timestamp and metadata signature match AND whose full component set passed transfer.
4. **Skip-list-before-prune with pre-manifest TOCTOU guard:** Files are unlinked locally only after `rsync == 0`, `export.db` validation succeeds, `skip_uuids.txt` is atomically replaced, and each file's `(st_ino, st_size, st_mtime_ns)` still matches its pre-`rsync` snapshot.
5. **Post-prune DR backup:** Weekly `sqlite3.Connection.backup()` snapshot transfers with `rsync --whole-file` only after spool pruning frees local disk. With `spool.xmp_person_names: false`, the snapshot leaves out photo details and export history (the rows of the osxphotos tables `photoinfo` and `history`), which hold person names, and is compacted with `VACUUM` so that no name stays in unused space. All other tables, including `export_data`, from which osxphotos decides what to export again, are kept, and the local `export.db` is not changed. If this fails, nothing is sent and the next transfer tries again. A copy with names stays on the NAS until the next backup replaces it (`nas.db_backup_interval_days`).
6. **External `osxphotos` dependency:** Keep `osxphotos` outside `pyproject.toml` runtime dependencies so Linux CI hash-locked installs stay compact and cross-platform.
