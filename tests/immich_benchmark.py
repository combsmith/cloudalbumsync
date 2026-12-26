"""Synthetic Immich server and frozen v0.1.0 request pattern for request-count benchmarks (#15).

Assets are derived from their timeline index on demand, so a 100k-asset library costs no fixture
files. `replay_v0_1_0` is a deliberate copy of the v0.1.0 bridge loop: never replace it with an
import from `cloudalbumsync`, or the baseline would move together with the code it judges.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cache
from typing import Any, Literal

import httpx

BASE_URL = "https://immich.example.invalid"
EXTERNAL_ROOT = "/ext"
MAX_SEARCH_SIZE = 1000  # Immich rejects larger search pages.

ALBUM_LIST = "GET /api/albums"
ALBUM_DETAIL = "GET /api/albums/{id}"
SEARCH = "POST /api/search/metadata"
VERSION = "GET /api/server/version"

AlbumShape = Literal["2.x", "3.x"]


@dataclass(frozen=True)
class LibrarySpec:
    """Seeded library whose assets and albums are pure functions of an index."""

    name: str
    seed: int
    library_assets: int
    other_assets: int
    albums: int
    max_album_size: int = 500

    @property
    def timeline_assets(self) -> int:
        return self.library_assets + self.other_assets

    def asset(self, index: int) -> dict[str, Any]:
        """Return the asset at timeline position `index`; the seed interleaves both kinds."""
        start, stride = self._walk("timeline")
        number = (start + index * stride) % self.timeline_assets
        in_library = number < self.library_assets
        name = f"IMG_{number:06d}_{number:08X}.heic"
        folder = f"{EXTERNAL_ROOT}/2026" if in_library else "/data/upload"
        return {
            "id": f"{self.seed:08x}-0000-4000-8000-{number:012x}",
            "type": "IMAGE",
            "originalPath": f"{folder}/{name}",
            "originalFileName": name,
            "updatedAt": "2026-12-23T00:00:00.000Z",
            "isFavorite": number % 50 == 0,
            "libraryId": f"{self.seed:08x}-0000-4000-a000-000000000000" if in_library else None,
        }

    def album_id(self, number: int) -> str:
        return f"{self.seed:08x}-0000-4000-9000-{number:012x}"

    def album(self, number: int) -> dict[str, Any]:
        return {
            "id": self.album_id(number),
            "albumName": f"Immich/Album {number:04d}",
            "assetCount": self.album_size(number),
        }

    def album_size(self, number: int) -> int:
        limit = min(self.max_album_size, self.timeline_assets)
        return self._digest(f"album-size:{number}") % (limit + 1)

    def album_asset_index(self, number: int, position: int) -> int:
        """Return the timeline index of an album member; members of one album are distinct."""
        start, stride = self._walk(f"album:{number}")
        return (start + position * stride) % self.timeline_assets

    def _digest(self, label: str) -> int:
        raw = hashlib.sha256(f"{self.seed}:{label}".encode()).digest()
        return int.from_bytes(raw[:8], "big")

    def _walk(self, label: str) -> tuple[int, int]:
        """Return (start, stride) of a walk that visits every timeline index exactly once."""
        total = self.timeline_assets
        stride = self._digest(f"{label}:stride") % total or 1
        while math.gcd(stride, total) != 1:
            stride += 1
        return self._digest(f"{label}:start") % total, stride


PRIMARY = LibrarySpec(
    name="primary", seed=15, library_assets=100_000, other_assets=20_000, albums=300
)
HELD_OUT = LibrarySpec(
    name="held-out", seed=9001, library_assets=40_000, other_assets=7_350, albums=900
)


@cache
def _library_indexes(spec: LibrarySpec) -> list[int]:
    """Timeline indexes of the assets under `EXTERNAL_ROOT`, computed once per library."""
    prefix = f"{EXTERNAL_ROOT}/"
    return [
        index
        for index in range(spec.timeline_assets)
        if spec.asset(index)["originalPath"].startswith(prefix)
    ]


@dataclass
class SyntheticImmichServer:
    """In-process Immich answering with the 2.x (`assets`) or 3.x+ (no `assets`) album shape.

    Without `version` the version request is answered 404. From 3.2.0 on, searches also accept
    the structured `filter` + `cursor` body, which may not be combined with flat fields.
    `edited` gives assets, by timeline index, a newer `updatedAt` than the library has.
    `stacked` holds the timeline indexes that a search with `withStacked: false` leaves out.
    """

    spec: LibrarySpec
    album_shape: AlbumShape
    version: tuple[int, int, int] | None = None
    requests: Counter[str] = field(default_factory=Counter)
    edited: dict[int, str] = field(default_factory=dict)
    stacked: set[int] = field(default_factory=set)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/api/albums":
            self.requests[ALBUM_LIST] += 1
            return httpx.Response(200, json=[self.spec.album(n) for n in range(self.spec.albums)])
        if request.method == "GET" and path.startswith("/api/albums/"):
            self.requests[ALBUM_DETAIL] += 1
            return self._album_detail(path.removeprefix("/api/albums/"))
        if request.method == "POST" and path == "/api/search/metadata":
            self.requests[SEARCH] += 1
            body = json.loads(request.content)
            if body.keys() & {"filter", "cursor"}:
                return self._structured_search(body)
            return self._search(body)
        if request.method == "GET" and path == "/api/server/version" and self.version:
            self.requests[VERSION] += 1
            major, minor, patch = self.version
            return httpx.Response(200, json={"major": major, "minor": minor, "patch": patch})
        self.requests[f"{request.method} {path}"] += 1
        return httpx.Response(404)

    def _asset(self, index: int) -> dict[str, Any]:
        asset = self.spec.asset(index)
        return asset | {"updatedAt": self.edited.get(index, asset["updatedAt"])}

    def _album_number(self, album_id: str) -> int | None:
        try:
            number = int(album_id.rpartition("-")[2], 16)
        except ValueError:
            return None
        known = number < self.spec.albums and self.spec.album_id(number) == album_id
        return number if known else None

    def _album_detail(self, album_id: str) -> httpx.Response:
        number = self._album_number(album_id)
        if number is None:
            return httpx.Response(404)
        detail = self.spec.album(number)
        if self.album_shape == "2.x":
            detail["assets"] = [
                self._asset(self.spec.album_asset_index(number, position))
                for position in range(self.spec.album_size(number))
            ]
        return httpx.Response(200, json=detail)

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        page, size = body.get("page", 1), body.get("size", 250)
        # An ignored filter would make a later request pattern look valid when it is not.
        if (
            body.keys()
            - {"page", "size", "albumIds", "originalPath", "updatedAfter", "withStacked"}
            or body.get("withStacked", False) is not False
            or page < 1
            or not 1 <= size <= MAX_SEARCH_SIZE
        ):
            return httpx.Response(400)
        first = (page - 1) * size
        since = body.get("updatedAfter")
        found = self._select(
            body.get("albumIds"),
            body.get("originalPath"),
            since,
            first,
            size,
            unstacked_only="withStacked" in body,
        )
        if found is None:
            return httpx.Response(400)
        indexes, more = found
        return self._page(indexes, next_page=str(page + 1) if more else None)

    def _structured_search(self, body: dict[str, Any]) -> httpx.Response:
        size, cursor, tree = body.get("size", 250), body.get("cursor", "at-0"), body.get("filter")
        if (
            self.version is None
            or self.version < (3, 2, 0)
            or body.keys() - {"filter", "cursor", "size", "withStacked"}
            or body.get("withStacked", False) is not False
            or not 1 <= size <= MAX_SEARCH_SIZE
            or not isinstance(tree, dict)
            or tree.keys() - {"originalPath", "albumIds", "trashedAt", "updatedAt"}
            or tree.get("updatedAt", {}).keys() - {"gte"}
            # Without this condition a real server would also return trashed assets.
            or tree.get("trashedAt") != {"eq": None}
        ):
            return httpx.Response(400)
        first = int(cursor.removeprefix("at-"))
        path = tree.get("originalPath", {}).get("startsWith")
        since = tree.get("updatedAt", {}).get("gte")
        found = self._select(
            tree.get("albumIds", {}).get("any"),
            path,
            since,
            first,
            size,
            unstacked_only="withStacked" in body,
        )
        if found is None:
            return httpx.Response(400)
        indexes, more = found
        return self._page(indexes, next_cursor=f"at-{first + size}" if more else None)

    def _select(
        self,
        album_ids: list[str] | None,
        path: str | None,
        since: str | None,
        first: int,
        size: int,
        *,
        unstacked_only: bool = False,
    ) -> tuple[list[int], bool] | None:
        """Return one page of timeline indexes and whether more follow, or None if unmodelled."""
        if unstacked_only and (album_ids or path is None or since is not None):
            return None
        if album_ids:
            number = self._album_number(album_ids[0])
            if number is None or len(album_ids) != 1 or path is not None or since is not None:
                return None
            total = self.spec.album_size(number)
            positions = range(first, min(first + size, total))
            return [self.spec.album_asset_index(number, p) for p in positions], first + size < total
        if path is None and since is None:
            total = self.spec.timeline_assets
            return list(range(first, min(first + size, total))), first + size < total
        if path is None:
            # Since-only search: no path restriction, so the whole timeline is a candidate.
            assert since is not None  # the both-None case returned above
            matches = list(range(self.spec.timeline_assets))
            unedited = self.spec.asset(0)["updatedAt"]
            matches = [i for i in matches if self.edited.get(i, unedited) >= since]
            return matches[first : first + size], first + size < len(matches)
        if path.rstrip("/") != EXTERNAL_ROOT:
            return None
        matches = _library_indexes(self.spec)
        if since is not None:
            # Inclusive like Immich; both sides are UTC with milliseconds, so text order is time.
            unedited = self.spec.asset(0)["updatedAt"]  # the same for the whole library
            matches = [i for i in matches if self.edited.get(i, unedited) >= since]
        if unstacked_only and self.stacked:
            matches = [i for i in matches if i not in self.stacked]
        return matches[first : first + size], first + size < len(matches)

    def _page(
        self, indexes: list[int], *, next_page: str | None = None, next_cursor: str | None = None
    ) -> httpx.Response:
        assets: dict[str, Any] = {
            "items": [self._asset(index) for index in indexes],
            "count": len(indexes),
            "nextPage": next_page,
        }
        if self.version is not None and self.version >= (3, 2, 0):
            assets["nextCursor"] = next_cursor
        return httpx.Response(200, json={"assets": assets})


def replay_v0_1_0(server: SyntheticImmichServer) -> dict[str, int]:
    """Send the v0.1.0 bridge request pattern and return the server-side count per endpoint."""
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        for album in client.get("/api/albums").raise_for_status().json():
            client.get(f"/api/albums/{album['id']}").raise_for_status()
        for _items in _v0_1_0_timeline_pages(client):
            pass
    return dict(server.requests)


def _v0_1_0_timeline_pages(client: httpx.Client) -> Iterator[list[dict[str, Any]]]:
    page = 1
    while True:
        response = client.post("/api/search/metadata", json={"page": page, "size": 100})
        items = response.raise_for_status().json()["assets"]["items"]
        yield items
        if len(items) < 100:
            return
        page += 1
