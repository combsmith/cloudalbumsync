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
