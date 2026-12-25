"""Frozen v0.1.0 request-count baselines over the synthetic Immich libraries (#15)."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudalbumsync.cli import _album_membership, _iter_external_assets
from cloudalbumsync.immich import ImmichClient
from tests.immich_benchmark import (
    ALBUM_DETAIL,
    BASE_URL,
    EXTERNAL_ROOT,
    HELD_OUT,
    PRIMARY,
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
            assert len(list(_iter_external_assets(client))) == SMALL.timeline_assets
        assert unverified == frozenset()
        # 3.x+ detail has no `assets`, so the client stops asking for it after the first album.
        assert server.requests[ALBUM_DETAIL] == (SMALL.albums if shape == "2.x" else 1)
        results.append(membership)
    assert results[0] == results[1]
    assert sum(len(names) for names in results[0].values()) == sum(
        SMALL.album_size(number) for number in range(SMALL.albums)
    )


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/api/albums/unknown", None, 404),
        ("GET", f"/api/albums/{SMALL.album_id(SMALL.albums)}", None, 404),
        ("GET", "/api/assets", None, 404),
        ("POST", "/api/search/metadata", {"page": 1, "size": 1001}, 400),
        ("POST", "/api/search/metadata", {"page": 1, "size": 100, "isFavorite": True}, 400),
        ("POST", "/api/search/metadata", {"albumIds": ["unknown"]}, 400),
    ],
)
def test_server_rejects_requests_it_does_not_model(
    method: str, path: str, body: dict[str, Any] | None, status: int
) -> None:
    server = SyntheticImmichServer(SMALL, "3.x")
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        assert client.request(method, path, json=body).status_code == status
