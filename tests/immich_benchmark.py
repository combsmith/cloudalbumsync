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
from typing import Any, Literal

import httpx

BASE_URL = "https://immich.example.invalid"
EXTERNAL_ROOT = "/ext"
MAX_SEARCH_SIZE = 1000  # Immich rejects larger search pages.

ALBUM_LIST = "GET /api/albums"
ALBUM_DETAIL = "GET /api/albums/{id}"
SEARCH = "POST /api/search/metadata"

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


@dataclass
class SyntheticImmichServer:
    """In-process Immich answering with the 2.x (`assets`) or 3.x+ (no `assets`) album shape."""

    spec: LibrarySpec
    album_shape: AlbumShape
    requests: Counter[str] = field(default_factory=Counter)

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
            return self._search(json.loads(request.content))
        self.requests[f"{request.method} {path}"] += 1
        return httpx.Response(404)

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
                self.spec.asset(self.spec.album_asset_index(number, position))
                for position in range(self.spec.album_size(number))
            ]
        return httpx.Response(200, json=detail)

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        page, size = body.get("page", 1), body.get("size", 250)
        # An ignored filter would make a later request pattern look valid when it is not.
        if (
            body.keys() - {"page", "size", "albumIds"}
            or page < 1
            or not 1 <= size <= MAX_SEARCH_SIZE
        ):
            return httpx.Response(400)
        first = (page - 1) * size
        album_ids = body.get("albumIds")
        if not album_ids:
            total = self.spec.timeline_assets
            indexes = list(range(first, min(first + size, total)))
        else:
            number = self._album_number(album_ids[0])
            if number is None or len(album_ids) != 1:
                return httpx.Response(400)
            total = self.spec.album_size(number)
            indexes = [
                self.spec.album_asset_index(number, position)
                for position in range(first, min(first + size, total))
            ]
        assets = {
            "items": [self.spec.asset(index) for index in indexes],
            "count": len(indexes),
            "nextPage": str(page + 1) if first + size < total else None,
        }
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
