"""Frozen v0.1.0 request-count baselines over the synthetic Immich libraries (#15)."""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudalbumsync.cli import _album_membership
from cloudalbumsync.immich import ImmichClient, iter_external_assets, strip_external_root
from cloudalbumsync.models import ImmichConfig
from tests.immich_benchmark import (
    ALBUM_DETAIL,
    BASE_URL,
    EXTERNAL_ROOT,
    HELD_OUT,
    PRIMARY,
    SEARCH,
    VERSION,
    AlbumShape,
    LibrarySpec,
    SyntheticImmichServer,
    replay_v0_1_0,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASELINES = {
    PRIMARY: FIXTURES / "immich_v0_1_0_baseline_primary.json",
    HELD_OUT: FIXTURES / "immich_v0_1_0_baseline_held_out.json",
}
SMALL = LibrarySpec(
    name="small", seed=7, library_assets=250, other_assets=50, albums=6, max_album_size=220
)


def _baseline(spec: LibrarySpec) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(BASELINES[spec].read_text(encoding="utf-8"))
    return data


@pytest.mark.parametrize("shape", ["2.x", "3.x"])
@pytest.mark.parametrize("spec", [PRIMARY, HELD_OUT], ids=lambda spec: spec.name)
def test_v0_1_0_replay_matches_committed_baseline(spec: LibrarySpec, shape: AlbumShape) -> None:
    baseline = _baseline(spec)
    measured = replay_v0_1_0(SyntheticImmichServer(spec, shape))
    assert measured == baseline["requests"]
    assert sum(measured.values()) == baseline["total_requests"]


@pytest.mark.parametrize(
    ("spec", "total"), [(PRIMARY, 1_502), (HELD_OUT, 1_375)], ids=["primary", "held-out"]
)
def test_baseline_describes_its_library_and_is_marked_frozen(spec: LibrarySpec, total: int) -> None:
    baseline = _baseline(spec)
    assert baseline["library"] == asdict(spec)
    assert baseline["role"] == spec.name
    assert baseline["total_requests"] == total
    assert "must not edit" in baseline["notice"]


def test_library_proportions() -> None:
    assert PRIMARY.library_assets >= 100_000
    assert PRIMARY.other_assets > 0 and HELD_OUT.other_assets > 0
    assert PRIMARY.albums >= 200
    assert HELD_OUT.seed != PRIMARY.seed
    assert HELD_OUT.library_assets < PRIMARY.library_assets
    assert HELD_OUT.albums > PRIMARY.albums


@pytest.mark.parametrize("spec", [PRIMARY, HELD_OUT, SMALL], ids=lambda spec: spec.name)
def test_timeline_holds_each_asset_once(spec: LibrarySpec) -> None:
    ids: set[str] = set()
    in_library = 0
    for index in range(spec.timeline_assets):
        asset = spec.asset(index)
        ids.add(asset["id"])
        external = asset["originalPath"].startswith(f"{EXTERNAL_ROOT}/")
        assert external == (asset["libraryId"] is not None)
        in_library += external
    assert len(ids) == spec.timeline_assets
    assert in_library == spec.library_assets


def test_both_album_shapes_serve_the_same_membership_to_the_real_client() -> None:
    results = []
    for shape in ("2.x", "3.x"):
        server = SyntheticImmichServer(SMALL, shape)
        with ImmichClient(BASE_URL, "tok_ok", transport=server.transport()) as client:
            membership, unverified = _album_membership(client)
            everything = ImmichConfig(external_root="/")
            assert len(list(iter_external_assets(client, everything))) == SMALL.timeline_assets
        assert unverified == frozenset()
        # 3.x+ detail has no `assets`, so the client stops asking for it after the first album.
        assert server.requests[ALBUM_DETAIL] == (SMALL.albums if shape == "2.x" else 1)
        results.append(membership)
    assert results[0] == results[1]
    assert sum(len(names) for names in results[0].values()) == sum(
        SMALL.album_size(number) for number in range(SMALL.albums)
    )


@pytest.mark.parametrize("version", [None, (2, 0, 0), (3, 2, 0), (4, 0, 1)], ids=str)
@pytest.mark.parametrize("spec", [PRIMARY, HELD_OUT], ids=lambda spec: spec.name)
def test_full_scan_requests_one_page_per_thousand_external_assets(
    spec: LibrarySpec, version: tuple[int, int, int] | None
) -> None:
    server = SyntheticImmichServer(spec, "3.x", version)
    settings = ImmichConfig(external_root=EXTERNAL_ROOT)
    with ImmichClient(BASE_URL, "tok_ok", transport=server.transport()) as client:
        paths = [asset["originalPath"] for asset in iter_external_assets(client, settings)]
    assert len(set(paths)) == len(paths) == spec.library_assets
    assert all(strip_external_root(path, EXTERNAL_ROOT) for path in paths)
    assert server.requests[SEARCH] <= math.ceil(spec.library_assets / 1000)
    assert server.requests[VERSION] == 1


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/api/albums/unknown", None, 404),
        ("GET", f"/api/albums/{SMALL.album_id(SMALL.albums)}", None, 404),
        ("GET", "/api/assets", None, 404),
        ("POST", "/api/search/metadata", {"page": 1, "size": 1001}, 400),
        ("POST", "/api/search/metadata", {"page": 1, "size": 100, "isFavorite": True}, 400),
        ("POST", "/api/search/metadata", {"albumIds": ["unknown"]}, 400),
        ("POST", "/api/search/metadata", {"originalPath": "/elsewhere"}, 400),
        ("POST", "/api/search/metadata", {"filter": {"trashedAt": {"eq": None}}}, 400),
    ],
)
def test_server_rejects_requests_it_does_not_model(
    method: str, path: str, body: dict[str, Any] | None, status: int
) -> None:
    server = SyntheticImmichServer(SMALL, "3.x")
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        assert client.request(method, path, json=body).status_code == status


@pytest.mark.parametrize(
    "body",
    [
        {"filter": {"trashedAt": {"eq": None}}, "page": 1},
        {"cursor": "at-0", "originalPath": EXTERNAL_ROOT},
        {"filter": {}},
        {"filter": {"trashedAt": {"eq": None}, "albumIds": {"any": ["unknown"]}}},
    ],
)
def test_structured_server_rejects_mixed_or_unmodelled_bodies(body: dict[str, Any]) -> None:
    server = SyntheticImmichServer(SMALL, "3.x", (4, 0, 1))
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        assert client.post("/api/search/metadata", json=body).status_code == 400


IN_ROOT = {"isOffline": {"eq": True}, "originalPath": {"startsWith": "/ext/"}}


@pytest.mark.parametrize(
    ("version", "body", "found"),
    [
        (None, {"isOffline": True}, "abc"),
        (None, {"isOffline": True, "page": 1, "size": 2}, "ab"),
        (None, {"isOffline": True, "page": 1, "size": 1000, "originalPath": "/ext/"}, "bc"),
        (None, {"isOffline": True, "page": 1, "size": 1, "originalPath": "/ext/"}, "b"),
        ((4, 0, 1), {"filter": {"isOffline": {"eq": True}}, "size": 1000}, "abc"),
        ((4, 0, 1), {"filter": IN_ROOT, "size": 1000}, "bc"),
        ((4, 0, 1), {"filter": IN_ROOT, "size": 1}, "b"),
    ],
)
def test_offline_search_applies_the_path_and_size(
    version: tuple[int, int, int] | None, body: dict[str, Any], found: str
) -> None:
    offline = ("/other/a", "/ext/b", "/ext/c")
    server = SyntheticImmichServer(SMALL, "3.x", version, offline=offline)
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        response = client.post("/api/search/metadata", json=body)
    items = response.raise_for_status().json()["assets"]["items"]
    assert "".join(item["originalPath"][-1] for item in items) == found


@pytest.mark.parametrize(
    "body",
    [
        {"isOffline": True, "page": 2, "size": 5},
        {"filter": IN_ROOT | {"trashedAt": {"eq": None}}, "size": 5},  # hides the trash
        {"filter": IN_ROOT | {"originalPath": {"eq": "/ext/"}}, "size": 5},
        {"filter": IN_ROOT, "size": 5, "originalPath": "/ext/"},
    ],
)
def test_offline_search_rejects_what_it_does_not_model(body: dict[str, Any]) -> None:
    server = SyntheticImmichServer(SMALL, "3.x", (4, 0, 1), offline=("/ext/b",))
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        assert client.post("/api/search/metadata", json=body).status_code == 400
