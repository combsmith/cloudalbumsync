"""Album membership on Immich 2.x vs 3.x+ payloads and fail-closed removal planning (#14)."""

from __future__ import annotations

import itertools
import json
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cloudalbumsync.cli import _album_membership, _fetch_bridge_records, _run_bridge_phase
from cloudalbumsync.exceptions import ImmichApiError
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

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
BASE_URL = "https://immich.example.invalid"

Handler = Callable[[httpx.Request], httpx.Response]


def _asset(asset_id: str, name: str) -> dict[str, Any]:
    return {"id": asset_id, "originalPath": f"/ext/2026/{name}", "updatedAt": "2026-12-23"}


A1 = _asset("as1", "a_11111111.heic")
A2 = _asset("as2", "b_22222222.heic")


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


def _cfg(root: Path) -> AppConfig:
    state = root / "state"
    spool = root / "spool"
    state.mkdir(parents=True, exist_ok=True)
    spool.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(state / "export.db")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.executemany(
        "INSERT INTO export_data VALUES (?, ?)",
        [
            (U1, str(spool / "2026/a_11111111.heic")),
            (U2, str(spool / "2026/b_22222222.heic")),
        ],
    )
    conn.commit()
    conn.close()
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="immich_api", url=BASE_URL, external_root="/ext"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def _v3_server(
    albums: list[dict[str, Any]],
    members: dict[str, list[dict[str, Any]]],
    *,
    page_size: int | None = None,
    calls: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> Handler:
    """Immich 3.x/4.x: album detail has no `assets`; membership comes from search `albumIds`."""
    library = [A1, A2]

    def handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, Any] = json.loads(request.content) if request.content else {}
        if calls is not None:
            calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/api/albums":
            return httpx.Response(200, json=albums)
        if path.startswith("/api/albums/"):
            album_id = path.rsplit("/", 1)[-1]
            detail = next(a for a in albums if a["id"] == album_id)
            return httpx.Response(200, json=dict(detail))
        if path == "/api/search/metadata":
            album_ids = body.get("albumIds")
            pool = library
            if album_ids:
                pool = [a for aid in album_ids for a in members.get(aid, [])]
            size = page_size or int(body.get("size", 100))
            page = int(body.get("page", 1))
            chunk = pool[(page - 1) * size : page * size]
            next_page = str(page + 1) if page * size < len(pool) else None
            return httpx.Response(
                200, json={"assets": {"items": chunk, "count": len(chunk), "nextPage": next_page}}
            )
        return httpx.Response(404)

    return handler


def _patch_client(handler: Handler) -> Any:
    def factory(url: str, key: str, *, timeout_seconds: float = 30.0) -> ImmichClient:
        return ImmichClient(
            url, key, timeout_seconds=timeout_seconds, transport=httpx.MockTransport(handler)
        )

    return patch("cloudalbumsync.cli.ImmichClient", side_effect=factory)


def _fetch(cfg: AppConfig, handler: Handler) -> tuple[list[dict[str, object]], frozenset[str]]:
    with (
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value="tok_ok"),
        _patch_client(handler),
    ):
        return _fetch_bridge_records(cfg)


def _ledger_with_writes(cfg: AppConfig, writes: dict[str, tuple[str, ...]]) -> ProvenanceLedger:
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=uid,
                op_hash=f"h-{uid[:4]}",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=albums,
                album_ids={a: f"ID-{a}" for a in albums},
            )
            for uid, albums in writes.items()
        ]
    )
    return ledger


def _snapshot(albums_by_uuid: dict[str, tuple[str, ...]]) -> dict[str, PhotoSnapshotItem]:
    return {
        uid: PhotoSnapshotItem(
            uuid=uid, original_filename="x.heic", date="2026-12-23", albums=albums
        )
        for uid, albums in albums_by_uuid.items()
    }


def _removals(ops: list[Any]) -> dict[str, tuple[str, ...]]:
    return {op.uuid: op.albums_to_remove for op in ops if op.albums_to_remove}


def test_v3_album_still_holding_asset_plans_no_removal(tmp_path: Path) -> None:
    """AC #3 regression: 3.x album detail without `assets` must not plan removals."""
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips", "assetCount": 1}]
    records, unverified = _fetch(cfg, _v3_server(albums, {"alb1": [A1]}))
    assert unverified == frozenset()
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips",)})
    ops = reconcile_operations(
        records,
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips",), U2: ()}),
        unverified_albums=unverified,
    )
    assert _removals(ops) == {}
    assert next(r for r in records if r["uuid"] == U1)["albums"] == ["Immich/Trips"]


def test_v3_membership_follows_next_page_and_skips_detail_get(tmp_path: Path) -> None:
    """AC #1: search `albumIds` paged until `nextPage` is null; GET skipped after first miss."""
    albums = [
        {"id": "alb1", "albumName": "Immich/Trips", "assetCount": 2},
        {"id": "alb2", "albumName": "Immich/Pets", "assetCount": 1},
    ]
    calls: list[tuple[str, str, dict[str, Any]]] = []
    handler = _v3_server(albums, {"alb1": [A1, A2], "alb2": [A2]}, page_size=1, calls=calls)
    with ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client:
        membership, unverified = _album_membership(client)
    assert membership == {"as1": {"Immich/Trips"}, "as2": {"Immich/Trips", "Immich/Pets"}}
    assert unverified == frozenset()
    detail_gets = [p for m, p, _ in calls if m == "GET" and p.startswith("/api/albums/")]
    assert detail_gets == ["/api/albums/alb1"]
    searches = [b for _, p, b in calls if p == "/api/search/metadata"]
    assert [(b["albumIds"], b["page"]) for b in searches] == [
        (["alb1"], 1),
        (["alb1"], 2),
        (["alb2"], 1),
    ]


def test_v2_payload_membership_unchanged_including_explicit_empty() -> None:
    """AC #2: an `assets` key (even `[]`) is authoritative; no search fallback."""
    client = MagicMock()
    client.list_albums.return_value = [
        {"id": "a1", "albumName": "Immich/Trips", "assetCount": 1},
        {"id": "a2", "albumName": "Immich/Empty", "assetCount": 3},
        {"id": "", "albumName": "Immich/NoId"},
    ]
    client.get_album.side_effect = lambda aid: {
        "a1": {"assets": [{"id": "as1"}]},
        "a2": {"assets": [], "assetCount": 3},
    }[aid]
    membership, unverified = _album_membership(client)
    assert membership == {"as1": {"Immich/Trips"}}
    assert unverified == frozenset()
    client.search_album_assets.assert_not_called()


def test_empty_search_with_positive_asset_count_fails_closed(tmp_path: Path) -> None:
    """AC #4: unverified album name blocks removals; other albums still reconcile."""
    cfg = _cfg(tmp_path.resolve())
    albums = [
        {"id": "alb1", "albumName": "Immich/Trips", "assetCount": 5},
        {"id": "alb1b", "albumName": "Immich/Trips", "assetCount": 0},
        {"id": "alb2", "albumName": "Immich/Pets", "assetCount": 0},
    ]
    records, unverified = _fetch(cfg, _v3_server(albums, {}))
    assert unverified == frozenset({"Immich/Trips"})
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips",), U2: ("Immich/Pets",)})
    ops = reconcile_operations(
        records,
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips",), U2: ("Immich/Pets",)}),
        unverified_albums=unverified,
    )
    assert _removals(ops) == {U2: ("Immich/Pets",)}


def test_unverified_album_blocks_requested_queue_removals(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips", "Immich/Pets")})
    ops = reconcile_operations(
        [{"uuid": U1, "albums": [], "remove_albums": ["Immich/Trips"]}],
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips", "Immich/Pets")}),
        unverified_albums={"Immich/Trips"},
    )
    assert _removals(ops) == {U1: ("Immich/Pets",)}


def test_genuinely_emptied_album_still_yields_removals(tmp_path: Path) -> None:
    """AC #6: `assetCount` 0 with empty search is a real answer."""
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips", "assetCount": 0}]
    records, unverified = _fetch(cfg, _v3_server(albums, {}))
    assert unverified == frozenset()
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips",)})
    ops = reconcile_operations(
        records,
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips",)}),
        unverified_albums=unverified,
    )
    assert _removals(ops) == {U1: ("Immich/Trips",)}


def test_membership_error_raises_before_writeback(tmp_path: Path) -> None:
    """AC #5: a membership request failing after retries aborts the run before write-back."""
    cfg = _cfg(tmp_path.resolve())
    inner = _v3_server([{"id": "alb1", "albumName": "Immich/Trips", "assetCount": 1}], {})

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if request.url.path == "/api/search/metadata" and body.get("albumIds"):
            return httpx.Response(503)
        return inner(request)

    with (
        patch("cloudalbumsync.cli.verify_system_photo_library", return_value=None),
        patch("cloudalbumsync.cli.check_photos_automation_tcc", return_value=None),
        patch("cloudalbumsync.cli.refresh_photos_snapshot", return_value=({}, True, True)),
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value="tok_ok"),
        patch("cloudalbumsync.cli.apply_jxa_batches") as jxa,
        patch("cloudalbumsync.cli.run_photokit_removals") as photokit,
        _patch_client(handler),
        pytest.raises(ImmichApiError),
    ):
        _run_bridge_phase(cfg)
    jxa.assert_not_called()
    photokit.assert_not_called()


def test_run_bridge_phase_warns_about_unverified_albums(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips\x1b[31m", "assetCount": 2}]
    with (
        patch("cloudalbumsync.cli.verify_system_photo_library", return_value=None),
        patch("cloudalbumsync.cli.check_photos_automation_tcc", return_value=None),
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value="tok_ok"),
        _patch_client(_v3_server(albums, {})),
    ):
        result = _run_bridge_phase(cfg, dry_run=True)
    assert result.status == "dry_run"
    warning = next(w for w in result.warnings if "unverified" in w)
    assert "Immich/Trips" in warning and "\x1b" not in warning


@pytest.mark.parametrize(
    "next_page",
    ["abc", "1", 0, {"page": 2}],
)
def test_search_album_assets_rejects_bad_next_page(next_page: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assets": {"items": [A1], "nextPage": next_page}})

    with (
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ImmichApiError),
    ):
        client.search_album_assets("alb1")


def test_search_album_assets_rejects_malformed_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assets": []})

    with (
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ImmichApiError),
    ):
        client.search_album_assets("alb1")


def test_missing_asset_count_with_empty_search_fails_closed(tmp_path: Path) -> None:
    """AC #7: missing assetCount with empty search is unverified (fail closed)."""
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips"}]
    records, unverified = _fetch(cfg, _v3_server(albums, {}))
    assert unverified == frozenset({"Immich/Trips"})
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips",)})
    ops = reconcile_operations(
        records,
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips",)}),
        unverified_albums=unverified,
    )
    assert _removals(ops) == {}


def test_non_integer_asset_count_with_empty_search_fails_closed(tmp_path: Path) -> None:
    """AC #8: non-integer assetCount with empty search is unverified (fail closed)."""
    cfg = _cfg(tmp_path.resolve())
    albums: list[dict[str, Any]] = [
        {"id": "alb1", "albumName": "Immich/Trips", "assetCount": "5"},
        {"id": "alb2", "albumName": "Immich/Pets", "assetCount": None},
    ]
    _records, unverified = _fetch(cfg, _v3_server(albums, {}))
    assert unverified == frozenset({"Immich/Trips", "Immich/Pets"})


def test_partial_search_result_fails_closed(tmp_path: Path) -> None:
    """AC #9: search returning fewer assets than assetCount is unverified."""
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips", "assetCount": 5}]
    records, unverified = _fetch(cfg, _v3_server(albums, {"alb1": [A1]}))
    assert unverified == frozenset({"Immich/Trips"})
    ledger = _ledger_with_writes(cfg, {U1: ("Immich/Trips",), U2: ("Immich/Trips",)})
    ops = reconcile_operations(
        records,
        ledger=ledger,
        snapshot=_snapshot({U1: ("Immich/Trips",), U2: ("Immich/Trips",)}),
        unverified_albums=unverified,
    )
    assert _removals(ops) == {}


def test_invalid_or_negative_count_with_nonempty_search_fails_closed(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    albums: list[dict[str, Any]] = [
        {"id": "alb1", "albumName": "Immich/Trips", "assetCount": "2"},
        {"id": "alb2", "albumName": "Immich/Pets", "assetCount": -1},
    ]
    _records, unverified = _fetch(cfg, _v3_server(albums, {"alb1": [A1], "alb2": [A2]}))
    assert unverified == frozenset({"Immich/Trips", "Immich/Pets"})


def test_duplicate_search_rows_do_not_satisfy_count(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    albums = [{"id": "alb1", "albumName": "Immich/Trips", "assetCount": 2}]
    _records, unverified = _fetch(cfg, _v3_server(albums, {"alb1": [A1, A1]}))
    assert unverified == frozenset({"Immich/Trips"})


@pytest.mark.parametrize("bad_item", [{}, None, {"id": ""}, {"id": 5}])
def test_search_album_assets_rejects_unusable_items(bad_item: object) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"assets": {"items": [A1, bad_item], "nextPage": None}})

    with (
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ImmichApiError),
    ):
        client.search_album_assets("alb1")


def test_search_album_assets_stops_at_page_cap() -> None:
    """A proxy whose cursor always advances must not page forever."""
    cursor = itertools.count(2)
    requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/server/version":
            return httpx.Response(404)
        requests.append(int(json.loads(request.content)["page"]))
        if len(requests) > 10:
            raise AssertionError("paging was not bounded")
        return httpx.Response(200, json={"assets": {"items": [A1], "nextPage": next(cursor)}})

    with (
        patch("cloudalbumsync.immich.MAX_ALBUM_SEARCH_PAGES", 3),
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ImmichApiError, match="3 pages"),
    ):
        client.search_album_assets("alb1")
    assert requests == [1, 2, 3]


def test_search_album_assets_allows_exactly_the_page_cap() -> None:
    handler = _v3_server([], {"alb1": [A1, A2]}, page_size=1)
    with (
        patch("cloudalbumsync.immich.MAX_ALBUM_SEARCH_PAGES", 2),
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
    ):
        assert [a["id"] for a in client.search_album_assets("alb1")] == ["as1", "as2"]


NFC_ALBUM = unicodedata.normalize("NFC", "Immich/Caf\u00e9")
NFD_ALBUM = unicodedata.normalize("NFD", NFC_ALBUM)
SPELLINGS = [(NFC_ALBUM, NFD_ALBUM), (NFD_ALBUM, NFC_ALBUM)]


@pytest.mark.parametrize(("written", "other"), SPELLINGS)
def test_unverified_album_blocks_removal_in_any_spelling(
    tmp_path: Path, written: str, other: str
) -> None:
    ledger = _ledger_with_writes(_cfg(tmp_path.resolve()), {U1: (written,)})
    ops = reconcile_operations(
        [{"uuid": U1, "albums": []}],
        ledger=ledger,
        snapshot=_snapshot({U1: (written,)}),
        unverified_albums={other},
    )
    assert ops == []


@pytest.mark.parametrize(("desired", "in_photos"), SPELLINGS)
def test_album_present_in_other_spelling_is_not_replanned(
    tmp_path: Path, desired: str, in_photos: str
) -> None:
    ledger = _ledger_with_writes(_cfg(tmp_path.resolve()), {})
    ops = reconcile_operations(
        [{"uuid": U1, "albums": [desired]}], ledger=ledger, snapshot=_snapshot({U1: (in_photos,)})
    )
    assert ops == []


@pytest.mark.parametrize(("written", "in_photos"), SPELLINGS)
@pytest.mark.parametrize("requested", [[], [NFC_ALBUM], [NFD_ALBUM]])
def test_removal_planned_when_photos_uses_other_spelling(
    tmp_path: Path, written: str, in_photos: str, requested: list[str]
) -> None:
    """The planned name keeps the ledger spelling, which the provenance check needs."""
    ledger = _ledger_with_writes(_cfg(tmp_path.resolve()), {U1: (written,)})
    ops = reconcile_operations(
        [{"uuid": U1, "albums": [], "remove_albums": requested}],
        ledger=ledger,
        snapshot=_snapshot({U1: (in_photos,)}),
    )
    assert _removals(ops) == {U1: (written,)}
    assert ops[0].album_ids_to_remove == {written: f"ID-{written}"}
    assert ledger.can_remove_album(U1, ops[0].albums_to_remove[0])


@pytest.mark.parametrize(("written", "desired"), SPELLINGS)
@pytest.mark.parametrize("in_photos", [NFC_ALBUM, NFD_ALBUM])
def test_still_desired_album_is_not_removed_in_any_spelling(
    tmp_path: Path, written: str, desired: str, in_photos: str
) -> None:
    ledger = _ledger_with_writes(_cfg(tmp_path.resolve()), {U1: (written,)})
    ops = reconcile_operations(
        [{"uuid": U1, "albums": [desired]}], ledger=ledger, snapshot=_snapshot({U1: (in_photos,)})
    )
    assert ops == []
