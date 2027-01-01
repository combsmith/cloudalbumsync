"""Incremental ticks poll only what changed since a watermark, without phantom removals (#18)."""

from __future__ import annotations

import json
import random
import sqlite3
import subprocess
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.bridge_state import WATERMARK_OVERLAP
from cloudalbumsync.cli import _run_bridge_phase
from cloudalbumsync.exceptions import CloudAlbumSyncError, ImmichApiError, MetadataBridgeError
from cloudalbumsync.immich import ImmichClient, load_immich_canary
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    ForwardMirrorConfig,
    LedgerEntry,
    PhotoSnapshotItem,
    WritebackOperation,
)
from cloudalbumsync.photos_jxa import apply_jxa_batches, run_photokit_removals
from cloudalbumsync.reconciler import reconcile_operations
from tests.immich_benchmark import (
    EXTERNAL_ROOT,
    HELD_OUT,
    PRIMARY,
    SEARCH,
    VERSION,
    LibrarySpec,
    SyntheticImmichServer,
)
from tests.test_bridge_state import FIXTURES, HOUR, NOW, PETS, TRIPS, U1, U2, Bridge, _cfg

FLAT, STRUCTURED = (3, 1, 0), (4, 0, 1)
MINUTE = 60.0
OVERLAP = WATERMARK_OVERLAP.total_seconds()
# The server clock runs behind the Mac, so a watermark taken from the local clock loses changes.
SERVER_START = NOW - 5 * HOUR
Version = tuple[int, int, int]


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


def _iso(moment: float) -> str:
    text = datetime.fromtimestamp(moment, UTC).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


@dataclass
class Asset:
    uuid: str
    path: str
    updated: float
    favorite: bool | None = False


@dataclass
class Album:
    name: str
    updated: float
    members: set[str] = field(default_factory=set)


@dataclass
class EditableImmich:
    """Immich with a clock, whose edits move the same timestamps as the real server.

    Adding to an album moves the album's `updatedAt` but not the asset's; removing moves neither.
    """

    version: Version | None = STRUCTURED
    clock: float = SERVER_START
    assets: dict[str, Asset] = field(default_factory=dict)
    albums: dict[str, Album] = field(default_factory=dict)
    broken: str | None = None
    bodies: list[dict[str, Any]] = field(default_factory=list)

    def tick(self, seconds: float = MINUTE) -> float:
        self.clock += seconds
        return self.clock

    def put_asset(self, asset_id: str, uuid: str, name: str, *, favorite: bool = False) -> None:
        self.assets[asset_id] = Asset(uuid, f"/ext/2026/{name}", self.tick(), favorite)

    def edit(self, asset_id: str, *, favorite: bool | None = None) -> None:
        asset = self.assets[asset_id]
        asset.updated = self.tick()
        asset.favorite = asset.favorite if favorite is None else favorite

    def put_album(self, album_id: str, name: str, *members: str) -> None:
        self.albums[album_id] = Album(name, self.tick(), set(members))

    def add(self, album_id: str, asset_id: str) -> None:
        self.albums[album_id].members.add(asset_id)
        self.albums[album_id].updated = self.tick()

    def remove(self, album_id: str, asset_id: str) -> None:
        self.albums[album_id].members.discard(asset_id)

    def delete(self, asset_id: str) -> None:
        del self.assets[asset_id]
        for album in self.albums.values():
            album.members.discard(asset_id)

    def desired_albums(self, uuid: str) -> set[str]:
        ids = {i for i, asset in self.assets.items() if asset.uuid == uuid}
        return {album.name for album in self.albums.values() if album.members & ids}

    def desired_favorite(self, uuid: str) -> bool | None:
        siblings = [asset for asset in self.assets.values() if asset.uuid == uuid]
        return max(siblings, key=lambda asset: asset.updated).favorite if siblings else None

    @property
    def asset_searches(self) -> list[str | None]:
        """The changed-since condition of every asset search, None when it had none."""
        flat = [body.get("filter", body) for body in self.bodies]
        searches = [tree for tree in flat if "albumIds" not in tree and "isOffline" not in tree]
        return [
            tree["updatedAfter"] if "updatedAfter" in tree else tree.get("updatedAt", {}).get("gte")
            for tree in searches
        ]

    # ---------------------------------------------------------------- HTTP

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/server/version":
            if self.version is None:
                return httpx.Response(404)
            keys = ("major", "minor", "patch")
            return httpx.Response(200, json=dict(zip(keys, self.version, strict=True)))
        if path == "/api/albums":
            if self.broken == "albums":
                return httpx.Response(500)
            return httpx.Response(200, json=[self._album(i) for i in sorted(self.albums)])
        if path.startswith("/api/albums/"):
            return httpx.Response(200, json=self._album(path.rpartition("/")[2]))
        body = json.loads(request.content)
        self.bodies.append(body)
        if body.get("filter", body).get("isOffline"):
            return httpx.Response(200, json={"assets": {"items": []}})
        return self._search(body)

    def _album(self, album_id: str) -> dict[str, Any]:
        album = self.albums[album_id]
        newest = max((self.assets[i].updated for i in album.members), default=None)
        return {
            "id": album_id,
            "albumName": album.name,
            "updatedAt": _iso(album.updated),
            "assetCount": len(album.members),
            "lastModifiedAssetTimestamp": None if newest is None else _iso(newest),
        }

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        structured = "filter" in body
        assert structured is (self.version is not None and self.version >= (3, 2, 0))
        tree = body.get("filter", body)
        album_ids = tree["albumIds"]["any"] if structured and "albumIds" in tree else None
        album_ids = album_ids or tree.get("albumIds")
        if self.broken == "search" and not album_ids:
            return httpx.Response(500)
        since = tree.get("updatedAt", {}).get("gte") if structured else tree.get("updatedAfter")
        found = sorted(self.albums[album_ids[0]].members if album_ids else self.assets)
        found = [i for i in found if since is None or _iso(self.assets[i].updated) >= since]
        start = int(body.get("cursor", 0)) if structured else (body["page"] - 1) * body["size"]
        end = start + body["size"]
        token = None if end >= len(found) else end if structured else body["page"] + 1
        items = [self._asset(i) for i in found[start:end]]
        key = "nextCursor" if structured else "nextPage"
        page = {"items": items, key: None if token is None else str(token)}
        return httpx.Response(200, json={"assets": page})

    def _asset(self, asset_id: str) -> dict[str, Any]:
        asset = self.assets[asset_id]
        return {
            "id": asset_id,
            "originalPath": asset.path,
            "updatedAt": _iso(asset.updated),
            "isFavorite": asset.favorite,
        }


# --------------------------------------------------------------------------- single ticks


@pytest.fixture(params=[FLAT, STRUCTURED], ids=["flat", "structured"])
def server(request: pytest.FixtureRequest) -> EditableImmich:
    """Two photos in one album, all older than the overlap once `library` was edited last."""
    fake = EditableImmich(version=request.param)
    fake.put_asset("as1", U1, "as1.heic")
    fake.put_asset("as2", U2, "as2.heic")
    fake.put_album("alb1", TRIPS, "as1")
    fake.tick(HOUR)
    fake.assets["other"] = Asset("", "/data/upload/x.heic", fake.clock)
    return fake


@pytest.fixture
def bridge(tmp_path: Path, server: EditableImmich) -> Bridge:
    snapshot = {uid: PhotoSnapshotItem(uid, "x.heic", "2026-12-23") for uid in (U1, U2)}
    return Bridge(_cfg(tmp_path.resolve()), server.handle, snapshot)


def _add_export_row(bridge: Bridge, uid: str, path: str) -> None:
    conn = sqlite3.connect(bridge.cfg.state_dir / "export.db")
    with conn:
        conn.execute("INSERT INTO export_data VALUES (?, ?)", (uid, path))
    conn.close()


def _watermark(bridge: Bridge) -> object:
    return bridge.saved()["asset_watermark"]


def test_tick_asks_for_changes_since_the_watermark_minus_the_overlap(
    bridge: Bridge, server: EditableImmich
) -> None:
    newest = server.clock
    assert bridge.run().sweep == "full"
    assert server.asset_searches == [None]
    assert _watermark(bridge) == _iso(newest)
    server.bodies.clear()
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    assert server.asset_searches == [_iso(newest - OVERLAP)]
    assert bridge.ops == []


def test_overlap_catches_a_change_committed_late(bridge: Bridge, server: EditableImmich) -> None:
    bridge.run()
    server.assets["as2"].favorite = True
    server.assets["as2"].updated = server.clock - OVERLAP
    bridge.run(NOW + HOUR)
    assert [(op.uuid, op.favorite) for op in bridge.ops] == [(U2, True)]


def test_album_addition_reaches_photos_although_the_asset_is_unchanged(
    bridge: Bridge, server: EditableImmich
) -> None:
    server.put_album("alb2", PETS, "as2")
    bridge.run()
    server.add("alb1", "as2")
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    # PETS did not change, but its name must be known for this photo all the same.
    assert bridge.additions == {U2: (PETS, TRIPS)}
    assert bridge.ops[0].favorite is None
    server.put_album("alb3", "Immich/New", "as1")
    bridge.run(NOW + 2 * HOUR)
    assert bridge.additions == {U1: ("Immich/New", TRIPS)}


def test_embedded_2x_album_assets_also_carry_new_members(tmp_path: Path) -> None:
    server = EditableImmich(version=(2, 0, 0))
    server.put_asset("as1", U1, "as1.heic")
    server.put_album("alb1", TRIPS)
    server.tick(HOUR)
    server.put_asset("as2", U2, "as2.heic")

    def handle(request: httpx.Request) -> httpx.Response:
        response = server.handle(request)
        if not request.url.path.startswith("/api/albums/"):
            return response
        members = [server._asset(i) for i in sorted(server.albums["alb1"].members)]
        return httpx.Response(200, json=response.json() | {"assets": members})

    bridge = Bridge(_cfg(tmp_path.resolve()), handle)
    bridge.run()
    server.add("alb1", "as1")
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    assert bridge.additions == {U1: (TRIPS,)}


@pytest.mark.parametrize("failing", ["search", "write"])
def test_failed_run_asks_for_the_same_changes_again(
    bridge: Bridge, server: EditableImmich, failing: str
) -> None:
    bridge.run()
    before = _watermark(bridge)
    server.edit("as1", favorite=True)
    server.tick(HOUR)
    server.edit("as2", favorite=True)
    if failing == "search":
        server.broken = "search"
        with pytest.raises(ImmichApiError):
            bridge.run(NOW + HOUR)
    else:
        bridge.apply_error = MetadataBridgeError("boom")
        with pytest.raises(MetadataBridgeError):
            bridge.run(NOW + HOUR)
    assert _watermark(bridge) == before
    server.broken = bridge.apply_error = None
    bridge.run(NOW + 2 * HOUR)
    assert [(op.uuid, op.favorite) for op in bridge.ops] == [(U1, True), (U2, True)]
    assert _watermark(bridge) == _iso(server.clock)


def _malformed_page_two(server: EditableImmich) -> Callable[[httpx.Request], httpx.Response]:
    """Answer like `server`, but with an unreadable second page of every asset search."""

    def handle(request: httpx.Request) -> httpx.Response:
        response = server.handle(request)
        if request.url.path != "/api/search/metadata":
            return response
        body = json.loads(request.content)
        tree = body.get("filter", body)
        later = "cursor" in body or body.get("page", 1) > 1
        if later and "albumIds" not in tree:
            return httpx.Response(200, json={"assets": {"items": None}})
        return response

    return handle


def test_malformed_later_page_never_plans_the_removal_of_an_album(
    tmp_path: Path, server: EditableImmich
) -> None:
    # Two files of one photo; the one in the album is on the page that cannot be read.
    server.put_asset("as0", U1, "as0.dng")
    cfg = _cfg(tmp_path.resolve())
    cfg = replace(cfg, immich=replace(cfg.immich, page_size=1))
    snapshot = {U1: PhotoSnapshotItem(U1, "x.heic", "2026-12-23", albums=(TRIPS,))}
    bridge = Bridge(cfg, _malformed_page_two(server), snapshot)
    _add_export_row(bridge, U1, str(cfg.spool.dir / "2026/as0.dng"))
    ProvenanceLedger(cfg.state_dir).append_entries(
        [LedgerEntry(U1, "h", "confirmed_in_sqlite", NOW, albums_added=(TRIPS,))]
    )
    with pytest.raises(ImmichApiError, match="malformed"):
        bridge.run()
    assert bridge.ops == []
    assert not bridge.state_path.exists()


def test_malformed_later_page_keeps_the_watermark_of_a_tick(
    bridge: Bridge, server: EditableImmich
) -> None:
    bridge.cfg = replace(bridge.cfg, immich=replace(bridge.cfg.immich, page_size=1))
    bridge.run()
    before = bridge.saved()
    server.edit("as2", favorite=True)
    server.tick(HOUR)
    server.edit("as1", favorite=True)
    bridge.handle = _malformed_page_two(server)
    with pytest.raises(ImmichApiError, match="malformed"):
        bridge.run(NOW + HOUR)
    assert bridge.saved() == before
    bridge.handle = server.handle
    assert bridge.run(NOW + 2 * HOUR).sweep == "incremental"
    assert {op.uuid for op in bridge.ops if op.favorite} == {U1, U2}


def test_watermark_never_moves_back(bridge: Bridge, server: EditableImmich) -> None:
    bridge.run()
    before = _watermark(bridge)
    server.delete("other")
    result = bridge.run(NOW + HOUR)
    assert (result.sweep, result.warnings) == ("incremental", bridge.run(NOW + HOUR).warnings)
    assert not any("matched no assets" in text for text in result.warnings)
    assert _watermark(bridge) == before


def test_unknown_server_version_makes_the_run_full(bridge: Bridge, server: EditableImmich) -> None:
    bridge.run()
    server.version = None
    server.bodies.clear()
    assert bridge.run(NOW + HOUR).sweep == "full"
    assert server.asset_searches == [None]
    assert bridge.saved()["last_full_sync_at"] == NOW + HOUR


@pytest.mark.parametrize("stamp", [None, "", "soon", "2026-12-23T00:00:00", 7])
def test_without_a_usable_timestamp_every_run_is_full(
    bridge: Bridge, server: EditableImmich, stamp: object
) -> None:
    healthy = server.handle

    def undated(request: httpx.Request) -> httpx.Response:
        response = healthy(request)
        if request.url.path != "/api/search/metadata":
            return response
        items = [item | {"updatedAt": stamp} for item in response.json()["assets"]["items"]]
        return httpx.Response(200, json={"assets": {"items": items}})

    bridge.handle = undated
    assert [bridge.run().sweep, bridge.run(NOW + 60).sweep] == ["full", "full"]
    assert _watermark(bridge) is None


def test_member_of_a_changed_album_never_decides_the_favorite(
    bridge: Bridge, server: EditableImmich
) -> None:
    """The RAW file is older than its JPEG, which is absent from the tick."""
    _add_export_row(bridge, U1, "2026/as1.dng")
    server.assets["raw"] = Asset(U1, "/ext/2026/as1.dng", SERVER_START, favorite=True)
    bridge.run()
    assert {op.uuid: op.favorite for op in bridge.ops} == {U1: None}
    server.put_album("alb2", PETS, "raw")
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    (op,) = bridge.ops
    assert (op.albums_to_add, op.favorite, op.source_assets) == ((PETS,), None, ("raw",))
    # Once the RAW file itself changes it is the newest one, and a full sweep agrees.
    server.edit("raw")
    bridge.run(NOW + 2 * HOUR)
    assert bridge.ops[0].favorite is True
    bridge.run(NOW + 2 * HOUR, full_reconcile=True)
    assert bridge.ops[0].favorite is True


def test_tick_keeps_the_canary_counts_of_the_full_sweep(
    bridge: Bridge, server: EditableImmich
) -> None:
    bridge.run()
    before = load_immich_canary(bridge.cfg.state_dir)
    server.edit("as1")
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    after = load_immich_canary(bridge.cfg.state_dir)
    assert before is not None and after is not None
    assert (after.live_count, after.matched_count) == (before.live_count, before.matched_count)
    assert (after.live_count, after.state) == (2, "ok")


# --------------------------------------------------------------------------- forward mirror


def _with_mirror(bridge: Bridge) -> list[str]:
    """Turn the section on, and return the list that collects every album whose members are read."""
    bridge.cfg = replace(bridge.cfg, forward_mirror=ForwardMirrorConfig())
    fetched: list[str] = []
    healthy = bridge.handle

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/albums/"):
            fetched.append(path.rpartition("/")[2])
        elif path == "/api/search/metadata":
            body = json.loads(request.content)
            tree = body.get("filter", body)
            ids = tree.get("albumIds") or []
            fetched.extend(ids["any"] if isinstance(ids, dict) else ids)
        response = healthy(request)
        if path != "/api/albums":
            return response
        # An album without a count can never be verified.
        albums = [
            album | {"assetCount": None} if album["id"].startswith("mirror") else album
            for album in response.json()
        ]
        return httpx.Response(200, json=albums)

    bridge.handle = handle
    return fetched


def test_mirror_albums_are_never_read_or_reported(bridge: Bridge, server: EditableImmich) -> None:
    server.put_album("mirror1", "Photos/Trips", "as1", "as2")
    server.put_album("mirror2", "PHOTOS/Pets", "as2")
    server.put_album("near", "Photos of us", "as2")
    fetched = _with_mirror(bridge)
    result = bridge.run()
    assert set(fetched) == {"alb1", "near"}
    assert bridge.additions == {U1: (TRIPS,)}
    assert not any("unverified" in text for text in result.warnings)
    assert set(bridge.saved()["albums"]) == {"alb1", "near"}

    fetched.clear()
    server.add("mirror2", "as1")
    server.add("alb1", "as2")
    result = bridge.run(NOW + HOUR)
    assert (result.sweep, set(fetched)) == ("incremental", {"alb1"})
    assert bridge.additions == {U2: (TRIPS,)}


def test_mirror_albums_are_read_without_the_section(bridge: Bridge, server: EditableImmich) -> None:
    server.put_album("mirror1", "Photos/Trips", "as1")
    fetched = _with_mirror(bridge)
    bridge.cfg = replace(bridge.cfg, forward_mirror=None)
    result = bridge.run()
    assert "mirror1" in fetched
    assert any("unverified" in text and "Photos/Trips" in text for text in result.warnings)
    assert not bridge.state_path.exists()


def test_forward_prefix_matches_nfd_album_names(bridge: Bridge, server: EditableImmich) -> None:
    server.put_album("mirror1", unicodedata.normalize("NFD", "Fotoalbén/Trips"), "as1")
    fetched = _with_mirror(bridge)
    prefix = unicodedata.normalize("NFC", "Fotoalbén/")
    bridge.cfg = replace(bridge.cfg, forward_mirror=ForwardMirrorConfig(prefix))
    bridge.run()
    assert set(fetched) == {"alb1"}


def test_skipping_mirror_albums_keeps_the_planned_operations(
    bridge: Bridge, server: EditableImmich
) -> None:
    server.put_album("alb2", PETS, "as2")
    server.put_album("mirror1", "Photos/Trips", "as1", "as2")
    ProvenanceLedger(bridge.cfg.state_dir).append_entries(
        [LedgerEntry(U2, "h", "confirmed_in_sqlite", 1.0, albums_added=(TRIPS,))]
    )
    bridge.snapshot[U2] = PhotoSnapshotItem(U2, "x.heic", "2026-12-23", albums=(TRIPS,))
    bridge.run(full_reconcile=True)
    before = bridge.ops
    assert (bridge.additions, bridge.removals) == ({U1: (TRIPS,), U2: (PETS,)}, {U2: (TRIPS,)})
    bridge.cfg = replace(bridge.cfg, forward_mirror=ForwardMirrorConfig())
    bridge.run(full_reconcile=True)
    assert bridge.ops == before


# --------------------------------------------------------------------------- randomized


TICKS = 40
SEEDS = (0, 1, 2, 3, 5, 6, 7, 8)  # each history includes failures, user deletions and removals
UUIDS = [f"{n:08X}-1111-4111-8111-111111111111" for n in range(1, 8)]
ALBUM_NAMES = [f"Immich/A{n}" for n in range(4)]
FAILURES = ["albums", "search", "write", "removal"]


@dataclass(frozen=True)
class Step:
    """Edits before one tick and how the tick runs; numbers pick a target when applied."""

    edits: tuple[tuple[str, int, int, float], ...]
    full: bool
    stale_snapshot: bool
    failure: str | None
    victim: str


def _script(rng: random.Random, *, asset_deletions: bool, user_deletions: bool) -> list[Step]:
    kinds = ["edit", "favorite", "favorite", "add", "add", "add", "remove", "remove"]
    kinds += ["delete"] * asset_deletions + ["user"] * (2 * user_deletions)
    return [
        Step(
            edits=tuple(
                (rng.choice(kinds), rng.randrange(1000), rng.randrange(1000), rng.uniform(1, 900))
                for _ in range(rng.randrange(5))
            ),
            full=number % 10 == 9 or rng.random() < 0.1,
            stale_snapshot=rng.random() < 0.25,
            failure=(
                "search"
                if number % 10 == 4
                else rng.choice(FAILURES)
                if rng.random() < 0.25
                else None
            ),
            victim=rng.choice(UUIDS),
        )
        for number in range(TICKS)
    ]


@dataclass
class Photo:
    albums: set[str] = field(default_factory=set)
    favorite: bool = False


@dataclass
class Simulation:
    """A Mac and an Immich server; write-back runs the real ledger code on a simulated Photos."""

    cfg: AppConfig
    server: EditableImmich
    always_full: bool = False
    photos: dict[str, Photo] = field(default_factory=lambda: {u: Photo() for u in UUIDS})
    snapshot: dict[str, PhotoSnapshotItem] = field(default_factory=dict)
    snapshot_at: float = 0.0
    now: float = NOW
    ops: list[WritebackOperation] = field(default_factory=list)
    user_deleted: set[tuple[str, str, str]] = field(default_factory=set)
    lost_an_asset: set[str] = field(default_factory=set)
    sweeps: list[str] = field(default_factory=list)
    failed: int = 0
    removed: set[tuple[str, str]] = field(default_factory=set)

    def play(self, script: list[Step]) -> None:
        for step in script:
            for kind, first, second, seconds in step.edits:
                self.server.tick(seconds)
                self._edit(kind, first, second)
            self.run(step)
        self.run(Step((), full=True, stale_snapshot=False, failure=None, victim=""))

    def _edit(self, kind: str, first: int, second: int) -> None:
        server = self.server
        asset_ids = sorted(server.assets)
        album_id = sorted(server.albums)[first % len(server.albums)]
        members = sorted(server.albums[album_id].members)
        written = sorted((u, a) for u, photo in self.photos.items() for a in photo.albums)
        if kind == "user" and written:
            uid, album = written[first % len(written)]
            self.photos[uid].albums.discard(album)
            self.user_deleted.add((uid, "album", album))
        elif kind == "remove" and members:
            server.remove(album_id, members[second % len(members)])
        elif kind in ("edit", "favorite", "add", "delete") and asset_ids:
            asset_id = asset_ids[second % len(asset_ids)]
            if kind == "add":
                server.add(album_id, asset_id)
            elif kind == "delete":
                self.lost_an_asset.add(server.assets[asset_id].uuid)
                server.delete(asset_id)
            else:
                flipped = not server.assets[asset_id].favorite
                server.edit(asset_id, favorite=flipped if kind == "favorite" else None)

    def run(self, step: Step) -> None:
        self.now += 30 * MINUTE
        if not step.stale_snapshot or not self.snapshot:
            self.snapshot_at = self.now
            self.snapshot = {
                uid: PhotoSnapshotItem(
                    uid, "x", "2026-12-23", albums=tuple(sorted(p.albums)), favorite=p.favorite
                )
                for uid, p in self.photos.items()
            }
        self.ops = []
        self.server.bodies.clear()
        self.server.broken = step.failure
        try:
            self._bridge(step)
        except CloudAlbumSyncError:
            assert step.failure is not None
            self.failed += 1
        else:
            self._check_arrived()
        self._check()

    def _check_arrived(self) -> None:
        """After a successful run every addition and favorite in Immich is in Photos.

        Left out: what a user deleted, photos that lost an asset (that gives no record), and
        albums the bridge removed a photo from, which an old snapshot may still show as present.
        """
        gone = {(uid, album) for uid, _field, album in self.user_deleted} | self.removed
        for uid in set(UUIDS) - self.lost_an_asset:
            wanted = {(uid, album) for album in self.server.desired_albums(uid)} - gone
            missing = {album for _uid, album in wanted} - self.photos[uid].albums
            assert not missing, f"{uid} not added to {missing}"
            if self.server.desired_favorite(uid):
                assert self.photos[uid].favorite, f"{uid} not a favorite"

    def _check(self) -> None:
        """Hold after every tick, failed or not."""
        searches = self.server.asset_searches
        if searches:
            incremental = searches[0] is not None
            self.sweeps.append("incremental" if incremental else "full")
            for op in self.ops:
                assert not (incremental and op.albums_to_remove), f"removal in a tick: {op}"
                assert set(op.albums_to_add) <= self.server.desired_albums(op.uuid)
                if op.favorite is not None:
                    assert op.favorite == self.server.desired_favorite(op.uuid), op
        tombstones = ProvenanceLedger(self.cfg.state_dir).load_tombstones()
        assert tombstones <= self.user_deleted, "phantom tombstone"

    def _bridge(self, step: Step) -> BridgeRunResult:
        transport = httpx.MockTransport(self.server.handle)

        def client(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
            return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

        def plan(*args: Any, **kwargs: Any) -> list[WritebackOperation]:
            self.ops = reconcile_operations(*args, **kwargs)
            return self.ops

        def write(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            rows = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
            victim = step.victim if step.failure == "write" else None
            return self._completed([self._write(row, victim) for row in rows])

        def remove(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if step.failure == "removal":
                return subprocess.CompletedProcess(command, 1, "", "boom")
            requests = json.loads(Path(command[-1]).read_text(encoding="utf-8"))["removals"]
            for row in requests:
                self.photos[row["uuid"]].albums.discard(row["album_title"])
            self.removed |= {(row["uuid"], row["album_title"]) for row in requests}
            count = len(requests)
            return self._completed(
                {"removed_count": count, "skipped_count": 0, "removed": requests, "failures": []}
            )

        with (
            patch("time.time", side_effect=lambda: self.now),
            patch("cloudalbumsync.cli.verify_system_photo_library"),
            patch("cloudalbumsync.cli.check_photos_automation_tcc"),
            patch(
                "cloudalbumsync.cli.refresh_photos_snapshot",
                return_value=(self.snapshot, True, True),
            ),
            patch("cloudalbumsync.cli.snapshot_watermark", return_value=self.snapshot_at),
            patch("cloudalbumsync.cli.resolve_config_api_key", return_value="k"),
            patch("cloudalbumsync.cli.ImmichClient", side_effect=client),
            patch("cloudalbumsync.cli.reconcile_operations", side_effect=plan),
            patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="osascript"),
            patch(
                "cloudalbumsync.cli.apply_jxa_batches",
                side_effect=lambda ops, **kw: apply_jxa_batches(ops, runner=write, **kw),
            ),
            patch(
                "cloudalbumsync.cli.run_photokit_removals",
                side_effect=lambda ops, **kw: run_photokit_removals(
                    ops, runner=remove, helper_path=Path("helper"), **kw
                ),
            ),
        ):
            return _run_bridge_phase(self.cfg, full_reconcile=self.always_full or step.full)

    def _write(self, row: dict[str, Any], victim: str | None) -> dict[str, Any]:
        uid = row["uuid"]
        if uid == victim:
            return {"uuid": uid, "status": "error", "error": "boom"}
        self.photos[uid].albums.update(row["albums_to_add"])
        if row["favorite"] is not None:
            self.photos[uid].favorite = row["favorite"]
        return {"uuid": uid, "status": "ok", "album_ids": {a: a for a in row["albums_to_add"]}}

    @staticmethod
    def _completed(answer: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, json.dumps(answer), "")


def _simulate(
    root: Path, seed: int, *, always_full: bool = False, asset_deletions: bool, user_deletions: bool
) -> Simulation:
    """Play the script of `seed`; the same seed gives Immich the same history in every run."""
    rng = random.Random(seed)
    server = EditableImmich(version=rng.choice([FLAT, STRUCTURED]))
    rows: dict[str, str] = {}
    extensions = [("heic",), ("jpg", "dng"), ("heic", "mov")]
    for number, uid in enumerate(UUIDS):
        for extension in extensions[number % 3]:
            name = f"p{number}.{extension}"
            server.put_asset(f"{number}-{extension}", uid, name, favorite=rng.random() < 0.3)
            server.tick(rng.uniform(0, HOUR))
            rows[name] = uid
    for number, name in enumerate(ALBUM_NAMES):
        server.put_album(f"alb{number}", name, *rng.sample(sorted(server.assets), 3))
    root.mkdir()
    cfg = _cfg(root, rows={U1: "2026/unused.heic"})
    conn = sqlite3.connect(cfg.state_dir / "export.db")
    with conn:
        conn.executemany(
            "INSERT INTO export_data VALUES (?, ?)", [(u, f"2026/{n}") for n, u in rows.items()]
        )
    conn.close()
    cfg = replace(cfg, immich=replace(cfg.immich, page_size=rng.choice([2, 5, 1000])))
    simulation = Simulation(cfg, server, always_full=always_full)
    script = _script(rng, asset_deletions=asset_deletions, user_deletions=user_deletions)
    try:
        simulation.play(script)
    except AssertionError as exc:
        raise AssertionError(f"seed {seed}: {exc}") from exc
    return simulation


@pytest.mark.parametrize("seed", SEEDS)
def test_random_history_has_no_phantom_removals_or_tombstones(tmp_path: Path, seed: int) -> None:
    """The checks run inside the simulation, after every tick."""
    simulation = _simulate(
        tmp_path.resolve() / "mixed", seed, asset_deletions=True, user_deletions=True
    )
    assert simulation.sweeps.count("incremental") >= TICKS // 2, f"seed {seed}"
    assert simulation.sweeps.count("full") >= 2, f"seed {seed}"
    assert simulation.failed and simulation.removed and simulation.user_deleted, f"seed {seed}"


def test_simulation_detects_removals_on_incremental_ticks(tmp_path: Path) -> None:
    """Prove the randomized test can fail: let incremental ticks plan removals."""
    plan = reconcile_operations

    def unsafe(*args: Any, **kwargs: Any) -> list[WritebackOperation]:
        kwargs["suppress_removals"] = False
        return plan(*args, **kwargs)

    with (
        patch(f"{__name__}.reconcile_operations", side_effect=unsafe),
        pytest.raises(AssertionError, match=r"seed 0: removal in a tick"),
    ):
        _simulate(tmp_path.resolve() / "unsafe", 0, asset_deletions=True, user_deletions=True)


@pytest.mark.parametrize("asset_deletions", [False, True])
@pytest.mark.parametrize("seed", SEEDS)
def test_final_full_sweep_gives_the_same_photos_as_only_full_sweeps(
    tmp_path: Path, seed: int, asset_deletions: bool
) -> None:
    """Without user deletions both ways converge, as far as Immich still has the assets.

    A photo whose assets are all gone from Immich gives no record, so its albums stay as they
    were. The two ways may then differ, but only in albums that a removal in Immich was about: one
    still waiting for a full sweep, or one undone in Immich while the snapshot was old.
    """
    root = tmp_path.resolve()
    mixed, full = (
        _simulate(
            root / str(always_full),
            seed,
            always_full=always_full,
            asset_deletions=asset_deletions,
            user_deletions=False,
        )
        for always_full in (False, True)
    )
    assert "incremental" in mixed.sweeps and "incremental" not in full.sweeps, f"seed {seed}"
    assert mixed.server.assets == full.server.assets, f"seed {seed}"
    if not asset_deletions:
        assert mixed.photos == full.photos, f"seed {seed}"
        return
    for uid in UUIDS:
        ours, theirs = mixed.photos[uid], full.photos[uid]
        if uid not in mixed.lost_an_asset or mixed.server.desired_favorite(uid) is not None:
            assert ours == theirs, f"seed {seed}: {uid}"
        else:
            removed = {album for owner, album in mixed.removed | full.removed if owner == uid}
            assert ours.albums ^ theirs.albums <= removed, f"seed {seed}: {uid}"


# --------------------------------------------------------------------------- benchmark


@pytest.mark.parametrize("spec", [PRIMARY, HELD_OUT], ids=lambda spec: spec.name)
def test_tick_makes_90_percent_fewer_requests_than_v0_1_0(
    tmp_path: Path, spec: LibrarySpec
) -> None:
    server = SyntheticImmichServer(spec, "3.x", STRUCTURED)
    revisions = {spec.album_id(n): "r1" for n in range(spec.albums)}

    def handle(request: httpx.Request) -> httpx.Response:
        """The frozen library has no album change fields, so add them to its album list."""
        response = server.handle(request)
        if request.url.path != "/api/albums":
            return response
        listed = [album | {"updatedAt": revisions[album["id"]]} for album in response.json()]
        return httpx.Response(200, json=listed)

    indexes = [i for i in range(spec.timeline_assets) if spec.asset(i)["libraryId"]][:21]
    bridge = Bridge(_cfg(tmp_path.resolve()), handle)
    for index in indexes:
        asset = spec.asset(index)
        # The file name embeds the asset number where the bridge expects the UUID prefix.
        uid = f"{asset['originalFileName'][-13:-5]}{U1[8:]}"
        _add_export_row(bridge, uid, asset["originalPath"].removeprefix(f"{EXTERNAL_ROOT}/"))
    # The library gives every asset the same `updatedAt`. One edit after that import moves the
    # watermark past it, as in any library that has been used since.
    server.edited[indexes[20]] = "2026-12-24T00:00:00.000Z"
    assert bridge.run().sweep == "full"
    server.requests.clear()
    server.edited |= dict.fromkeys(indexes[:20], "2026-12-25T00:00:00.000Z")
    for number in (3, 5):
        revisions[spec.album_id(number)] = "r2"

    result = bridge.run(NOW + HOUR)

    assert result.sweep == "incremental"
    assert _watermark(bridge) == "2026-12-25T00:00:00.000Z"
    baseline_file = f"immich_v0_1_0_baseline_{spec.name.replace('-', '_')}.json"
    baseline = json.loads((FIXTURES / baseline_file).read_text(encoding="utf-8"))
    total = sum(server.requests.values())
    assert result.immich_requests == total
    assert total <= 10 and total < 0.1 * baseline["total_requests"], dict(server.requests)
    # Changed assets, two albums and the offline check of the mount canary.
    assert (server.requests[VERSION], server.requests[SEARCH]) == (1, 4)
