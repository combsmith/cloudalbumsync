"""Immich REST API client, NFC export.db path index, and JSONL queue adapter."""

from __future__ import annotations

import re
import sqlite3
import time
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from ._safe_io import PinnedDir, bounded_iter_jsonl, sqlite_ro_uri
from .exceptions import ImmichApiError
from .sync_db import is_valid_uuid

_EMBEDDED_UUID8_RE = re.compile(r"_([0-9A-Fa-f]{8})(?:\.[^./]+)?$")
_RETRYABLE_STATUS = frozenset({429, 502, 503, 504})
MAX_ALBUM_SEARCH_PAGES = 10_000


def normalize_nfc_relpath(raw_path: str) -> str:
    """Normalize a relative POSIX path to Unicode NFC so macOS NFD matches Linux/Immich."""
    cleaned = raw_path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return unicodedata.normalize("NFC", cleaned)


def strip_external_root(original_path: str, external_root: str) -> str | None:
    """Convert an Immich container `originalPath` to an NFC-normalized relative POSIX path."""
    root = PurePosixPath(unicodedata.normalize("NFC", external_root.rstrip("/") or "/"))
    asset = PurePosixPath(unicodedata.normalize("NFC", original_path))
    try:
        rel = asset.relative_to(root)
    except ValueError:
        return None
    if ".." in rel.parts:
        return None
    return normalize_nfc_relpath(rel.as_posix())


class ExportDbPathIndex:
    """O(1) path -> Apple Photos UUID mapper built from `osxphotos` `export.db`."""

    def __init__(
        self, path_to_uuid: dict[str, str], prefix_to_uuids: dict[str, set[str]] | None = None
    ) -> None:
        self._by_relpath = {normalize_nfc_relpath(k): v.upper() for k, v in path_to_uuid.items()}
        self._by_prefix: dict[str, set[str]] = prefix_to_uuids or {}
        if not self._by_prefix:
            for uid in self._by_relpath.values():
                self._by_prefix.setdefault(uid[:8].upper(), set()).add(uid)

    @classmethod
    def from_export_db(cls, export_db_path: Path, spool_dir: Path) -> ExportDbPathIndex:
        try:
            conn = sqlite3.connect(sqlite_ro_uri(export_db_path), uri=True, timeout=10.0)
            try:
                conn.execute("PRAGMA query_only = ON;")
                rows = conn.execute("SELECT uuid, filepath FROM export_data").fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise ImmichApiError(f"Cannot read export.db at {export_db_path}: {exc}") from exc
        spool_resolved = spool_dir.resolve()
        mapping: dict[str, str] = {}
        for raw_uuid, raw_path in rows:
            uid = str(raw_uuid).strip().upper()
            if not is_valid_uuid(uid):
                continue
            p = Path(str(raw_path))
            try:
                rel = (
                    p.resolve().relative_to(spool_resolved).as_posix()
                    if p.is_absolute()
                    else p.as_posix()
                )
            except ValueError:
                rel = p.as_posix().lstrip("/")
            mapping[normalize_nfc_relpath(rel)] = uid
        return cls(mapping)

    def resolve(self, original_path: str, external_root: str) -> str | None:
        rel = strip_external_root(original_path, external_root)
        if rel is None:
            return None
        uid = self._by_relpath.get(rel)
        if uid is not None:
            match = _EMBEDDED_UUID8_RE.search(rel)
            if match and not uid.startswith(match.group(1).upper()):
                return None
            return uid
        match = _EMBEDDED_UUID8_RE.search(rel)
        if match:
            candidates = self._by_prefix.get(match.group(1).upper(), set())
            if len(candidates) == 1:
                return next(iter(candidates))
        return None


def _parse_next_page(raw: object, *, current: int) -> int:
    """Parse an Immich `nextPage` cursor, rejecting values that would not advance paging."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ImmichApiError("Immich returned a malformed search nextPage")
    try:
        nxt = int(raw)
    except ValueError as exc:
        raise ImmichApiError("Immich returned a malformed search nextPage") from exc
    if nxt <= current:
        raise ImmichApiError("Immich returned a non-advancing search nextPage")
    return nxt


class ImmichClient:
    """Typed REST client for Immich external-library metadata reads and diagnostics."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request_json(
        self, method: str, path: str, *, json_body: dict[str, Any] | None = None
    ) -> Any:
        last_err = ""
        for attempt in range(1, 4):
            try:
                resp = self._client.request(method, path, json=json_body)
            except httpx.HTTPError as exc:
                last_err = str(exc)
                if attempt < 3:
                    time.sleep(attempt * 0.5)
                    continue
                raise ImmichApiError(f"Immich request {method} {path} failed: {last_err}") from exc
            if resp.status_code in _RETRYABLE_STATUS and attempt < 3:
                last_err = f"HTTP {resp.status_code}"
                time.sleep(attempt * 0.5)
                continue
            if resp.status_code >= 400:
                raise ImmichApiError(f"Immich returned HTTP {resp.status_code} for {method} {path}")
            try:
                return resp.json()
            except ValueError as exc:
                raise ImmichApiError(f"Immich returned invalid JSON for {method} {path}") from exc
        raise ImmichApiError(f"Immich request exhausted retries: {last_err}")

    def list_albums(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/albums")
        return list(data) if isinstance(data, list) else []

    def get_album(self, album_id: str) -> dict[str, Any]:
        data = self._request_json("GET", f"/api/albums/{album_id}")
        return dict(data) if isinstance(data, dict) else {}

    def search_external_assets(self, *, page: int = 1, size: int = 100) -> list[dict[str, Any]]:
        data = self._request_json(
            "POST", "/api/search/metadata", json_body={"page": page, "size": size}
        )
        if not isinstance(data, dict):
            return []
        assets = data.get("assets", {})
        if isinstance(assets, dict) and isinstance(assets.get("items"), list):
            return [dict(item) for item in assets["items"]]
        return []

    def search_album_assets(self, album_id: str, *, size: int = 100) -> list[dict[str, Any]]:
        """Return every asset in `album_id` via search `albumIds`, following `nextPage`.

        Immich 3.0 removed `assets` from `GET /api/albums/{id}`; the search endpoint is the
        supported membership source on 3.x/4.x and accepts `albumIds` on 2.x as well.
        Raises `ImmichApiError` when more than `MAX_ALBUM_SEARCH_PAGES` pages are needed.
        """
        path = "/api/search/metadata"
        items: list[dict[str, Any]] = []
        page = 1
        for _ in range(MAX_ALBUM_SEARCH_PAGES):
            data = self._request_json(
                "POST", path, json_body={"albumIds": [album_id], "page": page, "size": size}
            )
            assets = data.get("assets") if isinstance(data, dict) else None
            if not isinstance(assets, dict) or not isinstance(assets.get("items"), list):
                raise ImmichApiError(f"Immich returned malformed album search for POST {path}")
            for item in assets["items"]:
                item_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id:
                    raise ImmichApiError(f"Immich returned unusable album asset for POST {path}")
                items.append(dict(item))
            next_page = assets.get("nextPage")
            if next_page is None:
                return items
            page = _parse_next_page(next_page, current=page)
        raise ImmichApiError(f"Immich album search exceeded {MAX_ALBUM_SEARCH_PAGES} pages")

    def probe_sample_match_rate(
        self, index: ExportDbPathIndex, external_root: str, *, size: int = 50
    ) -> float:
        """Return fraction of sampled Immich assets matching `export.db`."""
        items = self.search_external_assets(page=1, size=size)
        if not items:
            return 1.0
        matched = sum(
            1 for item in items if index.resolve(str(item.get("originalPath", "")), external_root)
        )
        return matched / len(items)


def read_jsonl_queue(queue_path: Path) -> list[dict[str, Any]]:
    """Read bounded JSONL metadata queue operations produced by an external pipeline."""
    if not queue_path.exists():
        return []
    with (
        PinnedDir(queue_path.parent.resolve()) as pinned,
        pinned.open_text(queue_path.name) as stream,
    ):
        return list(bounded_iter_jsonl(stream, source=queue_path.name))
