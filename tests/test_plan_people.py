"""Read-only `cas bridge --plan-people`: counts, Immich requests, and no side effects (#197)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import PEOPLE_PAGE_SIZE, ImmichClient, ImmichPerson
from cloudalbumsync.people import PeopleCounts, count_people
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE
from tests.immich_benchmark import BASE_URL
from tests.test_plan_stacks import _files, _no_side_effects, _uuid, _write_export_db

SNAPSHOT_AGE = 7200
PEOPLE = "/api/people"
NFC_NAME = unicodedata.normalize("NFC", "Zoë Example")
NFD_NAME = unicodedata.normalize("NFD", NFC_NAME)
# Photo number -> names; photo 5 is in the library but not in export.db.
PHOTOS: dict[int, list[str] | None] = {
    1: ["Ada Example", "Bo Sample"],
    2: ["ADA EXAMPLE"],
    3: [],
    4: None,
    5: ["Cleo Unarchived"],
    6: [NFD_NAME],
}
ARCHIVED = (1, 2, 3, 4, 6)
IMMICH_NAMES = ("ada example", "Ada Example", "", None, NFC_NAME, "Dov Server")


@dataclass
class People:
    """Immich that only lets a client read people and rejects every other request."""

    people: list[dict[str, Any]] = field(default_factory=list)
    requests: list[dict[str, str]] = field(default_factory=list)
    page_limit: int = PEOPLE_PAGE_SIZE
    status: int = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", PEOPLE)
        params = dict(request.url.params)
        self.requests.append(params)
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Missing permission"})
        assert params.keys() == {"page", "size", "withHidden"}
        assert params["withHidden"] == "true" and 1 <= int(params["size"]) <= 1000
        start = (int(params["page"]) - 1) * self.page_limit
        end = start + self.page_limit
        body = {"people": self.people[start:end], "hasNextPage": end < len(self.people)}
        return httpx.Response(200, json=body)


def _person(number: int, name: str | None, *, hidden: bool = False) -> dict[str, Any]:
    return {"id": f"person-{number:04d}", "name": name, "isHidden": hidden}


def _server(**options: Any) -> People:
    """The second "Ada Example" is hidden in Immich."""
    people = [_person(n, name, hidden=n == 1) for n, name in enumerate(IMMICH_NAMES)]
    return People(people, **options)


def _write_snapshot(state_dir: Path, photos: dict[int, list[str] | None]) -> None:
    rows = {
        _uuid(n): {"original_filename": f"IMG_{n}.heic", "albums": ["Trip"], "persons": names}
        for n, names in photos.items()
    }
    path = state_dir / SNAPSHOT_FILE
    path.write_text(json.dumps(rows), encoding="utf-8")
    saved_at = time.time() - SNAPSHOT_AGE
    os.utime(path, (saved_at, saved_at))


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A config with write-back off, a saved snapshot and an `export.db`."""
    monkeypatch.setenv(ENV_API_KEY, "tok_ok")
    root = tmp_path.resolve()
    state = root / "state"
    state.mkdir()
    _write_export_db(state, [(_uuid(n), f"2026/IMG_{n:08d}.heic") for n in ARCHIVED])
    _write_snapshot(state, PHOTOS)
    path = root / "cfg.yaml"
    path.write_text(
        f'state_dir: "{state}"\n'
        f'spool:\n  dir: "{root / "spool"}"\n'
        'nas:\n  host: "nas.example.invalid"\n  user: "sync"\n  remote_path: "/volume1/p"\n'
        f'immich:\n  mode: "immich_api"\n  url: "{BASE_URL}"\n  external_root: "/ext"\n'
        f'photos:\n  library_path: "{root / "None.photoslibrary"}"\n  writeback_enabled: false\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _run(config: Path, handler: Callable[[httpx.Request], httpx.Response], *flags: str) -> int:
    client = partial(ImmichClient, transport=httpx.MockTransport(handler))
    with (
        patch("cloudalbumsync.cli.ImmichClient", client),
        patch("cloudalbumsync.immich.time.sleep", return_value=None),
        _no_side_effects(),
    ):
        return main(["--config", str(config), "bridge", "--plan-people", *flags])


def _private_values(config: Path) -> list[str]:
    names = [name for photo in PHOTOS.values() for name in photo or []]
    names += [name for name in IMMICH_NAMES if name]
    return [*names, "IMG_", "Trip", "person-", str(config.parent), *(_uuid(n) for n in PHOTOS)]


def _error(config: Path, server: People, capsys: pytest.CaptureFixture[str]) -> str:
    """Run a command that must fail without a result, a change or private data; return stderr."""
    before = _files(config.parent / "state")
    assert _run(config, server.handle) == 1
    assert _files(config.parent / "state") == before
    out, err = capsys.readouterr()
    assert out == ""
    assert [value for value in _private_values(config) if value in err] == []
    return err


# --------------------------------------------------------------------------- pure count


def test_count_compares_lower_case_names_of_archived_photos() -> None:
    persons = {_uuid(n): None if names is None else tuple(names) for n, names in PHOTOS.items()}
    archived = {_uuid(n) for n in ARCHIVED} | {_uuid(99)}  # 99 left the library
    assert count_people(persons, archived, [name or "" for name in IMMICH_NAMES]) == PeopleCounts(
        archived_photos_with_names=3,
        distinct_names=3,
        names_in_immich=1,
        names_missing_in_immich=2,
        immich_named_people=4,
        immich_unnamed_people=2,
        duplicate_names_in_immich=1,
    )


@pytest.mark.parametrize(
    ("photos_name", "immich_name", "found"),
    [
        ("ÉLODIE", "élodie", 1),
        (NFC_NAME, NFD_NAME, 0),  # Immich does not normalize Unicode
        ("Strasse", "Straße", 0),  # `casefold` would match these
        ("Ada", "Ada ", 0),
    ],
)
def test_names_are_only_lower_cased(photos_name: str, immich_name: str, found: int) -> None:
    counts = count_people({"A": (photos_name,)}, {"A"}, [immich_name])
    assert (counts.names_in_immich, counts.names_missing_in_immich) == (found, 1 - found)


def test_count_of_nothing_is_zero() -> None:
    assert count_people({}, set(), []) == PeopleCounts(0, 0, 0, 0, 0, 0, 0)


# --------------------------------------------------------------------------- client


def _list_people(handler: Callable[[httpx.Request], httpx.Response]) -> list[ImmichPerson]:
    with ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client:
        return client.list_people()


def test_every_page_is_read_and_a_repeated_person_counts_once() -> None:
    server = People([_person(n, f"Name {n}") for n in (0, 1, 2, 2, 3)], page_limit=2)
    assert [person.name for person in _list_people(server.handle)] == [
        f"Name {n}" for n in range(4)
    ]
    assert [request["page"] for request in server.requests] == ["1", "2", "3"]


def test_no_people_is_a_valid_answer() -> None:
    assert _list_people(People().handle) == []


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"hasNextPage": False},
        {"people": None, "hasNextPage": False},
        {"people": {}, "hasNextPage": False},
        {"people": []},
        {"people": [], "hasNextPage": None},
        {"people": [], "hasNextPage": "false"},
        {"people": [], "hasNextPage": 0},
        {"people": ["Ada Example"], "hasNextPage": False},
        {"people": [{"name": "Ada Example"}], "hasNextPage": False},
        {"people": [{"id": "", "name": "Ada Example"}], "hasNextPage": False},
        {"people": [{"id": "person-1"}], "hasNextPage": False},
        {"people": [{"id": "person-1", "name": 7}], "hasNextPage": False},
    ],
    ids=str,
)
@pytest.mark.parametrize("bad_page", [1, 2])
def test_malformed_page_is_an_error(body: Any, bad_page: int) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        good = {"people": [_person(page, "Bo Sample")], "hasNextPage": True}
        return httpx.Response(200, json=body if page == bad_page else good)

    with pytest.raises(ImmichApiError, match="malformed") as caught:
        _list_people(handle)
    assert "Ada" not in str(caught.value) and "person-" not in str(caught.value)


@pytest.mark.parametrize("people", [[], [_person(1, "Bo Sample")]], ids=["empty", "repeated"])
def test_pages_that_never_end_are_an_error(people: list[dict[str, Any]]) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"people": people, "hasNextPage": True})

    with pytest.raises(ImmichApiError, match="no new people"):
        _list_people(handle)


def test_number_of_pages_is_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cloudalbumsync.immich.MAX_PEOPLE_PAGES", 2)
    server = People([_person(n, "") for n in range(3)], page_limit=1)
    with pytest.raises(ImmichApiError, match="exceeded 2 pages"):
        _list_people(server.handle)
    assert len(server.requests) == 2


# --------------------------------------------------------------------------- command


@pytest.mark.parametrize("page_limit", [PEOPLE_PAGE_SIZE, 2])
def test_report_counts_and_side_effects(
    config: Path, page_limit: int, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server(page_limit=page_limit)
    before = _files(config.parent / "state")
    assert _run(config, server.handle) == 0
    assert _files(config.parent / "state") == before

    out, err = capsys.readouterr()
    plan = json.loads(out)["people_plan"]
    assert SNAPSHOT_AGE <= plan.pop("snapshot_age_seconds") < SNAPSHOT_AGE + 60
    assert plan == {
        "archived_photos_with_names": 3,
        "distinct_names": 3,
        "names_in_immich": 1,
        "names_missing_in_immich": 2,
        "immich_named_people": 4,
        "immich_unnamed_people": 2,
        "duplicate_names_in_immich": 1,
        "immich_requests": len(server.requests),
    }
    assert len(server.requests) == (1 if page_limit == PEOPLE_PAGE_SIZE else 3)
    assert [value for value in _private_values(config) if value in out + err] == []


def test_library_without_named_people_is_not_an_error(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_snapshot(config.parent / "state", {1: [], 2: []})
    assert _run(config, _server().handle) == 0
    assert json.loads(capsys.readouterr().out)["people_plan"]["distinct_names"] == 0


@pytest.mark.parametrize("mode", ["disabled", "jsonl_queue"])
def test_other_modes_are_refused(
    config: Path, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    text = config.read_text(encoding="utf-8").replace('"immich_api"', f'"{mode}"')
    queue = f'  queue_path: "{config.parent / "queue.jsonl"}"\nphotos:'
    config.write_text(text.replace("photos:", queue), encoding="utf-8")
    server = _server()
    err = _error(config, server, capsys)
    assert "immich.mode" in err and mode in err and server.requests == []


def test_missing_export_db_is_an_error(config: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (config.parent / "state" / "export.db").unlink()
    server = _server()
    err = _error(config, server, capsys)
    assert "export.db" in err and "cas sync" in err and server.requests == []


def test_unreadable_export_db_is_an_error_without_its_path(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (config.parent / "state" / "export.db").write_bytes(b"not a database" * 100)
    server = _server()
    err = _error(config, server, capsys)
    assert "export.db" in err and "cannot be read" in err and server.requests == []


@pytest.mark.parametrize("content", [None, "{", "{}", "[1]"])
def test_missing_or_damaged_snapshot_is_an_error(
    config: Path, content: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = config.parent / "state" / SNAPSHOT_FILE
    snapshot.unlink()
    if content is not None:
        snapshot.write_text(content, encoding="utf-8")
    server = _server()
    err = _error(config, server, capsys)
    assert "snapshot" in err and "cas sync" in err and server.requests == []


def test_snapshot_without_name_data_is_an_error(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_snapshot(config.parent / "state", dict.fromkeys(PHOTOS))
    server = _server()
    err = _error(config, server, capsys)
    assert "person names" in err and "cas sync" in err and server.requests == []


def test_missing_api_key_is_an_error(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("cloudalbumsync.cli.resolve_config_api_key", lambda _cfg: None)
    assert "API key" in _error(config, _server(), capsys)


@pytest.mark.parametrize(("status", "message"), [(403, "person.read"), (401, "HTTP 401")])
def test_refused_key_is_an_error(
    config: Path, status: int, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert message in _error(config, _server(status=status), capsys)


@pytest.mark.parametrize(
    "flags",
    [
        ["--dry-run"],
        ["--full-reconcile"],
        ["--plan-stacks"],
        ["--sandbox"],
        ["--plan-stacks", "--sandbox"],
        ["--forward-albums"],
        ["--forward-albums", "--dry-run"],
    ],
    ids=" ".join,
)
def test_refused_flag_combinations(
    config: Path, flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    server = _server()
    assert _run(config, server.handle, *flags) == 1
    out, err = capsys.readouterr()
    assert out == "" and server.requests == []
    assert "--plan-people cannot be combined with" in err


def test_failure_before_the_config_is_read_sends_no_notification(tmp_path: Path) -> None:
    with _no_side_effects():
        missing = str(tmp_path / "missing.yaml")
        assert main(["--config", missing, "bridge", "--plan-people"]) == 1


def test_config_failure_names_no_path(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "private-dir" / "missing.yaml"
    with _no_side_effects():
        assert main(["--config", str(missing), "bridge", "--plan-people"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "private-dir" not in err and "could not be loaded" in err


def test_connection_error_is_reported_without_private_data(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    assert _run(config, handle) == 1
    out, err = capsys.readouterr()
    assert out == "" and "connection refused" in err
    assert [value for value in _private_values(config) if value in err] == []


def test_write_ahead_log_is_read_without_touching_it(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = config.parent / "state"
    with contextlib.closing(sqlite3.connect(state / "export.db")) as writer:
        writer.execute("INSERT INTO export_data VALUES (?, ?)", (_uuid(5), "2026/IMG_5.heic"))
        writer.commit()
        before = _files(state)
        assert before["export.db-wal"][0]
        assert _run(config, _server().handle) == 0
        assert _files(state) == before
    assert json.loads(capsys.readouterr().out)["people_plan"]["archived_photos_with_names"] == 4
