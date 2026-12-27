"""Search request bodies per Immich version, token paging, and the empty-scan warning (#16)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import _run_bridge_phase
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient, iter_external_assets
from cloudalbumsync.models import ImmichConfig
from tests.test_immich_golden_parity import GoldenServer, make_config

BASE_URL = "https://immich.example.invalid"
NOT_TRASHED = {"eq": None}
FLAT = httpx.Response(200, json={"major": 3, "minor": 1, "patch": 9})
STRUCTURED = httpx.Response(200, json={"major": 3, "minor": 2, "patch": 0})


class Recorder:
    """Answer the version request with `version` and searches with `pages` in order."""

    def __init__(self, version: httpx.Response, *pages: dict[str, Any]) -> None:
        self.version = version
        self.pages = list(pages)
        self.bodies: list[dict[str, Any]] = []
        self.version_requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/server/version":
            assert request.method == "GET"
            self.version_requests += 1
            return self.version
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"assets": self.pages.pop(0)})

    def client(self) -> ImmichClient:
        return ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(self))


def _items(count: int) -> list[dict[str, Any]]:
    return [{"id": f"as{number}"} for number in range(count)]


def _scan(server: Recorder, *, root: str = "/ext", page_size: int = 2) -> int:
    settings = ImmichConfig(external_root=root, page_size=page_size)
    with server.client() as client:
        return len(list(iter_external_assets(client, settings)))


def test_flat_body_pages_by_number() -> None:
    server = Recorder(
        FLAT, {"items": _items(2), "nextPage": "2"}, {"items": _items(1), "nextPage": None}
    )
    assert _scan(server) == 3
    assert server.bodies == [
        {"originalPath": "/ext/", "page": 1, "size": 2},
        {"originalPath": "/ext/", "page": 2, "size": 2},
    ]


def test_structured_body_pages_by_cursor() -> None:
    server = Recorder(
        STRUCTURED,
        {"items": _items(2), "nextPage": None, "nextCursor": "abc"},
        {"items": _items(1), "nextPage": None, "nextCursor": None},
    )
    assert _scan(server) == 3
    tree = {"trashedAt": NOT_TRASHED, "originalPath": {"startsWith": "/ext/"}}
    assert server.bodies == [
        {"filter": tree, "size": 2},
        {"filter": tree, "size": 2, "cursor": "abc"},
    ]


def test_album_search_uses_the_same_two_shapes() -> None:
    flat = Recorder(FLAT, {"items": _items(1), "nextPage": "2"}, {"items": _items(1)})
    with flat.client() as client:
        assert len(client.search_album_assets("alb1")) == 2
    assert flat.bodies == [
        {"albumIds": ["alb1"], "page": 1, "size": 100},
        {"albumIds": ["alb1"], "page": 2, "size": 100},
    ]
    structured = Recorder(
        STRUCTURED, {"items": _items(1), "nextCursor": "abc"}, {"items": _items(1)}
    )
    with structured.client() as client:
        assert len(client.search_album_assets("alb1")) == 2
    tree = {"trashedAt": NOT_TRASHED, "albumIds": {"any": ["alb1"]}}
    assert structured.bodies == [
        {"filter": tree, "size": 100},
        {"filter": tree, "size": 100, "cursor": "abc"},
    ]


@pytest.mark.parametrize(
    ("version", "structured"),
    [
        ({"major": 2, "minor": 9, "patch": 9}, False),
        ({"major": 3, "minor": 1, "patch": 99}, False),
        ({"major": 3, "minor": 2, "patch": 0}, True),
        ({"major": 4, "minor": 0, "patch": 1, "prerelease": None}, True),
        ({"major": 10, "minor": 0, "patch": 0}, True),
        ({"major": "4", "minor": 0, "patch": 0}, False),
        ({"major": True, "minor": 5, "patch": 0}, False),
        ({"major": 4}, False),
        (["4.0.1"], False),
    ],
)
def test_version_selects_the_shape(version: Any, structured: bool) -> None:
    server = Recorder(httpx.Response(200, json=version), {"items": []})
    _scan(server)
    assert ("filter" in server.bodies[0]) is structured


@pytest.mark.parametrize(
    "answer", [httpx.Response(404), httpx.Response(503), httpx.Response(200, text="<html>")]
)
def test_failed_version_request_means_flat_and_is_not_repeated(answer: httpx.Response) -> None:
    server = Recorder(answer, {"items": []}, {"items": []})
    with server.client() as client, patch("cloudalbumsync.immich.time.sleep"):
        client.search_external_assets(external_root="/ext")
        asked = server.version_requests
        client.search_album_assets("alb1")
    assert server.version_requests == asked
    assert not any("filter" in body for body in server.bodies)


@pytest.mark.parametrize("root", ["/", "//", "/./", "", "/ext/Caf\u00e9", "/ext/a\\b"])
def test_filter_is_left_out_when_it_could_miss_assets(root: str) -> None:
    flat = Recorder(FLAT, {"items": []})
    _scan(flat, root=root)
    assert flat.bodies == [{"page": 1, "size": 2}]
    # An empty tree would still select the structured shape, but trashed assets must stay out.
    structured = Recorder(STRUCTURED, {"items": []})
    _scan(structured, root=root)
    assert structured.bodies == [{"filter": {"trashedAt": NOT_TRASHED}, "size": 2}]


@pytest.mark.parametrize("root", ["/ext/photos", "/ext/photos/", "/ext//photos", "/ext/./photos"])
def test_filter_uses_the_root_as_matched_locally(root: str) -> None:
    server = Recorder(FLAT, {"items": []})
    _scan(server, root=root)
    assert server.bodies[0]["originalPath"] == "/ext/photos/"


@pytest.mark.parametrize(("version", "key"), [(FLAT, "nextPage"), (STRUCTURED, "nextCursor")])
def test_token_decides_when_paging_stops(version: httpx.Response, key: str) -> None:
    short = Recorder(version, {"items": _items(1), key: "2"}, {"items": _items(2), key: None})
    assert _scan(short) == 3
    assert len(short.bodies) == 2


def test_without_token_keys_a_short_page_ends_the_scan() -> None:
    server = Recorder(FLAT, {"items": _items(2)}, {"items": _items(2)}, {"items": _items(1)})
    assert _scan(server) == 5
    assert [body["page"] for body in server.bodies] == [1, 2, 3]
    assert _scan(Recorder(STRUCTURED, {"items": _items(1)})) == 1


def test_structured_full_page_without_cursor_key_is_an_error() -> None:
    """There is no way to ask for the rest, so a partial scan must not look complete."""
    with pytest.raises(ImmichApiError, match="nextCursor"):
        _scan(Recorder(STRUCTURED, {"items": _items(2)}))


@pytest.mark.parametrize("cursor", ["", 5, True, {"at": 1}])
def test_malformed_cursor_is_rejected(cursor: object) -> None:
    with pytest.raises(ImmichApiError, match="malformed"):
        _scan(Recorder(STRUCTURED, {"items": _items(2), "nextCursor": cursor}))


@pytest.mark.parametrize(
    ("version", "key", "token"), [(FLAT, "nextPage", "2"), (STRUCTURED, "nextCursor", "abc")]
)
def test_repeated_token_is_rejected(version: httpx.Response, key: str, token: str) -> None:
    page = {"items": _items(2), key: token}
    with pytest.raises(ImmichApiError, match="non-advancing"):
        _scan(Recorder(version, page, page))


def test_scan_is_bounded_when_tokens_never_end() -> None:
    pages = [{"items": [], "nextPage": number} for number in range(2, 12)]
    server = Recorder(FLAT, *pages)
    with (
        patch("cloudalbumsync.immich.MAX_SCAN_ASSETS", 5),
        pytest.raises(ImmichApiError, match="3 pages"),
    ):
        _scan(server)
    assert len(server.bodies) == 3


@pytest.mark.parametrize("answer", [[], {"assets": []}, {"assets": {"items": None}}])
def test_malformed_search_answer_is_an_empty_page(answer: Any) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answer)

    with ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client:
        page = client.search_external_assets(external_root="/ext")
    assert (page.items, page.next_token) == ([], None)


def test_match_rate_sample_is_unfiltered_so_a_wrong_root_shows() -> None:
    server = Recorder(FLAT, {"items": [{"id": "a", "originalPath": "/other/a.heic"}]})
    with server.client() as client:
        assert client.probe_sample_match_rate(ExportDbPathIndex({}), "/ext") == 0.0
    assert server.bodies == [{"page": 1, "size": 50}]


def _warnings(tmp_path: Path, edit: Callable[[Path], None] | None = None, **immich: Any) -> str:
    cfg = make_config(tmp_path.resolve(), "/ext/Photos")
    cfg = replace(cfg, immich=replace(cfg.immich, **immich))
    if edit is not None:
        edit(cfg.state_dir / "export.db")
    server = GoldenServer(LIBRARY, (4, 0, 1))

    def factory(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
        transport = httpx.MockTransport(server.handle)
        return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

    with (
        patch("cloudalbumsync.cli.verify_system_photo_library"),
        patch("cloudalbumsync.cli.check_photos_automation_tcc"),
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value="tok_ok"),
        patch("cloudalbumsync.cli.ImmichClient", side_effect=factory),
    ):
        return " ".join(_run_bridge_phase(cfg, dry_run=True).warnings)


LIBRARY = [
    {"id": "as1", "originalPath": "/ext/Photos/2026/Caf\u00e9_00000001.heic", "trashed": False}
]
NO_MATCH = "matched no assets"


def _clear(export_db: Path) -> None:
    conn = sqlite3.connect(export_db)
    conn.execute("DELETE FROM export_data")
    conn.commit()
    conn.close()


def test_warns_when_a_full_scan_matches_nothing(tmp_path: Path) -> None:
    assert NO_MATCH in _warnings(tmp_path, external_root="/wrong")


def test_no_warning_when_assets_match(tmp_path: Path) -> None:
    assert NO_MATCH not in _warnings(tmp_path)


def test_no_warning_before_the_first_export(tmp_path: Path) -> None:
    assert NO_MATCH not in _warnings(tmp_path, _clear, external_root="/wrong")


def test_no_warning_without_an_export_db(tmp_path: Path) -> None:
    assert NO_MATCH not in _warnings(tmp_path, Path.unlink)


def test_no_warning_for_an_empty_queue(tmp_path: Path) -> None:
    queue = tmp_path / "queue.jsonl"
    queue.write_text("", encoding="utf-8")
    assert NO_MATCH not in _warnings(tmp_path, mode="jsonl_queue", queue_path=queue)


def test_structured_album_search_rejects_full_page_without_next_cursor() -> None:
    server = Recorder(STRUCTURED, {"items": _items(2)})
    with server.client() as client, pytest.raises(ImmichApiError, match="without nextCursor"):
        client.search_album_assets("alb1", size=2)


def test_flat_album_search_advances_full_page_without_next_page() -> None:
    server = Recorder(FLAT, {"items": _items(2)}, {"items": [{"id": "as2"}]})
    with server.client() as client:
        found = client.search_album_assets("alb1", size=2)
    assert [item["id"] for item in found] == ["as0", "as1", "as2"]
    assert [body["page"] for body in server.bodies] == [1, 2]
