"""Every request `ImmichClient` sends must be in the contract for the version of the server."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

import httpx
import pytest

from cloudalbumsync import immich, immich_contract
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient
from cloudalbumsync.immich_contract import (
    ENDPOINTS,
    SHARED_ALBUM_LIST_VERSION,
    STRUCTURED_SEARCH_VERSION,
    AnswerField,
    Endpoint,
    SentField,
    Version,
    fields_for,
)

BASE_URL = "https://immich.example.invalid"
LIBRARY_ID = "11111111-2222-3333-4444-555555555555"
ALBUM_ID = "alb1"
SINCE = "2026-12-01T00:00:00.000Z"
VERSIONS: list[Version] = [(2, 7, 5), (3, 0, 0), (3, 1, 9), (3, 2, 0), (4, 0, 1)]
NO_REQUEST = {"close"}


@dataclass(frozen=True)
class Case:
    """One use of a public member of `ImmichClient`; all arguments are passed by name."""

    member: str
    arguments: dict[str, Any] = field(default_factory=dict)
    since: Version = (0, 0, 0)


CASES = [
    Case("get_current_user"),
    Case("get_api_key_permissions"),
    Case("list_libraries"),
    Case("request_library_scan", {"library_id": LIBRARY_ID}),
    Case("list_people"),
    Case("list_albums"),
    Case("list_owned_albums"),
    Case("get_album", {"album_id": ALBUM_ID}),
    Case("get_server_version"),
    Case("server_version"),
    Case("supports_unstacked_filter"),
    Case(
        "search_external_assets",
        {
            "external_root": "/ext",
            "token": "2",
            "size": 5,
            "updated_since": SINCE,
            "strict": True,
        },
    ),
    # Older servers never get `withStacked`: the client refuses before it sends anything.
    Case("search_external_assets", {"unstacked_only": True}, since=STRUCTURED_SEARCH_VERSION),
    Case("search_offline_assets", {"external_root": "/ext", "size": 5}),
    Case("search_album_assets", {"album_id": ALBUM_ID, "size": 5}),
    Case(
        "probe_sample_match_rate",
        {"index": ExportDbPathIndex({}), "external_root": "/ext", "size": 5},
    ),
]

ANSWERS: dict[str, Any] = {
    "/api/users/me": {"id": "u1", "name": None, "email": "user@example.invalid"},
    "/api/api-keys/me": {"permissions": ["all"]},
    "/api/libraries": [{"id": LIBRARY_ID, "importPaths": ["/ext"]}],
    "/api/people": {"people": [], "hasNextPage": False},
    "/api/albums": [],
    f"/api/albums/{ALBUM_ID}": {},
    "/api/search/metadata": {"assets": {"items": []}},
}


@dataclass(frozen=True)
class Sent:
    """What one request used; body fields are the paths of its leaves, such as `filter.a.eq`."""

    method: str
    path: str
    query: frozenset[str]
    body: frozenset[str]


def _leaves(value: Any, path: str = "") -> Iterator[str]:
    if not isinstance(value, dict):
        yield path
        return
    for key, item in value.items():
        yield from _leaves(item, f"{path}.{key}" if path else key)


def _record(case: Case, version: Version) -> list[Sent]:
    sent: list[Sent] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = frozenset(_leaves(json.loads(request.content))) if request.content else frozenset()
        path = request.url.path
        sent.append(Sent(request.method, path, frozenset(request.url.params), body))
        if path == "/api/server/version":
            return httpx.Response(
                200, json=dict(zip(("major", "minor", "patch"), version, strict=True))
            )
        if path.endswith("/scan"):
            return httpx.Response(204)
        return httpx.Response(200, json=ANSWERS[path])

    with ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handle)) as client:
        member = getattr(client, case.member)
        if callable(member):
            member(**case.arguments)
    return sent


def _endpoint(sent: Sent) -> Endpoint:
    path = sent.path.replace(LIBRARY_ID, "{id}").replace(ALBUM_ID, "{id}")
    found = [entry for entry in ENDPOINTS if (entry.method, entry.path) == (sent.method, path)]
    assert len(found) == 1, f"{sent.method} {path} is not in the contract"
    return found[0]


def _names(fields: tuple[SentField, ...], version: Version) -> set[str]:
    return {entry.path for entry in fields_for(fields, version)}


def _cases(version: Version) -> list[Case]:
    return [case for case in CASES if version >= case.since]


@pytest.mark.parametrize("version", VERSIONS, ids=str)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.member)
def test_requests_use_only_what_the_contract_lists(case: Case, version: Version) -> None:
    if case not in _cases(version):
        with pytest.raises(ImmichApiError, match=r"needs 3\.2\.0 or newer"):
            _record(case, version)
        return
    requests = _record(case, version)
    assert requests, f"{case.member} sent nothing"
    for sent in requests:
        endpoint = _endpoint(sent)
        where = f"{endpoint.method} {endpoint.path}"
        assert sent.query <= _names(endpoint.query, version), where
        assert sent.body <= _names(endpoint.body, version), where


@pytest.mark.parametrize("version", VERSIONS, ids=str)
def test_the_contract_lists_nothing_that_is_never_sent(version: Version) -> None:
    used: dict[tuple[str, str], tuple[set[str], set[str]]] = {
        (entry.method, entry.path): (set(), set()) for entry in ENDPOINTS
    }
    called: set[tuple[str, str]] = set()
    for case in _cases(version):
        for sent in _record(case, version):
            endpoint = _endpoint(sent)
            key = (endpoint.method, endpoint.path)
            called.add(key)
            used[key][0].update(sent.query)
            used[key][1].update(sent.body)
    assert called == used.keys()
    for entry in ENDPOINTS:
        query, body = used[entry.method, entry.path]
        assert query == _names(entry.query, version), entry.path
        assert body == _names(entry.body, version), entry.path


def test_every_public_member_and_parameter_has_a_case() -> None:
    """A new request method, or a new option of one, must be added to `CASES`."""
    members = {name: item for name, item in vars(ImmichClient).items() if not name.startswith("_")}
    assert members.keys() - NO_REQUEST == {case.member for case in CASES}
    for name, member in members.items():
        if name in NO_REQUEST or isinstance(member, (property, cached_property)):
            continue
        covered = {key for case in CASES if case.member == name for key in case.arguments}
        assert inspect.signature(member).parameters.keys() - {"self"} == covered, name


def test_entries_are_complete_and_name_no_schema() -> None:
    assert len({(entry.method, entry.path) for entry in ENDPOINTS}) == len(ENDPOINTS)
    fields: list[tuple[str, SentField | AnswerField]] = []
    for endpoint in ENDPOINTS:
        fields += [(endpoint.path, sent) for sent in (*endpoint.query, *endpoint.body)]
        fields += [(endpoint.path, read) for read in endpoint.answer]
    for path, entry in fields:
        where = f"{path}: {entry.path}"
        assert entry.reason, where
        assert "Dto" not in entry.path + entry.reason, where
        if entry.since is not None and entry.until is not None:
            assert entry.since < entry.until, where


@pytest.mark.parametrize("version", VERSIONS, ids=str)
def test_a_field_is_listed_once_per_version(version: Version) -> None:
    for endpoint in ENDPOINTS:
        for paths in (
            [entry.path for entry in fields_for(endpoint.query, version)],
            [entry.path for entry in fields_for(endpoint.body, version)],
            [entry.path for entry in fields_for(endpoint.answer, version)],
        ):
            assert len(paths) == len(set(paths)), endpoint.path


def test_limits_include_the_first_version_and_exclude_the_last() -> None:
    entry = SentField("name", "a reason", since=(3, 0, 0), until=(3, 2, 0))
    assert [version for version in VERSIONS if fields_for((entry,), version)] == [
        (3, 0, 0),
        (3, 1, 9),
    ]


def test_version_limits_are_defined_only_in_the_contract() -> None:
    source = inspect.getsource(immich)
    for limit in (STRUCTURED_SEARCH_VERSION, SHARED_ALBUM_LIST_VERSION):
        assert str(limit) not in source
    assert "from .immich import" not in inspect.getsource(immich_contract)


def _answer(method: str, path: str, version: Version) -> dict[str, AnswerField]:
    entry = next(item for item in ENDPOINTS if (item.method, item.path) == (method, path))
    return {item.path: item for item in fields_for(entry.answer, version)}


def test_answer_fields_follow_the_version() -> None:
    old, new = ((3, 1, 9), (3, 2, 0))
    search = ("POST", "/api/search/metadata")
    assert "assets.nextPage" in _answer(*search, old)
    assert "assets.nextCursor" not in _answer(*search, old)
    assert "assets.nextCursor" in _answer(*search, new)
    assert "assets.nextPage" not in _answer(*search, new)
    assert _answer(*search, new)["assets.items[].visibility"].values == (
        "timeline",
        "hidden",
        "archive",
        "locked",
    )
    albums = ("GET", "/api/albums")
    # The owner fields are read only when the server version is unknown, so no version drops them.
    assert "[].ownerId" in _answer(*albums, (2, 7, 5))
    assert "[].ownerId" in _answer(*albums, (3, 0, 0))
    assert _answer(*albums, (3, 0, 0))["[].albumUsers[].role"].values == ("owner",)
    assert _answer("GET", "/api/albums/{id}", (3, 0, 0)) == {}
