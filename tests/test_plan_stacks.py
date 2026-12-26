"""Read-only `cas bridge --plan-stacks`: counts, Immich requests, and no side effects (#146)."""

from __future__ import annotations

import contextlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import _iter_external_assets, main
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient
from cloudalbumsync.models import ImmichConfig
from tests.immich_benchmark import (
    BASE_URL,
    EXTERNAL_ROOT,
    PRIMARY,
    SEARCH,
    VERSION,
    LibrarySpec,
    SyntheticImmichServer,
)

Version = tuple[int, int, int]
FLAT: Version = (3, 1, 9)
STRUCTURED: Version = (4, 0, 1)
SMALL = LibrarySpec(name="small", seed=7, library_assets=25, other_assets=5, albums=1)
NO_STACKS = {"edited_original": 0, "raw_jpeg": 0, "edited_raw_jpeg": 0, "other": 0}
NO_SKIPS = {"already_stacked": 0, "mixed_owner": 0, "mixed_favorite": 0}

# Everything that opens Photos, runs `osascript`, notifies, or writes bridge state.
FORBIDDEN = (
    "cloudalbumsync.cli.verify_system_photo_library",
    "cloudalbumsync.cli.verify_photos_library_schema",
    "cloudalbumsync.cli.check_photos_automation_tcc",
    "cloudalbumsync.cli.check_osxphotos_cli",
    "cloudalbumsync.cli.refresh_photos_snapshot",
    "cloudalbumsync.cli.apply_jxa_batches",
    "cloudalbumsync.cli.run_photokit_removals",
    "cloudalbumsync.cli.send_notification",
    "cloudalbumsync.cli.record_immich_canary",
    "cloudalbumsync.cli.RunLock",
    "cloudalbumsync.cli.SyncStateStore",
    "cloudalbumsync.cli.ProvenanceLedger",
    "subprocess.run",
    "subprocess.Popen",
)


def _uuid(number: int) -> str:
    return f"{number:08d}-1111-4111-8111-111111111111"


@dataclass
class Library:
    """List-backed Immich that knows which assets are stacked and records every request."""

    version: Version = STRUCTURED
    assets: list[dict[str, Any]] = field(default_factory=list)
    stacked: set[str] = field(default_factory=set)
    requests: list[tuple[str, str]] = field(default_factory=list)
    fail_unstacked: bool = False

    def add(self, photo: int, suffix: str, **fields: Any) -> str:
        asset_id = f"as{len(self.assets):04d}-asset"
        name = f"2026/IMG_{photo:08d}{suffix}"
        self.assets.append(
            {
                "id": asset_id,
                "originalPath": f"{EXTERNAL_ROOT}/{name}",
                "updatedAt": "2026-12-23T00:00:00.000Z",
                "isFavorite": False,
                "visibility": "timeline",
                "ownerId": "owner-1",
            }
            | fields
        )
        return asset_id

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if request.url.path == "/api/server/version":
            keys = ("major", "minor", "patch")
            return httpx.Response(200, json=dict(zip(keys, self.version, strict=True)))
        body = json.loads(request.content)
        unstacked_only = body.get("withStacked") is False
        if unstacked_only and self.fail_unstacked:
            return httpx.Response(403)
        items = [a for a in self.assets if not (unstacked_only and a["id"] in self.stacked)]
        return httpx.Response(
            200, json={"assets": {"items": items, "nextPage": None, "nextCursor": None}}
        )


def _duplicates() -> Library:
    """One photo of each kind and skip reason, a Live Photo, a single and a foreign asset."""
    library = Library()
    for photo, suffixes in enumerate(
        (
            (".heic", "_edited.jpeg"),
            (".jpeg", ".dng"),
            (".jpeg", ".dng", "_edited.jpeg"),
            (".heic", ".jpeg"),
        ),
        start=1,
    ):
        for suffix in suffixes:
            library.add(photo, suffix)
    library.stacked = {library.add(5, ".heic"), library.add(5, "_edited.jpeg")}
    library.add(6, ".heic")
    library.add(6, "_edited.jpeg", ownerId="owner-2")
    library.add(7, ".heic")
    library.add(7, "_edited.jpeg", isFavorite=True)
    library.add(8, ".heic")
    library.add(8, ".mov", visibility="hidden")
    library.add(9, ".heic")
    library.add(99, ".heic")  # not in export.db
    return library


def _write_export_db(state_dir: Path, rows: list[tuple[str, str]]) -> None:
    """Write `export.db` in WAL mode, as osxphotos does."""
    with contextlib.closing(sqlite3.connect(state_dir / "export.db")) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
        conn.executemany("INSERT INTO export_data VALUES (?, ?)", rows)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A config with write-back off and an `export.db` that knows photos 1 to 9."""
    monkeypatch.setenv(ENV_API_KEY, "tok_ok")
    root = tmp_path.resolve()
    (root / "state").mkdir()
    suffixes = (".heic", "_edited.jpeg")
    rows = [(_uuid(n), f"2026/IMG_{n:08d}{suffix}") for n in range(1, 10) for suffix in suffixes]
    _write_export_db(root / "state", rows)
    path = root / "cfg.yaml"
    path.write_text(
        f'state_dir: "{root / "state"}"\n'
        f'spool:\n  dir: "{root / "spool"}"\n'
        'nas:\n  host: "nas.example.invalid"\n  user: "sync"\n  remote_path: "/volume1/p"\n'
        f'immich:\n  mode: "immich_api"\n  url: "{BASE_URL}"\n  external_root: "/ext"\n'
        f'photos:\n  library_path: "{root / "None.photoslibrary"}"\n  writeback_enabled: false\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@contextlib.contextmanager
def _immich(handler: Callable[[httpx.Request], httpx.Response]) -> Iterator[None]:
    client = partial(ImmichClient, transport=httpx.MockTransport(handler))
    with patch("cloudalbumsync.cli.ImmichClient", client):
        yield


@contextlib.contextmanager
def _no_side_effects() -> Iterator[None]:
    with contextlib.ExitStack() as stack:
        mocks = [
            stack.enter_context(patch(name, side_effect=AssertionError(name))) for name in FORBIDDEN
        ]
        yield
        for mock in mocks:
            mock.assert_not_called()


def _files(folder: Path) -> dict[str, tuple[bytes, int]]:
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}


def _run(config: Path, library: Library, *flags: str) -> int:
    with _immich(library.handle), _no_side_effects():
        return main(["--config", str(config), "bridge", "--plan-stacks", *flags])


# --------------------------------------------------------------------------- report


def test_report_counts_and_side_effects(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    library = _duplicates()
    before = _files(config.parent / "state")
    assert _run(config, library) == 0
    assert _files(config.parent / "state") == before

    out = capsys.readouterr().out
    assert json.loads(out) == {
        "stack_plan": {
            "matched_assets": 18,
            "distinct_photos": 9,
            "multi_asset_photos": 8,
            "stacks_to_create": dict.fromkeys(NO_STACKS, 1),
            "extra_timeline_items": 5,
            "skipped_photos": dict.fromkeys(NO_SKIPS, 1),
            "immich_requests": 3,
            "sandbox": False,
            "warnings": [],
        }
    }
    search = ("POST", "/api/search/metadata")
    assert library.requests == [("GET", "/api/server/version"), search, search]
    private = [EXTERNAL_ROOT, "2026", "IMG_", "owner-", str(config.parent)]
    private += [asset["id"] for asset in library.assets] + [_uuid(n) for n in range(1, 10)]
    assert [value for value in private if value in out] == []


def test_asset_returned_twice_by_paging_is_counted_once(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = Library()
    library.add(1, ".heic")
    library.assets *= 2
    assert _run(config, library) == 0
    plan = json.loads(capsys.readouterr().out)["stack_plan"]
    assert (plan["matched_assets"], plan["distinct_photos"]) == (1, 1)
    assert plan["multi_asset_photos"] == 0


def test_rows_still_in_the_wal_are_read_without_touching_it(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = config.parent / "state"
    library = Library()
    library.add(20, ".heic")
    with contextlib.closing(sqlite3.connect(state / "export.db")) as writer:
        writer.execute(
            "INSERT INTO export_data VALUES (?, ?)", (_uuid(20), "2026/IMG_00000020.heic")
        )
        writer.commit()
        before = _files(state)
        assert before["export.db-wal"][0]
        assert _run(config, library) == 0
        assert _files(state) == before
    assert json.loads(capsys.readouterr().out)["stack_plan"]["matched_assets"] == 1


@pytest.mark.parametrize("version", [STRUCTURED], ids=str)
def test_request_limit_on_the_large_library(
    config: Path, version: Version, capsys: pytest.CaptureFixture[str]
) -> None:
    state = config.parent / "state"
    (state / "export.db").unlink()
    _write_export_db(
        state,
        [
            (f"{n:08X}-1111-4111-8111-111111111111", f"2026/IMG_{n:06d}_{n:08X}.heic")
            for n in range(PRIMARY.library_assets)
        ],
    )
    server = SyntheticImmichServer(PRIMARY, "3.x", version)
    with _immich(server.handle), _no_side_effects():
        assert main(["--config", str(config), "bridge", "--plan-stacks"]) == 0
    plan = json.loads(capsys.readouterr().out)["stack_plan"]
    assert plan["matched_assets"] == plan["distinct_photos"] == PRIMARY.library_assets
    assert server.requests.keys() == {VERSION, SEARCH}
    assert server.requests[VERSION] == 1
    assert server.requests[SEARCH] <= 2 * math.ceil(PRIMARY.library_assets / 1000)
    assert plan["immich_requests"] == sum(server.requests.values())


# --------------------------------------------------------------------------- warnings and errors


@pytest.mark.parametrize("has_entries", [True, False])
def test_warns_when_nothing_matches(
    config: Path, has_entries: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    if not has_entries:
        (config.parent / "state" / "export.db").unlink()
        _write_export_db(config.parent / "state", [])
    library = Library()
    library.add(99, ".heic")
    assert _run(config, library) == 0
    plan = json.loads(capsys.readouterr().out)["stack_plan"]
    assert plan["matched_assets"] == 0
    assert plan["stacks_to_create"] == NO_STACKS
    assert plan["skipped_photos"] == NO_SKIPS
    assert ["immich.external_root" in text for text in plan["warnings"]] == [True] * has_entries


@pytest.mark.parametrize("mode", ["disabled", "jsonl_queue"])
def test_other_modes_are_refused(
    config: Path, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = config.read_text(encoding="utf-8").replace('"immich_api"', f'"{mode}"')
    queue = f'  queue_path: "{config.parent / "queue.jsonl"}"\nphotos:'
    config.write_text(text.replace("photos:", queue), encoding="utf-8")
    library = _duplicates()
    assert _run(config, library) == 1
    out, err = capsys.readouterr()
    assert out == "" and library.requests == []
    assert "immich.mode" in err and mode in err


def test_missing_export_db_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (config.parent / "state" / "export.db").unlink()
    library = _duplicates()
    assert _run(config, library) == 1
    out, err = capsys.readouterr()
    assert out == "" and library.requests == []
    assert "export.db" in err and "cas sync" in err


def test_missing_api_key_is_an_error(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("cloudalbumsync.cli.resolve_config_api_key", lambda _cfg: None)
    assert _run(config, _duplicates()) == 1
    assert "API key" in capsys.readouterr().err


def test_failed_request_is_an_error_without_a_report(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = _duplicates()
    library.fail_unstacked = True
    assert _run(config, library) == 1
    out, err = capsys.readouterr()
    assert out == "" and "HTTP 403" in err


def test_server_without_unstacked_filter_is_rejected_before_any_scan(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = _duplicates()
    library.version = FLAT
    assert _run(config, library) == 1
    out, err = capsys.readouterr()
    assert out == "" and "filter out stacked" in err
    assert library.requests == [("GET", "/api/server/version")]


def test_unstacked_search_on_a_flat_server_raises() -> None:
    server = SyntheticImmichServer(SMALL, "3.x", FLAT)
    settings = ImmichConfig(external_root=EXTERNAL_ROOT)
    with (
        ImmichClient(BASE_URL, "tok_ok", transport=server.transport()) as client,
        pytest.raises(ImmichApiError, match="filtering out stacked"),
    ):
        list(_iter_external_assets(client, settings, unstacked_only=True))


def test_unreadable_export_db_names_the_real_file(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export_db = config.parent / "state" / "export.db"
    export_db.write_bytes(b"not a database" * 100)
    assert _run(config, _duplicates()) == 1
    assert f"Cannot read export.db at {export_db}" in capsys.readouterr().err


def test_export_db_that_keeps_changing_is_an_error(config: Path) -> None:
    export_db = config.parent / "state" / "export.db"
    sizes = iter(range(100))
    with (
        patch("cloudalbumsync.immich._file_stamps", side_effect=lambda _paths: next(sizes)),
        pytest.raises(ImmichApiError, match="changed while"),
    ):
        ExportDbPathIndex.from_export_db_copy(export_db, config.parent / "spool")


def test_export_db_that_cannot_be_copied_is_an_error(config: Path) -> None:
    export_db = config.parent / "state" / "export.db"
    with (
        patch("cloudalbumsync.immich.shutil.copyfile", side_effect=PermissionError("denied")),
        pytest.raises(ImmichApiError, match=r"Cannot read export\.db"),
    ):
        ExportDbPathIndex.from_export_db_copy(export_db, config.parent / "spool")


# --------------------------------------------------------------------------- flags and sandbox


def test_sandbox_needs_no_config_or_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = str(tmp_path / "missing.yaml")
    no_network = patch("cloudalbumsync.cli.ImmichClient", side_effect=AssertionError)
    with no_network, _no_side_effects():
        assert main(["--config", missing, "bridge", "--plan-stacks", "--sandbox"]) == 0
    plan = json.loads(capsys.readouterr().out)["stack_plan"]
    assert plan["sandbox"] is True
    assert plan["immich_requests"] == 0
    assert plan["stacks_to_create"] == dict.fromkeys(NO_STACKS, 1)
    assert plan["skipped_photos"] == dict.fromkeys(NO_SKIPS, 1)
    assert plan["distinct_photos"] == plan["multi_asset_photos"] == 7


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--sandbox"], "--sandbox needs --plan-stacks"),
        (["--sandbox", "--dry-run"], "--sandbox needs --plan-stacks"),
        (["--plan-stacks", "--dry-run"], "cannot be combined"),
        (["--plan-stacks", "--full-reconcile"], "cannot be combined"),
        (["--plan-stacks", "--sandbox", "--dry-run"], "cannot be combined"),
    ],
)
def test_refused_flag_combinations(
    config: Path, flags: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _no_side_effects():
        assert main(["--config", str(config), "bridge", *flags]) == 1
    out, err = capsys.readouterr()
    assert out == "" and message in err


# --------------------------------------------------------------------------- search option


def _bodies(version: Version, **options: Any) -> list[dict[str, Any]]:
    server = SyntheticImmichServer(SMALL, "3.x", version)
    bodies: list[dict[str, Any]] = []

    def record(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            bodies.append(json.loads(request.content))
        return server.handle(request)

    settings = ImmichConfig(external_root=EXTERNAL_ROOT, page_size=20)
    with ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(record)) as client:
        assert len(list(_iter_external_assets(client, settings, **options))) == 25
    return bodies


@pytest.mark.parametrize("version", [STRUCTURED], ids=str)
def test_unstacked_search_adds_only_one_field_to_every_page(version: Version) -> None:
    plain = _bodies(version)
    assert len(plain) == 2
    assert not any("withStacked" in body for body in plain)
    expected = [body | {"withStacked": False} for body in plain]
    assert _bodies(version, unstacked_only=True) == expected


@pytest.mark.parametrize("version", [STRUCTURED], ids=str)
def test_synthetic_server_leaves_out_stacked_assets(version: Version) -> None:
    server = SyntheticImmichServer(SMALL, "3.x", version)
    settings = ImmichConfig(external_root=EXTERNAL_ROOT)
    with ImmichClient(BASE_URL, "tok_ok", transport=server.transport()) as client:
        everything = [a["id"] for a in _iter_external_assets(client, settings)]
        server.stacked = {i for i in range(30) if SMALL.asset(i)["id"] in everything[:3]}
        unstacked = [a["id"] for a in _iter_external_assets(client, settings, unstacked_only=True)]
        assert [a["id"] for a in _iter_external_assets(client, settings)] == everything
    assert unstacked == everything[3:]


@pytest.mark.parametrize(
    "body",
    [
        {"originalPath": "/ext/", "withStacked": True},
        {"withStacked": False, "updatedAfter": "2026-12-23T00:00:00.000Z"},
        {"filter": {"trashedAt": {"eq": None}}, "withStacked": True},
        {"filter": {"trashedAt": {"eq": None}, "withStacked": False}},
    ],
)
def test_synthetic_server_rejects_other_stack_filters(body: dict[str, Any]) -> None:
    server = SyntheticImmichServer(SMALL, "3.x", STRUCTURED)
    with httpx.Client(base_url=BASE_URL, transport=server.transport()) as client:
        assert client.post("/api/search/metadata", json=body).status_code == 400
