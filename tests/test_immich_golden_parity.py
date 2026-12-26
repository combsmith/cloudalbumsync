"""Planned operations stay identical to release v0.1.0 for every Immich search shape (#16).

`fixtures/immich_v0_1_0_golden_ops.json` was written by running `plan_operations` below against
the v0.1.0 sources and the 2.x server. Never regenerate it from the current code.
"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import _fetch_bridge_records
from cloudalbumsync.immich import ImmichClient
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
)
from cloudalbumsync.reconciler import reconcile_operations

GOLDEN = Path(__file__).resolve().parent / "fixtures" / "immich_v0_1_0_golden_ops.json"
BASE_URL = "https://immich.example.invalid"
ASCII_ROOT = "/ext/Photos"
ACCENT_ROOT = "/ext/Caf\u00e9"
FLAT_KEYS = {"originalPath", "albumIds", "page"}
Version = tuple[int, int, int]


def _uuid(number: int) -> str:
    return f"{number:08d}-1111-4111-8111-111111111111"


def _name(number: int) -> str:
    return f"2026/Caf\u00e9_{number:08d}.heic"


def _fold(text: str) -> str:
    """Mimic Immich's `f_unaccent(...) ilike`: accent- and case-insensitive."""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _library(root: str) -> list[dict[str, Any]]:
    """Assets under `root`, plus look-alikes that a server-side filter may also return."""
    paths = [
        f"{root}/{_name(1)}",
        unicodedata.normalize("NFD", f"{root}/{_name(2)}"),
        f"{root}/{_name(3)}",
        f"{root.upper()}/{_name(4)}",
        f"{root}2/{_name(4)}",
        f"/data{root}/{_name(4)}",
        f"/\u00e9xt/Photos/{_name(4)}",
        f"/data/upload/{_name(4)}",
        f"{root}/{_name(5)}",
        f"{root}/{_name(6)}",
        f"{root}/2026/unknown.heic",
    ]
    return [
        {
            "id": f"as{position}",
            "originalPath": path,
            "updatedAt": "2026-12-23T00:00:00.000Z",
            "isFavorite": position != 3,
            "tags": [{"value": f"immich:tag{position}"}],
            "trashed": position == 9,  # `_name(5)`: hidden from flat searches by default
        }
        for position, path in enumerate(paths, start=1)
    ]


ALBUMS = {"alb1": ("Immich/Trips", ["as1", "as2", "as4"]), "alb2": ("Immich/Pets", ["as10"])}


@dataclass
class GoldenServer:
    """List-backed Immich that enforces the request rules of each server version."""

    library: list[dict[str, Any]]
    version: Version | None
    bodies: list[dict[str, Any]] = field(default_factory=list)
    version_requests: int = 0

    @property
    def structured(self) -> bool:
        return self.version is not None and self.version >= (3, 2, 0)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/server/version":
            self.version_requests += 1
            if self.version is None:
                return httpx.Response(404)
            keys = ("major", "minor", "patch")
            return httpx.Response(200, json=dict(zip(keys, self.version, strict=True)))
        if path == "/api/albums":
            return httpx.Response(200, json=[self._album(album_id) for album_id in ALBUMS])
        if path.startswith("/api/albums/"):
            return httpx.Response(200, json=self._album(path.rpartition("/")[2], detail=True))
        body = json.loads(request.content)
        self.bodies.append(body)
        return self._search(body)

    def _album(self, album_id: str, *, detail: bool = False) -> dict[str, Any]:
        name, members = ALBUMS[album_id]
        album: dict[str, Any] = {"id": album_id, "albumName": name, "assetCount": len(members)}
        if detail and (self.version is None or self.version < (3, 0, 0)):
            album["assets"] = [a for a in self.library if a["id"] in members]
        return album

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        if body.keys() & {"filter", "cursor"}:
            if not self.structured or body.keys() & FLAT_KEYS:
                return httpx.Response(400)
            start, pool = int(body.get("cursor", "at-0")[3:]), self._structured(body["filter"])
        else:
            start, pool = (body.get("page", 1) - 1) * body["size"], self._flat(body)
        end = start + body["size"]
        more = end < len(pool)
        assets: dict[str, Any] = {"items": pool[start:end], "nextPage": None}
        if self.structured:
            assets["nextCursor"] = None
        if more and "filter" in body:
            assets["nextCursor"] = f"at-{end}"
        elif more:
            assets["nextPage"] = str(body.get("page", 1) + 1)
        return httpx.Response(200, json={"assets": assets})

    def _flat(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        needle = _fold(body.get("originalPath", ""))
        pool = [a for a in self.library if needle in _fold(a["originalPath"]) and not a["trashed"]]
        return self._members(pool, body.get("albumIds"))

    def _structured(self, tree: dict[str, Any]) -> list[dict[str, Any]]:
        prefix = _fold(tree.get("originalPath", {}).get("startsWith", ""))
        pool = [a for a in self.library if _fold(a["originalPath"]).startswith(prefix)]
        if tree.get("trashedAt") == {"eq": None}:
            pool = [a for a in pool if not a["trashed"]]
        return self._members(pool, tree.get("albumIds", {}).get("any"))

    @staticmethod
    def _members(pool: list[dict[str, Any]], ids: list[str] | None) -> list[dict[str, Any]]:
        if ids is None:
            return pool
        return [a for a in pool if any(a["id"] in ALBUMS[album_id][1] for album_id in ids)]


def make_config(root: Path, external_root: str) -> AppConfig:
    state, spool = root / "state", root / "spool"
    state.mkdir()
    spool.mkdir()
    conn = sqlite3.connect(state / "export.db")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.executemany(
        "INSERT INTO export_data VALUES (?, ?)",
        [(_uuid(n), str(spool / _name(n))) for n in range(1, 7)],
    )
    conn.commit()
    conn.close()
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="immich_api", url=BASE_URL, external_root=external_root),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def fetch(cfg: AppConfig, server: GoldenServer) -> Any:
    def factory(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
        transport = httpx.MockTransport(server.handle)
        return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

    with (
        patch("cloudalbumsync.cli.resolve_immich_api_key", return_value="tok_ok"),
        patch("cloudalbumsync.cli.ImmichClient", side_effect=factory),
    ):
        return _fetch_bridge_records(cfg)


def plan_operations(cfg: AppConfig, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Plan against a ledger that wrote albums for assets 3, 4 and 5, all still in Photos."""
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=_uuid(number),
                op_hash=f"h{number}",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/Old",),
                album_ids={"Immich/Old": "ID-old"},
            )
            for number in (3, 4, 5)
        ]
    )
    snapshot = {
        _uuid(number): PhotoSnapshotItem(
            uuid=_uuid(number),
            original_filename="x.heic",
            date="2026-12-23",
            albums=("Immich/Old",) if number in (3, 4, 5) else (),
        )
        for number in range(1, 7)
    }
    return [op.to_dict() for op in reconcile_operations(records, ledger=ledger, snapshot=snapshot)]


VERSIONS: list[Version | None] = [None, (2, 0, 0), (3, 1, 9), (3, 2, 0), (4, 0, 1)]


@pytest.mark.parametrize("page_size", [1, 2, 3, 1000])
@pytest.mark.parametrize("version", VERSIONS, ids=str)
@pytest.mark.parametrize("external_root", [ASCII_ROOT, ACCENT_ROOT, "/"], ids=ascii)
def test_operations_match_v0_1_0(
    tmp_path: Path, external_root: str, version: Version | None, page_size: int
) -> None:
    cfg = make_config(tmp_path.resolve(), external_root)
    cfg = replace(cfg, immich=replace(cfg.immich, page_size=page_size))
    server = GoldenServer(_library(ASCII_ROOT if external_root == "/" else external_root), version)
    records, unverified = fetch(cfg, server)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["operations"][external_root]
    assert plan_operations(cfg, records) == golden
    assert unverified == frozenset()
    assert server.version_requests == 1
    assert all(("filter" in body) == server.structured for body in server.bodies)


def test_golden_operations_cover_adds_and_removals() -> None:
    operations = json.loads(GOLDEN.read_text(encoding="utf-8"))["operations"]
    for root in (ASCII_ROOT, ACCENT_ROOT):
        by_uuid = {op["uuid"]: op for op in operations[root]}
        assert by_uuid[_uuid(1)]["albums_to_add"] == ["Immich/Trips"]
        assert by_uuid[_uuid(3)]["albums_to_remove"] == ["Immich/Old"]
        # Asset 4 only exists outside the root and asset 5 is trashed: neither may be touched.
        assert not by_uuid.keys() & {_uuid(4), _uuid(5)}
