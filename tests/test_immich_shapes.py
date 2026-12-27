"""`cas` gives the same results on every Immich shape of the corpus and a derived next major (#226).

The shapes come from the files in `fixtures/immich_api/`, so a new file is tested without a change
here.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any
from unittest.mock import PropertyMock, patch

import httpx
import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import ImmichClient, load_immich_canary
from cloudalbumsync.immich_contract import STRUCTURED_SEARCH_VERSION
from scripts.immich_api_fixture import FIXTURE_DIR, content_digest, write_fixture
from tests.immich_api_corpus import FIXTURE_PATHS, load_fixture
from tests.immich_benchmark import BASE_URL, EXTERNAL_ROOT, LibrarySpec, SyntheticImmichServer
from tests.immich_shapes import ImmichShape, derive_next_major, load_shapes
from tests.test_bridge_state import HOUR, NOW, Bridge, _cfg, _written
from tests.test_immich_account import EMAIL, _config, _doctor, _Server
from tests.test_plan_people import ARCHIVED, NFC_NAME, PHOTOS, _write_snapshot
from tests.test_plan_stacks import _immich, _no_side_effects, _uuid, _write_export_db

SEARCH_PATH = "/api/search/metadata"
SHAPES = load_shapes()
NEWEST, NEXT_MAJOR = SHAPES[-2:]
# For tests that name fields of one release, so that a newer corpus file does not change them.
V4 = next(shape for shape in SHAPES if shape.label == "4.0.1")
AFTER_V4 = derive_next_major(V4)
OLD_ALBUM = "Immich/Old"
OFFLINE = (f"{EXTERNAL_ROOT}/2026/gone1.heic", f"{EXTERNAL_ROOT}/2026/gone2.heic", "/data/x.heic")
USER = {"id": "11111111-2222-4333-8444-555555555555", "name": "", "email": EMAIL}
PEOPLE = ("ada example", "Ada Example", "", NFC_NAME, "Dov Server")

every_shape = pytest.mark.parametrize("shape", SHAPES, ids=lambda shape: shape.label)


class PhotoFiles(LibrarySpec):
    """A library where assets 1, 11, ... are edited copies and 3, 13, ... RAW files of the
    photo before them."""

    def asset(self, index: int) -> dict[str, Any]:
        asset = super().asset(index)
        number = self.number(index)
        suffix = {1: "_edited.jpeg", 3: ".dng"}.get(number % 10)
        if suffix is None:
            return asset
        photo = number - 1
        name = f"IMG_{photo:06d}_{photo:08X}{suffix}"
        folder = asset["originalPath"].rpartition("/")[0]
        return asset | {"originalPath": f"{folder}/{name}", "originalFileName": name}

    def number(self, index: int) -> int:
        return int(super().asset(index)["id"][-12:], 16)

    def uuid(self, index: int) -> str:
        number = self.number(index)
        return _photo_uuid(number - (number % 10 in (1, 3)))


LIBRARY = PhotoFiles(
    name="shapes", seed=226, library_assets=300, other_assets=50, albums=5, max_album_size=120
)


def _photo_uuid(number: int) -> str:
    return f"{number:08X}-1111-4111-8111-111111111111"


@cache
def _indexes() -> dict[int, int]:
    """Timeline index of each external asset, by its number."""
    numbers = {LIBRARY.number(index): index for index in range(LIBRARY.timeline_assets)}
    return {n: index for n, index in sorted(numbers.items()) if n < LIBRARY.library_assets}


def _export_rows() -> list[tuple[str, str]]:
    root = f"{EXTERNAL_ROOT}/"
    return [
        (LIBRARY.uuid(index), LIBRARY.asset(index)["originalPath"].removeprefix(root))
        for index in _indexes().values()
    ]


def _server(shape: ImmichShape) -> SyntheticImmichServer:
    people = [{"id": f"person-{n}", "name": name} for n, name in enumerate(PEOPLE)]
    return SyntheticImmichServer(
        LIBRARY, "3.x", shape=shape, offline=OFFLINE, account=USER, people=people
    )


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


# --------------------------------------------------------------------------- bridge (AC 3)


@dataclass(frozen=True)
class Tick:
    """What one bridge run planned, and what the mount canary recorded."""

    sweep: str | None
    operations: list[dict[str, Any]]
    additions: dict[str, tuple[str, ...]]
    removals: dict[str, tuple[str, ...]]
    offline_count: int | None


def _bridge(root: Path, server: SyntheticImmichServer) -> Bridge:
    """A bridge that once wrote an album which photo 4 is no longer in."""
    cfg = _cfg(root)
    (cfg.state_dir / "export.db").unlink()
    _write_export_db(cfg.state_dir, _export_rows())
    # Small pages, so that every kind of search needs the token of the next page.
    bridge = Bridge(replace(cfg, immich=replace(cfg.immich, page_size=50)), server.handle)
    _written(bridge, _photo_uuid(4), OLD_ALBUM)
    return bridge


def _tick(bridge: Bridge, now: float) -> Tick:
    result = bridge.run(now)
    assert not [text for text in result.warnings if "unverified" in text]
    canary = load_immich_canary(bridge.cfg.state_dir)
    assert canary is not None and canary.live_count == LIBRARY.library_assets
    operations = [op.to_dict() for op in bridge.ops]
    return Tick(result.sweep, operations, bridge.additions, bridge.removals, canary.offline_count)


def _two_ticks(root: Path, shape: ImmichShape) -> tuple[Tick, Tick]:
    """A full sweep, then an incremental run after two edits and two additions to an album."""
    server = _server(shape)
    # Newer than the rest of the library by more than the overlap, so that the second run is small.
    # Assets 50, 100 and 150 are favorites, but count as such only once newer than the edited copy.
    server.edited[_indexes()[150]] = "2026-12-24T00:00:00.000Z"
    bridge = _bridge(root, server)
    full = _tick(bridge, NOW)
    server.edited |= {_indexes()[n]: "2026-12-25T00:00:00.000Z" for n in (50, 100)}
    server.grown[0] = 2
    incremental = _tick(bridge, NOW + HOUR)
    assert server.rejected == []
    return full, incremental


@pytest.fixture(scope="module")
def reference(tmp_path_factory: pytest.TempPathFactory) -> tuple[Tick, Tick]:
    """The result on the oldest shape, which every other shape must repeat."""
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        return _two_ticks(tmp_path_factory.mktemp("reference").resolve(), SHAPES[0])


def _albums_of(grown: int = 0) -> dict[str, set[str]]:
    """Album names of each photo, read from the library and not through the client."""
    found: dict[str, set[str]] = {}
    external = set(_indexes().values())
    for number in range(LIBRARY.albums):
        size = LIBRARY.album_size(number) + (grown if number == 0 else 0)
        for position in range(size):
            index = LIBRARY.album_asset_index(number, position)
            if index in external:
                name = LIBRARY.album(number)["albumName"]
                found.setdefault(LIBRARY.uuid(index), set()).add(name)
    return found


@every_shape
def test_every_shape_plans_the_same_operations(
    tmp_path: Path, shape: ImmichShape, reference: tuple[Tick, Tick]
) -> None:
    assert _two_ticks(tmp_path.resolve(), shape) == reference


def test_reference_covers_additions_removals_favorites_and_offline_assets(
    reference: tuple[Tick, Tick],
) -> None:
    full, incremental = reference
    assert (full.sweep, incremental.sweep) == ("full", "incremental")
    assert {uid: set(names) for uid, names in full.additions.items()} == _albums_of()
    assert full.removals == {_photo_uuid(4): (OLD_ALBUM,)}
    assert [op["uuid"] for op in full.operations if op["favorite"]] == [_photo_uuid(150)]
    assert all(op["keywords_to_add"] == ["immich:Lake"] for op in full.operations)
    assert (full.offline_count, incremental.offline_count) == (2, 2)

    grown = _albums_of(grown=2)
    joined = {uid for uid, names in grown.items() if names != _albums_of().get(uid)}
    edited = {_photo_uuid(n) for n in (50, 100)}
    assert joined and joined | edited <= {op["uuid"] for op in incremental.operations}
    assert all(set(names) <= grown[uid] for uid, names in incremental.additions.items())
    favorites = {op["uuid"] for op in incremental.operations if op["favorite"]}
    assert favorites == edited | {_photo_uuid(150)}  # 150 is still inside the overlap
    assert len(incremental.operations) < len(full.operations) / 10
    assert incremental.removals == {}


# --------------------------------------------------------------------------- commands (AC 4)


def _command_config(root: Path, rows: list[tuple[str, str]]) -> tuple[Path, Path]:
    """Return a config file and its state folder with an `export.db`."""
    config = _config(root)
    state = root.resolve() / config.stem / "state"
    state.mkdir(parents=True)
    _write_export_db(state, rows)
    return config, state


def _bridge_command(config: Path, server: SyntheticImmichServer, flag: str) -> int:
    with _immich(server.handle), _no_side_effects():
        return main(["--config", str(config), "bridge", flag])


@every_shape
def test_plan_stacks(
    tmp_path: Path, shape: ImmichShape, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _state = _command_config(tmp_path, _export_rows())
    server = _server(shape)
    server.stacked = {_indexes()[2], _indexes()[3]}
    status = _bridge_command(config, server, "--plan-stacks")
    out, err = capsys.readouterr()
    assert server.rejected == []
    if shape.version < STRUCTURED_SEARCH_VERSION:
        assert (status, out) == (1, "")
        assert "--plan-stacks needs an Immich server that can filter out stacked assets" in err
        return
    assert status == 0
    # 30 photos with an edited copy, of which 6 are favorites in one file only, and 30 with RAW.
    assert json.loads(out)["stack_plan"] == {
        "matched_assets": 300,
        "distinct_photos": 240,
        "multi_asset_photos": 60,
        "stacks_to_create": {
            "edited_original": 24,
            "raw_jpeg": 29,
            "edited_raw_jpeg": 0,
            "other": 0,
        },
        "extra_timeline_items": 53,
        "skipped_photos": {"already_stacked": 1, "mixed_owner": 0, "mixed_favorite": 6},
        "immich_requests": 3,
        "sandbox": False,
        "warnings": [],
    }


@every_shape
def test_plan_people_with_an_unnamed_person(
    tmp_path: Path, shape: ImmichShape, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state = _command_config(
        tmp_path, [(_uuid(n), f"2026/IMG_{n:08d}.heic") for n in ARCHIVED]
    )
    _write_snapshot(state, PHOTOS)
    server = _server(shape)
    assert _bridge_command(config, server, "--plan-people") == 0
    plan = json.loads(capsys.readouterr().out)["people_plan"]
    del plan["snapshot_age_seconds"]
    assert plan == {
        "archived_photos_with_names": 3,
        "distinct_names": 3,
        "names_in_immich": 1,
        "names_missing_in_immich": 2,
        "immich_named_people": 4,
        "immich_unnamed_people": 1,
        "duplicate_names_in_immich": 1,
        "immich_requests": 1,
    }
    assert server.rejected == []


@every_shape
def test_immich_account_without_a_name(
    tmp_path: Path, shape: ImmichShape, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(shape)
    with (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": None},
        ),
    ):
        check, _printed = _doctor(_config(tmp_path), _Server(server.handle), capsys)
    assert (check["state"], check["name"], check["email"]) == ("ok", "", EMAIL)
    assert server.rejected == []


# --------------------------------------------------------------------------- shapes (AC 1, 2, 5)


def _ask(
    shape: ImmichShape, method: str, path: str, body: dict[str, Any] | None = None
) -> tuple[httpx.Response, list[str]]:
    """Return the answer and the requests that the shape itself, not the server, rejected."""
    server = _server(shape)
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        return client.request(method, path, json=body), server.rejected


def _search_body(shape: ImmichShape) -> dict[str, Any]:
    if shape.version < STRUCTURED_SEARCH_VERSION:
        return {"page": 1, "size": 5}
    return {"filter": {"trashedAt": {"eq": None}}, "size": 5}


@every_shape
def test_server_reports_the_version_of_the_shape(shape: ImmichShape) -> None:
    answer, _ = _ask(shape, "GET", "/api/server/version")
    assert tuple(answer.json().values()) == shape.version


@every_shape
def test_unknown_request_fields_are_rejected(shape: ImmichShape) -> None:
    body = _search_body(shape)
    assert _ask(shape, "POST", SEARCH_PATH, body)[0].status_code == 200
    answer, rejected = _ask(shape, "POST", SEARCH_PATH, body | {"madeUp": 1})
    assert (answer.status_code, rejected) == (400, [f"POST {SEARCH_PATH} madeUp"])
    assert _ask(shape, "GET", "/api/albums?isOwned=true")[0].status_code == 200
    answer, rejected = _ask(shape, "GET", "/api/albums?madeUp=1")
    assert (answer.status_code, rejected) == (400, ["GET /api/albums madeUp"])


def test_unknown_field_inside_the_filter_is_rejected() -> None:
    body = {"filter": {"trashedAt": {"eq": None}, "originalPath": {"madeUp": "x"}}}
    answer, rejected = _ask(V4, "POST", SEARCH_PATH, body)
    assert answer.status_code == 400
    assert rejected == [f"POST {SEARCH_PATH} filter.originalPath.madeUp"]


def test_field_that_a_later_release_added_is_rejected() -> None:
    answer, rejected = _ask(SHAPES[0], "POST", SEARCH_PATH, _search_body(V4))
    assert (answer.status_code, rejected) == (400, [f"POST {SEARCH_PATH} filter"])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("page", 1),
        ("originalPath", f"{EXTERNAL_ROOT}/"),
        ("albumIds", [LIBRARY.album_id(0)]),
        ("updatedAfter", "2026-12-01T00:00:00.000Z"),
        ("isOffline", True),
    ],
)
def test_only_the_next_major_rejects_deprecated_request_fields(field: str, value: object) -> None:
    assert _ask(V4, "POST", SEARCH_PATH, {field: value})[0].status_code == 200
    answer, rejected = _ask(AFTER_V4, "POST", SEARCH_PATH, {field: value})
    assert (answer.status_code, rejected) == (400, [f"POST {SEARCH_PATH} {field}"])


def test_client_that_sends_the_flat_search_fails_on_the_next_major(tmp_path: Path) -> None:
    """Prove that the tests above can fail: the bridge must not pass with the old search."""
    flat = patch.object(ImmichClient, "_structured_search", PropertyMock(return_value=False))
    with flat, pytest.raises(ImmichApiError, match="HTTP 400"):
        _two_ticks(tmp_path.resolve(), NEXT_MAJOR)


def _first_asset(shape: ImmichShape) -> tuple[dict[str, Any], dict[str, Any]]:
    page = _ask(shape, "POST", SEARCH_PATH, _search_body(shape))[0].json()["assets"]
    return page, page["items"][0]


@every_shape
def test_answers_hold_only_fields_of_the_shape(shape: ImmichShape) -> None:
    fields = shape.api["endpoints"][f"POST {SEARCH_PATH}"]["answer"]
    page, asset = _first_asset(shape)
    assert {f"assets.{name}" for name in page} <= fields.keys()
    assert {f"assets.items[].{name}" for name in asset} <= fields.keys()
    assert "count" not in page and "originalFileName" not in asset  # sent without a shape


def test_next_major_leaves_out_deprecated_answer_fields() -> None:
    (page, asset), (next_page, next_asset) = _first_asset(V4), _first_asset(AFTER_V4)
    assert page.keys() - next_page.keys() == {"nextPage"}
    assert asset.keys() - next_asset.keys() == {"libraryId"}


def _names(shape: ImmichShape) -> list[str | None]:
    account = _ask(shape, "GET", "/api/users/me")[0].json()
    people = _ask(shape, "GET", "/api/people")[0].json()["people"]
    return [account["name"], *(person["name"] for person in people)]


@every_shape
def test_only_the_next_major_returns_null_for_an_empty_name(shape: ImmichShape) -> None:
    sent = [USER["name"], *PEOPLE]
    assert _names(shape) == ([name or None for name in sent] if shape.derived else sent)


def test_server_data_must_fit_the_shape() -> None:
    """Missing or null data would make a shape look different from what the file says."""
    server = _server(V4)
    get_user = httpx.Request("GET", f"{BASE_URL}/api/users/me")
    server.account = {"id": "u1", "name": ""}
    with pytest.raises(AssertionError, match="email is missing"):
        server.handle(get_user)
    server.account = USER | {"email": None}
    with pytest.raises(AssertionError, match="email is null"):
        server.handle(get_user)


def test_next_major_is_derived_from_the_newest_file_and_not_in_the_corpus() -> None:
    assert [shape.derived for shape in SHAPES] == [False] * len(FIXTURE_PATHS) + [True]
    assert [shape.label for shape in SHAPES[:-1]] == [path.stem for path in FIXTURE_PATHS]
    assert NEXT_MAJOR.label == f"next-major-derived-from-{NEWEST.label}"
    assert NEXT_MAJOR.version == (NEWEST.version[0] + 1, 0, 0)
    assert not (FIXTURE_DIR / f"{NEXT_MAJOR.api['version']}.json").exists()
    # Deriving works on a copy.
    assert NEWEST.api == load_fixture(FIXTURE_PATHS[-1])


def test_new_corpus_file_becomes_a_shape_and_the_source_of_the_next_major(tmp_path: Path) -> None:
    for path in FIXTURE_PATHS:
        shutil.copy(path, tmp_path)
    major = NEWEST.version[0] + 7
    api = load_fixture(FIXTURE_PATHS[-1])
    api["version"] = f"{major}.10.0"
    api["digest"] = content_digest(api)
    write_fixture(api, tmp_path)
    shapes = load_shapes(tmp_path)
    assert len(shapes) == len(SHAPES) + 1
    assert (shapes[-2].version, shapes[-1].version) == ((major, 10, 0), (major + 1, 0, 0))
    assert shapes[-1].label == f"next-major-derived-from-{major}.10.0"
