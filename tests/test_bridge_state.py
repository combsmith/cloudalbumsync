"""Full sweeps, incremental ticks and the album membership cache (#17)."""

from __future__ import annotations

import json
import sqlite3
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.bridge_state import (
    BRIDGE_STATE_FILE,
    BridgeSyncState,
    CachedAlbum,
    album_stamp,
    config_fingerprint,
    decide_sweep,
    load_bridge_state,
    save_bridge_state,
)
from cloudalbumsync.cli import _build_parser, _run_bridge_phase, main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import ConfigError, ImmichApiError, MetadataBridgeError
from cloudalbumsync.immich import ImmichClient, load_immich_canary
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    ForwardMirrorConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.reconciler import reconcile_operations
from tests.immich_benchmark import (
    ALBUM_DETAIL,
    EXTERNAL_ROOT,
    HELD_OUT,
    PRIMARY,
    LibrarySpec,
    SyntheticImmichServer,
)

BASE_URL = "https://immich.example.invalid"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = 1_800_000_000.0
HOUR = 3600.0
U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
TRIPS, PETS = "Immich/Trips", "Immich/Pets"
STAMP = ("2026-12-23T00:00:00.000Z", 2, "2026-12-01T00:00:00.000Z")


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


@dataclass
class FakeImmich:
    """Immich 3.x whose album list and membership can be edited between runs."""

    albums: dict[str, dict[str, Any]] = field(default_factory=dict)
    members: dict[str, list[str]] = field(default_factory=dict)
    fetched: list[str] = field(default_factory=list)

    def put(self, album_id: str, name: str, members: list[str], **changes: Any) -> None:
        self.members[album_id] = members
        self.albums[album_id] = {
            "id": album_id,
            "albumName": name,
            "updatedAt": STAMP[0],
            "assetCount": len(members),
            "lastModifiedAssetTimestamp": STAMP[2],
        } | changes

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/albums":
            return httpx.Response(200, json=list(self.albums.values()))
        if path.startswith("/api/albums/"):
            return httpx.Response(200, json={"id": path.rpartition("/")[2]})
        if path == "/api/server/version":
            return httpx.Response(200, json={"major": 3, "minor": 0, "patch": 0})
        if path != "/api/search/metadata":
            return httpx.Response(404)
        body = json.loads(request.content)
        if body.get("isOffline"):
            return httpx.Response(200, json={"assets": {"items": []}})
        ids = ["as1", "as2"]
        if body.get("albumIds"):
            (album_id,) = body["albumIds"]
            self.fetched.append(album_id)
            ids = self.members[album_id]
        # All equally old, so every asset stays inside the overlap of an incremental tick.
        items = [
            {"id": i, "originalPath": f"/ext/2026/{i}.heic", "updatedAt": STAMP[0]} for i in ids
        ]
        return httpx.Response(200, json={"assets": {"items": items, "nextPage": None}})


def _cfg(root: Path, *, mode: str = "immich_api", rows: dict[str, str] | None = None) -> AppConfig:
    state, spool = root / "state", root / "spool"
    state.mkdir()
    spool.mkdir()
    conn = sqlite3.connect(state / "export.db")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    found = rows or {U1: "2026/as1.heic", U2: "2026/as2.heic"}
    conn.executemany("INSERT INTO export_data VALUES (?, ?)", list(found.items()))
    conn.commit()
    conn.close()
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(
            mode=mode, url=BASE_URL, external_root="/ext", queue_path=root / "queue.jsonl"
        ),
        photos=PhotosConfig(library_path=root / "P.photoslibrary"),
    )


@dataclass
class Bridge:
    """Runs bridge phases against `handle` and records the planned operations."""

    cfg: AppConfig
    handle: Callable[[httpx.Request], httpx.Response]
    snapshot: dict[str, PhotoSnapshotItem] = field(default_factory=dict)
    ops: list[WritebackOperation] = field(default_factory=list)
    apply_error: Exception | None = None
    removal_error: Exception | None = None

    def run(self, now: float = NOW, **kwargs: Any) -> BridgeRunResult:
        transport = httpx.MockTransport(self.handle)

        def client(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
            return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

        def plan(*args: Any, **kw: Any) -> list[WritebackOperation]:
            self.ops = reconcile_operations(*args, **kw)
            return self.ops

        with (
            patch("cloudalbumsync.cli.verify_system_photo_library"),
            patch("cloudalbumsync.cli.check_photos_automation_tcc"),
            patch(
                "cloudalbumsync.cli.refresh_photos_snapshot",
                return_value=(self.snapshot, True, True),
            ),
            patch("cloudalbumsync.cli.resolve_config_api_key", return_value="k"),
            patch("cloudalbumsync.cli.ImmichClient", side_effect=client),
            patch("cloudalbumsync.cli.reconcile_operations", side_effect=plan),
            patch(
                "cloudalbumsync.cli.apply_jxa_batches",
                side_effect=self.apply_error,
                return_value=(0, 0),
            ),
            patch(
                "cloudalbumsync.cli.run_photokit_removals",
                side_effect=self.removal_error,
                return_value=0,
            ),
        ):
            return _run_bridge_phase(self.cfg, now_ts=now, **kwargs)

    @property
    def removals(self) -> dict[str, tuple[str, ...]]:
        return {op.uuid: op.albums_to_remove for op in self.ops if op.albums_to_remove}

    @property
    def additions(self) -> dict[str, tuple[str, ...]]:
        return {op.uuid: op.albums_to_add for op in self.ops if op.albums_to_add}

    @property
    def state_path(self) -> Path:
        return self.cfg.state_dir / BRIDGE_STATE_FILE

    def saved(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.state_path.read_text(encoding="utf-8"))
        return data


@pytest.fixture
def server() -> FakeImmich:
    fake = FakeImmich()
    fake.put("alb1", TRIPS, ["as1", "as2"])
    fake.put("alb2", PETS, ["as2"])
    return fake


@pytest.fixture
def bridge(tmp_path: Path, server: FakeImmich) -> Bridge:
    return Bridge(_cfg(tmp_path.resolve()), server.handle)


def _written(bridge: Bridge, uid: str, *albums: str) -> None:
    """Record `albums` as written by the bridge and present in Photos."""
    ProvenanceLedger(bridge.cfg.state_dir).append_entries(
        [LedgerEntry(uid, f"h-{uid[:4]}", "confirmed_in_sqlite", 1.0, albums_added=albums)]
    )
    bridge.snapshot[uid] = PhotoSnapshotItem(uid, "x.heic", "2026-12-23", albums=albums)


# --------------------------------------------------------------------------- decision


def _state(last: float = NOW - HOUR, fingerprint: str = "fp") -> BridgeSyncState:
    return BridgeSyncState(
        last_full_sync_at=last, fingerprint=fingerprint, albums={}, asset_watermark=STAMP[0]
    )


@pytest.mark.parametrize(
    ("state", "interval", "force", "expected"),
    [
        (_state(), 24, False, "incremental"),
        (_state(NOW), 24, False, "incremental"),
        (_state(NOW - 24 * HOUR), 24, False, "incremental"),
        (_state(NOW - 24 * HOUR - 1), 24, False, "full"),
        (_state(NOW + 1), 24, False, "full"),
        (_state(fingerprint="other"), 24, False, "full"),
        (_state(), 24, True, "full"),
        (_state(NOW), 0, False, "full"),
        (None, 24, False, "full"),
        (replace(_state(), asset_watermark=None), 24, False, "full"),
    ],
)
def test_decide_sweep(
    state: BridgeSyncState | None, interval: int, force: bool, expected: str
) -> None:
    decided = decide_sweep(state, fingerprint="fp", interval_hours=interval, now=NOW, force=force)
    assert decided == expected


def test_fingerprint_covers_the_settings_that_shape_a_sweep(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    base = config_fingerprint(cfg)
    immich, photos = cfg.immich, cfg.photos
    changed = [
        replace(cfg, immich=replace(immich, url="https://other.example.invalid")),
        replace(cfg, immich=replace(immich, external_root="/other")),
        replace(cfg, photos=replace(photos, managed_album_prefixes=("Immich/", "X/"))),
        replace(cfg, photos=replace(photos, managed_keyword_prefixes=("x:",))),
        replace(cfg, photos=replace(photos, protected_albums=(TRIPS,))),
        replace(cfg, photos=replace(photos, conflict_policy="immich_wins")),
        replace(cfg, photos=replace(photos, nested_album_folders=True)),
    ]
    assert len({base, *map(config_fingerprint, changed)}) == len(changed) + 1
    assert config_fingerprint(replace(cfg, immich=replace(immich, page_size=5))) == base
    assert config_fingerprint(replace(cfg, forward_mirror=ForwardMirrorConfig())) == base
    assert BASE_URL not in base


@pytest.mark.parametrize(
    "changes",
    [
        {"updatedAt": None},
        {"updatedAt": ""},
        {"assetCount": None},
        {"assetCount": True},
        {"assetCount": -1},
        {"lastModifiedAssetTimestamp": 5},
    ],
)
def test_album_without_usable_change_fields_has_no_stamp(changes: dict[str, Any]) -> None:
    album = dict(zip(("updatedAt", "assetCount", "lastModifiedAssetTimestamp"), STAMP, strict=True))
    assert album_stamp(album) == STAMP
    assert album_stamp(album | changes) is None


def test_empty_album_has_a_stamp_without_last_modified_asset() -> None:
    assert album_stamp({"updatedAt": "t", "assetCount": 0}) == ("t", 0, None)


# --------------------------------------------------------------------------- saved state


def test_state_round_trip_is_owner_only(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve())
    albums = {"alb1": CachedAlbum(STAMP, ("as1", "as2")), "alb2": CachedAlbum(("t", 0, None), ())}
    state = BridgeSyncState(last_full_sync_at=NOW, fingerprint="fp", albums=albums)
    assert load_bridge_state(ledger) is None
    for saved in (state, replace(state, asset_watermark=STAMP[0])):
        save_bridge_state(ledger, saved)
        assert load_bridge_state(ledger) == saved
    assert stat.S_IMODE((ledger.state_dir / BRIDGE_STATE_FILE).stat().st_mode) == 0o600


GOOD_ALBUM = {
    "updated_at": "t",
    "asset_count": 1,
    "last_modified_asset_timestamp": None,
    "asset_ids": ["as1"],
}


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"version": None},
        {"last_full_sync_at": "yesterday"},
        {"last_full_sync_at": True},
        {"last_full_sync_at": float("nan")},
        {"last_full_sync_at": 10**400},
        {"fingerprint": None},
        {"asset_watermark": 5},
        {"asset_watermark": "yesterday"},
        {"asset_watermark": "2026-12-23T00:00:00"},
        {"albums": []},
        {"albums": {"alb1": []}},
        {"albums": {"alb1": GOOD_ALBUM | {"updated_at": None}}},
        {"albums": {"alb1": GOOD_ALBUM | {"asset_count": "1"}}},
        {"albums": {"alb1": GOOD_ALBUM | {"last_modified_asset_timestamp": 1}}},
        {"albums": {"alb1": GOOD_ALBUM | {"asset_ids": "as1"}}},
        {"albums": {"alb1": GOOD_ALBUM | {"asset_ids": [1]}}},
    ],
)
def test_malformed_or_other_version_state_is_unusable(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve())
    good = {
        "version": 1,
        "last_full_sync_at": NOW,
        "fingerprint": "fp",
        "albums": {"alb1": GOOD_ALBUM},
    }
    ledger.save_json_state(BRIDGE_STATE_FILE, good)
    assert load_bridge_state(ledger) is not None
    ledger.save_json_state(BRIDGE_STATE_FILE, good | changes)
    assert load_bridge_state(ledger) is None


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"\xff\xfe", b"[" * 200_000])
def test_unreadable_state_makes_the_next_run_full(bridge: Bridge, content: bytes) -> None:
    bridge.run()
    bridge.state_path.write_bytes(content)
    assert bridge.run(NOW + 60).sweep == "full"
    assert bridge.saved()["last_full_sync_at"] == NOW + 60


def test_symlinked_state_is_not_followed(bridge: Bridge, tmp_path: Path) -> None:
    bridge.run()
    target = tmp_path / "elsewhere.json"
    bridge.state_path.rename(target)
    before = target.read_bytes()
    bridge.state_path.symlink_to(target)
    assert bridge.run(NOW + 60).sweep == "full"
    assert target.read_bytes() == before


# --------------------------------------------------------------------------- cache use


def test_second_run_is_incremental_and_fetches_nothing(bridge: Bridge, server: FakeImmich) -> None:
    assert bridge.run().sweep == "full"
    first = bridge.additions
    assert server.fetched == ["alb1", "alb2"]
    server.fetched.clear()
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    assert server.fetched == []
    assert bridge.additions == first == {U1: (TRIPS,), U2: (PETS, TRIPS)}
    assert bridge.saved()["last_full_sync_at"] == NOW


@pytest.mark.parametrize(
    "changes",
    [
        {"updatedAt": "2026-12-24T00:00:00.000Z"},
        {"assetCount": 1},
        {"lastModifiedAssetTimestamp": "2026-12-02T00:00:00.000Z"},
        {"lastModifiedAssetTimestamp": None},
    ],
)
def test_incremental_tick_refetches_an_album_when_any_field_changes(
    bridge: Bridge, server: FakeImmich, changes: dict[str, Any]
) -> None:
    bridge.run()
    server.fetched.clear()
    server.put("alb1", TRIPS, ["as1"], **({"assetCount": 2} | changes))
    if server.albums["alb1"]["assetCount"] == 2:
        server.members["alb1"] = ["as1", "as3"]
    bridge.run(NOW + 60)
    assert server.fetched == ["alb1"]
    assert bridge.additions == {U1: (TRIPS,), U2: (PETS,)}
    server.fetched.clear()
    bridge.run(NOW + 120)
    assert server.fetched == []


def test_new_albums_are_fetched_and_delisted_ones_dropped(
    bridge: Bridge, server: FakeImmich
) -> None:
    bridge.run()
    server.fetched.clear()
    del server.albums["alb1"]
    server.put("alb3", "Immich/New", ["as1"])
    bridge.run(NOW + 60)
    assert server.fetched == ["alb3"]
    assert bridge.additions == {U1: ("Immich/New",), U2: (PETS,)}
    assert set(bridge.saved()["albums"]) == {"alb2", "alb3"}


def test_album_name_comes_from_the_list_response(bridge: Bridge, server: FakeImmich) -> None:
    bridge.run()
    server.fetched.clear()
    server.albums["alb2"]["albumName"] = "Immich/Cats"
    bridge.run(NOW + 60)
    assert server.fetched == []
    assert bridge.additions[U2] == ("Immich/Cats", TRIPS)
    assert "Immich/" not in bridge.state_path.read_text(encoding="utf-8")


def test_full_sweep_bypasses_the_cache(bridge: Bridge, server: FakeImmich) -> None:
    bridge.run()
    server.members["alb2"] = ["as1"]  # a change that none of the three fields shows
    bridge.run(NOW + 60)
    assert bridge.additions[U1] == (TRIPS,)
    server.fetched.clear()
    assert bridge.run(NOW + 120, full_reconcile=True).sweep == "full"
    assert server.fetched == ["alb1", "alb2"]
    assert bridge.additions[U1] == (PETS, TRIPS)
    assert bridge.saved()["last_full_sync_at"] == NOW + 120


@pytest.mark.parametrize("changes", [{"assetCount": 9}, {"updatedAt": None}])
def test_unverified_or_unstampable_albums_are_never_cached(
    bridge: Bridge, server: FakeImmich, changes: dict[str, Any]
) -> None:
    server.put("alb1", TRIPS, ["as1"], **changes)
    for now in (NOW, NOW + 60):
        server.fetched.clear()
        bridge.run(now)
        assert "alb1" in server.fetched
        # Unverified album (assetCount mismatch) prevents state save; unstampable but verified
        # album is OK to save (not in unverified set). Both cases never cache the problem album.
        if changes.get("assetCount") == 9:
            # Unverified: state not saved
            assert not bridge.state_path.exists()
        else:
            # Unstampable but verified: state saved with only alb2
            assert set(bridge.saved()["albums"]) == {"alb2"}


# --------------------------------------------------------------------------- removals


def test_removal_waits_for_the_next_full_sweep(bridge: Bridge, server: FakeImmich) -> None:
    _written(bridge, U1, TRIPS)
    bridge.run()
    server.put("alb1", TRIPS, ["as2"])
    assert bridge.run(NOW + 60).sweep == "incremental"
    assert bridge.removals == {}
    assert bridge.run(NOW + 25 * HOUR).sweep == "full"
    assert bridge.removals == {U1: (TRIPS,)}


def test_suppress_removals_keeps_the_other_changes(tmp_path: Path) -> None:
    bridge = Bridge(_cfg(tmp_path.resolve()), FakeImmich().handle)
    _written(bridge, U1, TRIPS)
    record = {"uuid": U1, "albums": [PETS], "remove_albums": [TRIPS], "keywords": ["immich:a"]}
    (op,) = reconcile_operations(
        [record],
        ledger=ProvenanceLedger(bridge.cfg.state_dir),
        snapshot=bridge.snapshot,
        suppress_removals=True,
    )
    assert (op.albums_to_add, op.albums_to_remove) == ((PETS,), ())
    assert op.keywords_to_add == ("immich:a",)
    assert not op.album_ids_to_remove


def test_user_deletions_are_recorded_on_incremental_ticks(bridge: Bridge) -> None:
    _written(bridge, U1, TRIPS)
    bridge.run()
    bridge.snapshot[U1] = replace(bridge.snapshot[U1], albums=())
    result = bridge.run(NOW + 60)
    assert (result.sweep, result.tombstones_added) == ("incremental", 1)
    assert U1 not in bridge.additions


def test_queue_mode_still_removes_and_never_touches_the_state(tmp_path: Path) -> None:
    bridge = Bridge(_cfg(tmp_path.resolve(), mode="jsonl_queue"), FakeImmich().handle)
    _written(bridge, U1, TRIPS, PETS)
    assert bridge.cfg.immich.queue_path is not None
    bridge.cfg.immich.queue_path.write_text(
        json.dumps({"uuid": U1, "albums": [TRIPS, PETS], "remove_albums": [TRIPS]}) + "\n",
        encoding="utf-8",
    )
    for kwargs in ({}, {}, {"full_reconcile": True}):
        assert bridge.run(**kwargs).sweep is None
        assert bridge.removals == {U1: (TRIPS,)}
    assert not bridge.state_path.exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_malformed_queue_records_are_counted_in_a_warning(tmp_path: Path, dry_run: bool) -> None:
    bridge = Bridge(_cfg(tmp_path.resolve(), mode="jsonl_queue"), FakeImmich().handle)
    _written(bridge, U1, TRIPS)
    assert bridge.cfg.immich.queue_path is not None
    records = [
        {"uuid": U1, "albums": TRIPS},
        {"uuid": U1, "add_keywords": True},
        {"uuid": U2, "add_albums": [PETS]},
    ]
    bridge.cfg.immich.queue_path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )
    result = bridge.run(dry_run=dry_run)
    assert (bridge.additions, bridge.removals) == ({U2: (PETS,)}, {})
    (warning,) = [text for text in result.warnings if "queue" in text]
    assert "Skipped 2 " in warning
    assert TRIPS not in warning
    assert U1 not in warning


# --------------------------------------------------------------------------- when state is saved


@pytest.mark.parametrize("failing", ["apply_error", "removal_error"])
def test_failed_full_sweep_is_due_again(bridge: Bridge, failing: str) -> None:
    bridge.run()
    before = bridge.state_path.read_bytes()
    setattr(bridge, failing, MetadataBridgeError("boom"))
    with pytest.raises(MetadataBridgeError):
        bridge.run(NOW + 25 * HOUR)
    assert bridge.state_path.read_bytes() == before
    setattr(bridge, failing, None)
    assert bridge.run(NOW + 25 * HOUR + 60).sweep == "full"


def test_failed_fetch_leaves_the_state_untouched(bridge: Bridge, server: FakeImmich) -> None:
    bridge.run()
    before = bridge.state_path.read_bytes()
    server.put("alb1", TRIPS, ["as1"])
    healthy = bridge.handle

    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if b"albumIds" in request.content else healthy(request)

    bridge.handle = failing
    with pytest.raises(ImmichApiError):
        bridge.run(NOW + 60)
    assert bridge.state_path.read_bytes() == before


def test_dry_run_reports_the_sweep_but_saves_nothing(bridge: Bridge, server: FakeImmich) -> None:
    assert bridge.run(dry_run=True).sweep == "full"
    assert not bridge.state_path.exists()
    bridge.run()
    before = bridge.state_path.read_bytes()
    server.put("alb1", TRIPS, ["as1"])
    assert bridge.run(NOW + 60, dry_run=True).sweep == "incremental"
    assert bridge.run(NOW + 60, dry_run=True, full_reconcile=True).sweep == "full"
    assert bridge.state_path.read_bytes() == before


def test_run_without_export_db_is_not_a_completed_sweep(bridge: Bridge) -> None:
    (bridge.cfg.state_dir / "export.db").unlink()
    assert bridge.run().sweep == "full"
    assert not bridge.state_path.exists()


def test_scan_that_matches_nothing_is_not_a_completed_sweep(bridge: Bridge) -> None:
    """Otherwise the canary would warn for a day after Immich finishes its first scan."""
    healthy = bridge.handle

    def unscanned(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search/metadata" and b"albumIds" not in request.content:
            return httpx.Response(200, json={"assets": {"items": []}})
        return healthy(request)

    bridge.handle = unscanned
    assert bridge.run().sweep == "full"
    assert not bridge.state_path.exists()
    bridge.handle = healthy
    assert bridge.run(NOW + 60).sweep == "full"
    assert bridge.saved()["last_full_sync_at"] == NOW + 60


def test_incremental_tick_keeps_the_canary_counts_of_the_full_sweep(bridge: Bridge) -> None:
    bridge.run()
    healthy = bridge.handle

    def shrunk(request: httpx.Request) -> httpx.Response:
        response = healthy(request)
        if request.url.path == "/api/search/metadata" and b"albumIds" not in request.content:
            items = response.json()["assets"]["items"][:1]
            return httpx.Response(200, json={"assets": {"items": items}})
        return response

    bridge.handle = shrunk
    counts = []
    for kwargs in ({}, {"full_reconcile": True}):
        bridge.run(NOW + 60, **kwargs)
        canary = load_immich_canary(bridge.cfg.state_dir)
        assert canary is not None
        counts.append((canary.live_count, canary.matched_count))
    assert counts == [(2, 2), (1, 1)]


# --------------------------------------------------------------------------- setting and flag


def _load(root: Path, body: str) -> AppConfig:
    path = root / "config.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    return load_config(path)


def test_interval_setting(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    starter = render_default_config()
    line = "  full_reconcile_interval_hours: 24\n"
    assert starter.count(line) == 1
    assert _load(root, starter.replace(line, "")).immich.full_reconcile_interval_hours == 24
    for good in (0, 24, 168):
        body = starter.replace(line, f"  full_reconcile_interval_hours: {good}\n")
        assert _load(root, body).immich.full_reconcile_interval_hours == good
    for bad in ("-1", "true", "null", "1.5", '"24"'):
        body = starter.replace(line, f"  full_reconcile_interval_hours: {bad}\n")
        with pytest.raises(ConfigError, match=r"immich\.full_reconcile_interval_hours"):
            _load(root, body)


def test_interval_zero_makes_every_run_full(bridge: Bridge) -> None:
    immich = replace(bridge.cfg.immich, full_reconcile_interval_hours=0)
    bridge.cfg = replace(bridge.cfg, immich=immich)
    assert [bridge.run(NOW).sweep, bridge.run(NOW).sweep] == ["full", "full"]


@pytest.mark.parametrize("flag", [[], ["--full-reconcile"]])
@pytest.mark.parametrize("command", ["bridge", "flush", "sync"])
def test_flag_reaches_the_bridge(
    tmp_path: Path, command: str, flag: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _cfg(tmp_path.resolve())
    with (
        patch("cloudalbumsync.cli.load_config", return_value=cfg),
        patch("cloudalbumsync.cli.check_osxphotos_cli"),
        patch("cloudalbumsync.cli.verify_photos_library_schema", return_value={"library_uuid": U1}),
        patch("cloudalbumsync.cli.refresh_photos_snapshot"),
        patch("cloudalbumsync.cli.run_spool_export") as spool,
        patch("cloudalbumsync.cli.run_transfer") as transfer,
        patch("cloudalbumsync.cli._run_bridge_phase") as phase,
    ):
        spool.return_value.quarantined_uuids = ()
        spool.return_value.to_dict.return_value = {}
        transfer.return_value.to_dict.return_value = {}
        phase.return_value = BridgeRunResult("ok", sweep="full")
        assert main([command, *flag]) == 0
    assert phase.call_args.kwargs["full_reconcile"] is bool(flag)
    assert '"sweep": "full"' in capsys.readouterr().out


@pytest.mark.parametrize("command", ["export", "transfer"])
def test_flag_is_rejected_where_no_bridge_runs(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        _build_parser().parse_args([command, "--full-reconcile"])
    assert "--full-reconcile" in capsys.readouterr().err


# --------------------------------------------------------------------------- benchmark


@pytest.mark.parametrize("spec", [PRIMARY, HELD_OUT], ids=lambda spec: spec.name)
def test_incremental_tick_makes_85_percent_fewer_requests_than_v0_1_0(
    tmp_path: Path, spec: LibrarySpec
) -> None:
    server = SyntheticImmichServer(spec, "3.x", (4, 0, 1))
    revisions = dict.fromkeys((spec.album_id(n) for n in range(spec.albums)), "r1")

    def handle(request: httpx.Request) -> httpx.Response:
        """The frozen server has no change fields, so add them to its album list."""
        response = server.handle(request)
        if request.url.path != "/api/albums":
            return response
        listed = [album | {"updatedAt": revisions[album["id"]]} for album in response.json()]
        return httpx.Response(200, json=listed)

    asset = next(a for a in map(spec.asset, range(spec.timeline_assets)) if a["libraryId"])
    cfg = _cfg(
        tmp_path.resolve(), rows={U1: asset["originalPath"].removeprefix(f"{EXTERNAL_ROOT}/")}
    )
    # The indexed file name embeds the asset number where the bridge expects the UUID prefix.
    uid = f"{asset['originalFileName'][-13:-5]}{U1[8:]}"
    with sqlite3.connect(cfg.state_dir / "export.db") as conn:
        conn.execute("UPDATE export_data SET uuid = ?", (uid,))
    conn.close()
    bridge = Bridge(cfg, handle)
    assert bridge.run().sweep == "full"
    server.requests.clear()
    for number in (3, 5):
        revisions[spec.album_id(number)] = "r2"

    result = bridge.run(NOW + HOUR)

    assert result.sweep == "incremental"
    baseline_file = f"immich_v0_1_0_baseline_{spec.name.replace('-', '_')}.json"
    baseline = json.loads((FIXTURES / baseline_file).read_text(encoding="utf-8"))
    total = sum(server.requests.values())
    assert result.immich_requests == total
    assert total <= 0.15 * baseline["total_requests"], dict(server.requests)
    assert server.requests[ALBUM_DETAIL] == 1
