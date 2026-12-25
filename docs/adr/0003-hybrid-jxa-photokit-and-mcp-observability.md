# ADR-0003: Hybrid JXA/PhotoKit Automation and Read-Only `stdio` MCP Server

- **Status:** Accepted
- **Date:** 2026-12-23

## Context

`Photos.app` JXA supports adding keywords, favorites, and albums, but provides no verb to remove an asset from an album. Conversely, mutating Apple Photos via JXA or `PHPhotoLibrary.shared()` always targets the macOS System Photo Library, and calling `removeAssets` on smart or shared albums crashes with an Objective-C `NSException`.

## Decision

1. **System Photo Library preflight:** Compare configured `photos.library_path` against the active macOS System Photo Library via `os.path.samefile` before any write-back.
2. **Zero-interpolation JXA batches:** Write batch payloads (default size `50`, configurable `1..200`) to mode `0600` temp JSON files inside `PinnedDir` and pass only the path via `osascript -l JavaScript - <path>` `argv`.
3. **Provenance-gated PhotoKit helper:** Bundle `AlbumRemoveHelper.swift` compiled into a SHA-keyed `0700` binary. Verify `collection.assetCollectionType == .album && collection.assetCollectionSubtype == .albumRegular && collection.canPerform(.removeContent)`, prefer `album_id` lookup, and enforce `bridge_writes.jsonl` provenance plus managed prefix / protected denylist checks.
4. **Read-only `stdio` MCP server:** Require `mcp>=1.23.0` (`CVE-2025-66416` fix), expose zero filesystem path arguments, sanitize strings via `mcp_safe_text` + `redact_sensitive_text`, and bind `stdio` only in `0.1.0`.

## Follow-up: nested album folders (experimental)

`photos.nested_album_folders` (default `false`) creates new managed albums inside Photos folders. The rules above still apply, with these additions:

- Folder names, leaf title and recorded album ids travel per album in the JSON payload (`album_targets`). The full Immich name stays the only key in the ledger.
- JXA looks up the recorded album id, then a flat album with the full name, then the leaf album in the exact folder path, and only then creates. Each created folder or album is looked up again in its parent. A failure is a per-operation error with no flat fallback.
- The removal request gains an optional `leaf_title`. When it is present, the helper requires a recorded album id, accepts only the full name or that leaf as the title, and also checks parent paths and the leaf against the protected list.
- `nested_albums.json` in the state directory records that nested creation was attempted. If the setting is later switched off, the bridge keeps sending the lookup data so nested albums are found instead of duplicated. Libraries that never enabled the setting send the original payload.
- Still to confirm on a real Mac: whether `photos.albums` includes albums inside folders, and the `make ... named ... at` form. `PHCollectionListChangeRequest` in the compiled helper is the fallback.
