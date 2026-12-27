"""Opt-in `cas doctor --probe-immich`: whether the Immich version was tested with `cas`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync import credentials, mcp_server
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.health import evaluate_health
from cloudalbumsync.immich_contract import NEWEST_TESTED_VERSION, OLDEST_TESTED_VERSION
from cloudalbumsync.remediation import HINTS
from cloudalbumsync.tcc_identity import (
    BaselineStatus,
    CaptureStatus,
    IdentityCapture,
    InterpreterIdentity,
    load_baseline,
)
from tests.test_immich_account import BASE_URL, KEY, USER, Handler, _config, _Server

VERSION_PATH = "/api/server/version"
OLDEST = ".".join(map(str, OLDEST_TESTED_VERSION))
NEWEST = ".".join(map(str, NEWEST_TESTED_VERSION))
TESTED = {"oldest_tested": OLDEST, "newest_tested": NEWEST}
OLD_MAJOR, OLD_MINOR, _ = OLDEST_TESTED_VERSION
NEW_MAJOR, NEW_MINOR, NEW_PATCH = NEWEST_TESTED_VERSION

IDENTITY = InterpreterIdentity(
    executable="/opt/python/bin/python3.12",
    python_version="3.12.8",
    app_executable="",
    cdhash="0a" * 20,
    designated_requirement='identifier "org.python.python" and anchor apple generic',
    team_id="ABCDE12345",
)


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No host key stores, no retry waits, a signed interpreter, and no real preflight checks."""
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    capture = IdentityCapture(status=CaptureStatus.AVAILABLE, identity=IDENTITY, reason="")
    with (
        patch("cloudalbumsync.immich.time.sleep"),
        patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": None},
        ),
    ):
        yield


def _version_body(*version: int) -> dict[str, Any]:
    return {**dict(zip(("major", "minor", "patch"), version, strict=True)), "prerelease": None}


def _immich(answer: Handler) -> _Server:
    """Mock Immich with a working account; `answer` decides about the version."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == VERSION_PATH:
            return answer(request)
        return httpx.Response(200, json=USER)

    return _Server(handler)


def _at(*version: int) -> _Server:
    return _immich(lambda _request: httpx.Response(200, json=_version_body(*version)))


def _status(status: int, body: Any = None) -> _Server:
    return _immich(lambda _request: httpx.Response(status, json=body))


def _raise(exc: Exception) -> _Server:
    def answer(_request: httpx.Request) -> httpx.Response:
        raise exc

    return _immich(answer)


def _version_requests(server: _Server) -> list[httpx.Request]:
    return [request for request in server.requests if request.url.path == VERSION_PATH]


def _doctor(
    config: Path, server: _Server, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[dict[str, Any], str]:
    """Run `cas doctor --probe-immich`; return `immich_api` and everything that was printed."""
    with server.patched():
        assert main(["--config", str(config), "doctor", "--probe-immich", *flags]) == 0
    out, err = capsys.readouterr()
    check: dict[str, Any] = json.loads(out)["checks"]["immich_api"]
    return check, out + err


# --------------------------------------------------------------------------- range (AC 1-3)


@pytest.mark.parametrize(
    ("version", "state"),
    [
        (OLDEST_TESTED_VERSION, "ok"),
        ((OLD_MAJOR, OLD_MINOR, 99), "ok"),
        ((3, 4, 3), "ok"),
        (NEWEST_TESTED_VERSION, "ok"),
        ((NEW_MAJOR, NEW_MINOR, NEW_PATCH + 6), "ok"),  # a newer patch counts as tested
        ((NEW_MAJOR, NEW_MINOR + 1, 0), "newer"),
        ((NEW_MAJOR + 1, 0, 0), "newer"),
        ((OLD_MAJOR - 1, 99, 99), "older"),
        ((2, 7, 5), "older"),
    ],
)
@pytest.mark.parametrize("flags", [(), ("--redact",)])
def test_version_is_compared_with_the_tested_range(
    version: tuple[int, int, int],
    state: str,
    flags: tuple[str, ...],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check, printed = _doctor(_config(tmp_path), _at(*version), capsys, *flags)
    finding = f"immich_api.{state}"
    hints = {} if state == "ok" else {"hints": [{"finding": finding, "hint": HINTS[finding]}]}
    shown = ".".join(map(str, version))
    assert check == {"state": state, "server_version": shown, **TESTED, **hints}
    assert KEY not in printed
    assert BASE_URL not in printed


def test_hint_for_a_newer_server_says_what_to_do() -> None:
    hint = HINTS["immich_api.newer"]
    assert "may still work" in hint
    assert "update cas" in hint
    assert "release notes" in hint


# --------------------------------------------------------------------------- unknown version (AC 4)


@pytest.mark.parametrize(
    ("server", "state", "hint"),
    [
        (_raise(httpx.ConnectError(f"refused {BASE_URL}")), "unreachable", "immich.url"),
        (_raise(httpx.ReadTimeout("slow")), "unreachable", "immich.url"),
        (_raise(httpx.UnsupportedProtocol(f"bad {BASE_URL}")), "error", "immich.url"),
        (_raise(httpx.InvalidURL(f"bad {BASE_URL}")), "error", "immich.url"),
        (_status(401), "error", "proxy"),
        (_status(403), "error", "proxy"),
        (_status(404), "error", "HTTP 404"),
        (_status(500), "error", "HTTP 500"),
        (_immich(lambda _r: httpx.Response(200, text="<html>")), "error", "immich.url"),
        (_immich(lambda _r: httpx.Response(302)), "error", "immich.url"),
        (_status(200, []), "error", "immich.url"),
        (_status(200, {}), "error", "immich.url"),
        (_status(200, {"major": 4, "minor": 0}), "error", "immich.url"),
        (_status(200, {"major": 4, "minor": 0, "patch": None}), "error", "immich.url"),
        (_status(200, {"major": "4", "minor": 0, "patch": 1}), "error", "immich.url"),
        (_status(200, {"major": True, "minor": 0, "patch": 1}), "error", "immich.url"),
        (_status(200, {"major": 4, "minor": -1, "patch": 1}), "error", "immich.url"),
    ],
)
def test_unknown_version_is_never_ok(
    server: _Server, state: str, hint: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check, printed = _doctor(_config(tmp_path), server, capsys)
    assert check.keys() == {"state", "hint", *TESTED}
    assert check["state"] == state
    assert hint in check["hint"]
    assert KEY not in printed
    assert BASE_URL not in printed


def test_other_modes_are_not_applicable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server = _at(*NEWEST_TESTED_VERSION)
    check, _ = _doctor(_config(tmp_path, mode="jsonl_queue"), server, capsys)
    assert check["state"] == "not_applicable"
    assert "jsonl_queue" in check["hint"]
    assert "server_version" not in check
    assert server.requests == []


# --------------------------------------------------------------------------- requests (AC 5, 7)


def test_check_sends_one_request_without_the_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _at(*NEWEST_TESTED_VERSION)
    _doctor(_config(tmp_path), server, capsys)
    [request] = _version_requests(server)
    assert request.method == "GET"
    assert request.headers["x-api-key"] == ""
    assert request.content == b""


def test_check_works_without_a_stored_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _at(*NEWEST_TESTED_VERSION)
    check, _ = _doctor(_config(tmp_path, key=None), server, capsys)
    assert check["state"] == "ok"
    assert server.sent == [("GET", VERSION_PATH)]


def test_failed_connection_is_retried_as_usual(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    answers: list[httpx.ConnectError | httpx.Response] = [
        httpx.ConnectError("refused"),
        httpx.Response(200, json=_version_body(*NEWEST_TESTED_VERSION)),
    ]

    def answer(_request: httpx.Request) -> httpx.Response:
        step = answers.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    server = _immich(answer)
    check, _ = _doctor(_config(tmp_path), server, capsys)
    assert check["state"] == "ok"
    assert len(_version_requests(server)) == 2


def test_no_request_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(mcp_server, "load_config", lambda: load_config(config))
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with patch.object(httpx.Client, "send") as send:
        assert main(["--config", str(config), "doctor"]) == 0
        reports = [json.loads(capsys.readouterr().out), mcp_server.get_doctor_report()]
    send.assert_not_called()
    assert all("immich_api" not in report["checks"] for report in reports)


# --------------------------------------------------------------------------- side effects (AC 6)


@pytest.mark.parametrize("version", [(NEW_MAJOR + 1, 0, 0), (2, 7, 5)])
def test_outside_the_range_changes_no_layer(
    version: tuple[int, int, int], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    before = evaluate_health(load_config(config)).to_dict()
    with _at(*version).patched():
        assert main(["--config", str(config), "doctor", "--probe-immich"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["overall"] == before["overall"]
    assert [layer["status"] for layer in report["layers"]] == [
        layer["status"] for layer in before["layers"]
    ]


@pytest.mark.parametrize(
    ("version", "saved"),
    [
        (NEWEST_TESTED_VERSION, BaselineStatus.LOADED),
        ((NEW_MAJOR + 1, 0, 0), BaselineStatus.LOADED),
        ((2, 7, 5), BaselineStatus.LOADED),
        (None, BaselineStatus.MISSING),  # an unreadable version is a failed check
    ],
)
def test_first_identity_baseline(
    version: tuple[int, int, int] | None,
    saved: BaselineStatus,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    cfg = load_config(config)
    server = _status(500) if version is None else _at(*version)
    # Without a Photos snapshot the exposure checks would block the baseline too.
    with patch("cloudalbumsync.health._exposure_checks", return_value={}):
        _doctor(config, server, capsys)
    assert load_baseline(cfg.state_dir).status is saved


def test_only_known_states_are_harmless() -> None:
    assert not _has_error_check({"immich_api": {"state": "newer"}})
    assert not _has_error_check({"immich_api": {"state": "older"}})
    assert _has_error_check({"immich_api": {"state": "unreachable"}})
    assert _has_error_check({"immich_api": {"state": "error"}})


# --------------------------------------------------------------------------- client and docs


def test_client_raises_where_the_property_returns_none() -> None:
    with _at(4, 0, 1).client(BASE_URL, "") as client:
        assert client.get_server_version() == client.server_version == (4, 0, 1)
    for server in (_status(500), _status(200, {"major": 4})):
        with server.client(BASE_URL, "") as client:
            with pytest.raises(ImmichApiError):
                client.get_server_version()
            assert client.server_version is None


def test_readme_names_the_tested_range() -> None:
    readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    assert f"Immich {OLD_MAJOR}.{OLD_MINOR} to {NEW_MAJOR}.{NEW_MINOR}" in readme
