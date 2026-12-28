"""Immich is asked to scan the matching library after a transfer that completed photos (#181)."""

from __future__ import annotations

import json
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cloudalbumsync import credentials
from cloudalbumsync.cli import _fetch_bridge_records, main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.credentials import ENV_API_KEY, ENV_SCAN_API_KEY
from cloudalbumsync.exceptions import (
    CredentialError,
    ImmichApiError,
    TransferError,
    UnsafePathError,
)
from cloudalbumsync.immich import ImmichClient, ImmichLibrary
from cloudalbumsync.library_scan import SCAN_FILE, find_library
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.pause import save_pause
from cloudalbumsync.power import PowerState
from tests.run_slot_holder import holder_process

BASE_URL = "https://immich.example.invalid"
ROOT = "/usr/src/app/external/photos"  # `immich.external_root` of the starter config
LIB_A = "aaaaaaaa-0000-4000-8000-000000000001"
LIB_B = "bbbbbbbb-0000-4000-8000-000000000002"
SCAN_KEY = "fake-scan"
BRIDGE_KEY = "fake-bridge"
SECRET_TEXT = "server-secret-text"
LIST = "GET /api/libraries"
SCAN_A = f"POST /api/libraries/{LIB_A}/scan"
COMMANDS = ("sync", "flush", "transfer")

Step = httpx.Response | Exception


def _library(library_id: str, *paths: str) -> dict[str, Any]:
    return {"id": library_id, "importPaths": list(paths), "name": SECRET_TEXT, "ownerId": "x"}


@dataclass
class Server:
    """Mock Immich: records each request and answers from `libraries` and `scan`."""

    libraries: Step = field(
        default_factory=lambda: httpx.Response(200, json=[_library(LIB_A, ROOT)])
    )
    scan: Step = field(default_factory=lambda: httpx.Response(204))
    requests: list[httpx.Request] = field(default_factory=list, init=False)
    clients: list[ImmichClient] = field(default_factory=list, init=False)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/api/search/metadata":
            return httpx.Response(200, json={"assets": {"items": [], "nextPage": None}})
        step = self.scan if request.url.path.endswith("/scan") else self.libraries
        if isinstance(step, Exception):
            raise step
        return step

    def client(self, url: str, key: str, *, timeout_seconds: float = 30.0) -> ImmichClient:
        transport = httpx.MockTransport(self.handle)
        client = ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)
        self.clients.append(client)
        return client

    @property
    def targets(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.requests]


@pytest.fixture(autouse=True)
def _no_retry_waits() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep"):
        yield


# --------------------------------------------------------------------------- client (AC 1, 2)


def test_list_libraries_returns_only_ids_and_import_paths() -> None:
    server = Server(httpx.Response(200, json=[_library(LIB_A, "/a", "/b"), _library(LIB_B)]))
    with server.client(BASE_URL, SCAN_KEY) as client:
        assert client.list_libraries() == [
            ImmichLibrary(LIB_A, ("/a", "/b")),
            ImmichLibrary(LIB_B, ()),
        ]
    assert server.targets == [LIST]


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"libraries": []},
        ["x"],
        [{"importPaths": []}],
        [{"id": 1, "importPaths": []}],
        [{"id": LIB_A}],
        [{"id": LIB_A, "importPaths": None}],
        [{"id": LIB_A, "importPaths": "/a"}],
        [{"id": LIB_A, "importPaths": ["/a", 1]}],
        [_library(LIB_A, "/a"), None],
    ],
)
def test_malformed_library_list_raises(body: object) -> None:
    server = Server(httpx.Response(200, json=body))
    with server.client(BASE_URL, SCAN_KEY) as client, pytest.raises(ImmichApiError):
        client.list_libraries()


def test_empty_204_is_a_success_only_for_the_scan() -> None:
    server = Server(httpx.Response(204))
    with server.client(BASE_URL, SCAN_KEY) as client:
        client.request_library_scan(LIB_A)
        with pytest.raises(ImmichApiError):
            client.list_libraries()
        with pytest.raises(ImmichApiError):
            client.list_albums()
    assert server.targets[0] == SCAN_A
    assert server.requests[0].content == b""


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200),
        httpx.Response(200, json=None),
        httpx.Response(200, json={}),
        httpx.Response(302, headers={"Location": "https://other.example.invalid/"}),
        httpx.Response(429),
        httpx.Response(503),
        httpx.ReadTimeout("x"),
    ],
)
def test_other_scan_answer_raises_and_is_sent_once(answer: Step) -> None:
    server = Server(scan=answer)
    with server.client(BASE_URL, SCAN_KEY) as client, pytest.raises(ImmichApiError):
        client.request_library_scan(LIB_A)
    assert server.targets == [SCAN_A]


@pytest.mark.parametrize("bad", ["", "x", "../users/me", f"{LIB_A}\n", f" {LIB_A}", f"{LIB_A}/x"])
def test_unusable_library_id_never_reaches_the_url(bad: str) -> None:
    server = Server()
    with server.client(BASE_URL, SCAN_KEY) as client, pytest.raises(ImmichApiError):
        client.request_library_scan(bad)
    assert server.requests == []


# --------------------------------------------------------------------------- matching (AC 3)

NFC, NFD = "/ext/Caf\u00e9", "/ext/Cafe\u0301"


@pytest.mark.parametrize(
    ("root", "libraries", "expected"),
    [
        ("/ext/main", {LIB_A: ["/ext/main"]}, LIB_A),
        ("/ext/main/", {LIB_A: ["/ext/main"]}, LIB_A),
        ("/ext/main", {LIB_A: ["/ext/main/"]}, LIB_A),
        ("/ext/main", {LIB_A: ["/ext"]}, LIB_A),
        ("/ext/main", {LIB_A: ["/"]}, LIB_A),
        ("/", {LIB_A: ["/"]}, LIB_A),
        (NFC, {LIB_A: [NFD]}, LIB_A),
        (NFD, {LIB_A: [f"{NFC}/"]}, LIB_A),
        ("/ext/main", {LIB_A: ["/other", "/ext/main"]}, LIB_A),
        ("/ext/main", {LIB_A: ["/ext"], LIB_B: ["/ext/main"]}, LIB_B),
        ("/ext/main", {LIB_A: ["/ext/main/", "/"], LIB_B: ["/ext"]}, LIB_A),
        # The same path twice in one library is not a second library.
        ("/ext/main", {LIB_A: ["/ext/main", "/ext/main/"]}, LIB_A),
        # A shorter tie does not matter when one library matches better.
        ("/ext/a/b", {LIB_A: ["/ext", "/ext/a"], LIB_B: ["/ext"]}, LIB_A),
        ("/ext/main", {}, "no_library"),
        ("/ext/main", {LIB_A: []}, "no_library"),
        ("/ext/main", {LIB_A: ["/ext/main/2026"]}, "no_library"),
        ("/ext/main2", {LIB_A: ["/ext/main"]}, "no_library"),
        ("/ext/main", {LIB_A: ["", ".", "ext"]}, "no_library"),
        ("/ext/main", {LIB_A: ["/ext/Main"]}, "no_library"),
        ("/ext/main", {LIB_A: ["/ext"], LIB_B: ["/ext/"]}, "several_libraries"),
        (NFC, {LIB_A: [NFC], LIB_B: [NFD]}, "several_libraries"),
    ],
)
def test_library_with_the_longest_matching_import_path(
    root: str, libraries: dict[str, list[str]], expected: str
) -> None:
    rows = [ImmichLibrary(key, tuple(paths)) for key, paths in libraries.items()]
    for ordered in (rows, rows[::-1]):
        found = find_library(ordered, root)
        assert (found.id if isinstance(found, ImmichLibrary) else found) == expected


# --------------------------------------------------------------------------- the commands


@dataclass
class Cas:
    """Runs `cas` with the other phases mocked and the library requests sent to `server`."""

    cfg_path: Path
    server: Server
    mocks: dict[str, MagicMock]
    events: list[str] = field(default_factory=list)

    def __call__(self, *argv: str) -> int:
        return main(["--config", str(self.cfg_path), *argv])

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)

    @property
    def record_path(self) -> Path:
        return self.cfg.state_dir / SCAN_FILE

    def outcome(self) -> str:
        record = json.loads(self.record_path.read_text(encoding="utf-8"))
        assert set(record) == {"time", "outcome"}
        return str(record["outcome"])

    def configure(self, old: str, new: str) -> None:
        text = self.cfg_path.read_text(encoding="utf-8")
        assert old in text
        self.cfg_path.write_text(text.replace(old, new), encoding="utf-8")

    def assert_nothing_requested(self) -> None:
        assert self.server.clients == []
        assert not self.record_path.exists()


@pytest.fixture
def cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cas]:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary"))
        .replace("~/.config/cloudalbumsync/secrets.env", str(root / "secrets.env"))
        .replace("scan_after_transfer: false", "scan_after_transfer: true"),
        encoding="utf-8",
    )
    path.chmod(0o600)
    monkeypatch.setenv(ENV_API_KEY, BRIDGE_KEY)
    monkeypatch.setenv(ENV_SCAN_API_KEY, SCAN_KEY)
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    targets = {
        "preflight": "cli.check_osxphotos_cli",
        "schema": "cli.verify_photos_library_schema",
        "snapshot": "cli.refresh_photos_snapshot",
        "spool": "cli.run_spool_export",
        "transfer": "cli.run_transfer",
        "bridge": "cli._run_bridge_phase",
        "notify": "cli.send_notification",
        "client": "library_scan.ImmichClient",
    }
    patchers = {name: patch(f"cloudalbumsync.{target}") for name, target in targets.items()}
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    run = Cas(path, Server(), mocks)

    def bridge(*_args: object, **_kwargs: object) -> BridgeRunResult:
        run.events += [*run.server.targets, "bridge"]
        assert all(client._client.is_closed for client in run.server.clients)
        return BridgeRunResult("ok")

    mocks["schema"].return_value = {"library_uuid": "LIB"}
    mocks["spool"].return_value = SpoolRunResult("ok")
    mocks["transfer"].return_value = TransferRunResult(
        "ok", files_transferred=2, synced_uuids_updated=1
    )
    mocks["bridge"].side_effect = bridge
    mocks["client"].side_effect = lambda *args, **kwargs: run.server.client(*args, **kwargs)
    yield run
    for patcher in patchers.values():
        patcher.stop()


@pytest.mark.parametrize("command", COMMANDS)
def test_one_scan_is_requested_between_transfer_and_bridge(
    cas: Cas, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert cas(command) == 0
    assert cas.server.targets == [LIST, SCAN_A]
    assert cas.events == ([] if command == "transfer" else [LIST, SCAN_A, "bridge"])
    assert [request.headers["x-api-key"] for request in cas.server.requests] == [SCAN_KEY] * 2
    assert cas.outcome() == "queued"
    assert stat.S_IMODE(cas.record_path.stat().st_mode) == 0o600
    assert "library scan" not in capsys.readouterr().err


@pytest.mark.parametrize("command", COMMANDS)
def test_json_output_is_the_same_with_the_setting_off(
    cas: Cas, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert cas(command) == 0
    with_scan = capsys.readouterr().out
    cas.configure("scan_after_transfer: true", "scan_after_transfer: false")
    assert cas(command) == 0
    assert capsys.readouterr().out == with_scan


@pytest.mark.parametrize("command", COMMANDS)
def test_setting_off_sends_nothing_and_looks_up_no_key(cas: Cas, command: str) -> None:
    cas.configure("scan_after_transfer: true", "scan_after_transfer: false")
    with patch("cloudalbumsync.library_scan.resolve_scan_api_key") as lookup:
        assert cas(command) == 0
    lookup.assert_not_called()
    cas.assert_nothing_requested()


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    "result",
    [TransferRunResult("empty_spool"), TransferRunResult("ok", files_transferred=5)],
    ids=["empty_spool", "only_incomplete_photos"],
)
def test_transfer_without_a_completed_photo(
    cas: Cas, command: str, result: TransferRunResult
) -> None:
    cas.mocks["transfer"].return_value = result
    assert cas(command) == 0
    cas.assert_nothing_requested()


@pytest.mark.parametrize("command", COMMANDS)
def test_failed_transfer(cas: Cas, command: str) -> None:
    cas.mocks["transfer"].side_effect = TransferError("x")
    assert cas(command) == 1
    cas.assert_nothing_requested()


@pytest.mark.parametrize("command", COMMANDS)
def test_dry_run(cas: Cas, command: str) -> None:
    assert cas(command, "--dry-run") == 0
    cas.assert_nothing_requested()


@pytest.mark.parametrize("command", ["export", "bridge"])
def test_commands_without_a_transfer(cas: Cas, command: str) -> None:
    assert cas(command) == 0
    cas.assert_nothing_requested()


@pytest.mark.parametrize("command", ["sync", "flush"])
def test_paused_run(cas: Cas, command: str) -> None:
    save_pause(cas.cfg.state_dir, now_ts=1.0, hours=None)
    assert cas(command) == 0
    cas.mocks["transfer"].assert_not_called()
    cas.assert_nothing_requested()


def test_flush_that_finds_another_profile_running(cas: Cas, run_slot_path: Path) -> None:
    with holder_process(run_slot_path):
        assert cas("flush") == 0
    cas.assert_nothing_requested()


def test_sync_held_to_flushing_only_still_scans(cas: Cas, power_state: MagicMock) -> None:
    power_state.return_value = PowerState("battery", "off")
    assert cas("sync") == 0
    cas.mocks["spool"].assert_not_called()
    assert cas.events == [LIST, SCAN_A, "bridge"]


# --------------------------------------------------------------------------- problems (AC 6, 7, 8)


def _status(code: int) -> httpx.Response:
    return httpx.Response(code, text=SECRET_TEXT)


def _libraries(*rows: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json=list(rows))


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    ("answers", "outcome", "scans"),
    [
        ({"libraries": _status(401)}, "rejected", 0),
        ({"scan": _status(401)}, "rejected", 1),
        ({"libraries": _status(403)}, "not_permitted", 0),
        ({"scan": _status(403)}, "not_permitted", 1),
        ({"libraries": _libraries()}, "no_library", 0),
        ({"libraries": _libraries(_library(LIB_A, "/other"))}, "no_library", 0),
        (
            {"libraries": _libraries(_library(LIB_A, ROOT), _library(LIB_B, ROOT))},
            "several_libraries",
            0,
        ),
        ({"libraries": httpx.ConnectError(SECRET_TEXT)}, "unreachable", 0),
        ({"scan": httpx.ReadTimeout(SECRET_TEXT)}, "unreachable", 1),
        ({"libraries": httpx.LocalProtocolError(SECRET_TEXT)}, "failed", 0),
        ({"libraries": httpx.UnsupportedProtocol(SECRET_TEXT)}, "failed", 0),
        ({"libraries": httpx.InvalidURL(SECRET_TEXT)}, "failed", 0),
        ({"libraries": RuntimeError(SECRET_TEXT)}, "failed", 0),
        ({"libraries": _status(200)}, "failed", 0),
        ({"libraries": _status(503)}, "failed", 0),
        ({"libraries": _libraries(_library(SECRET_TEXT, ROOT))}, "failed", 0),
        ({"scan": _status(500)}, "failed", 1),
        ({"scan": _status(200)}, "failed", 1),
    ],
)
def test_problem_is_recorded_and_changes_nothing_else(
    cas: Cas,
    capsys: pytest.CaptureFixture[str],
    command: str,
    answers: dict[str, Step],
    outcome: str,
    scans: int,
) -> None:
    assert cas(command) == 0
    expected_out = capsys.readouterr().out
    cas.server = Server(**answers)
    cas.events.clear()
    assert cas(command) == 0
    out, err = capsys.readouterr()
    assert out == expected_out
    assert cas.outcome() == outcome
    assert sum(target.endswith("/scan") for target in cas.server.targets) == scans
    assert command == "transfer" or cas.events[-1] == "bridge"
    _assert_one_safe_warning(cas, err)


def _assert_one_safe_warning(cas: Cas, err: str) -> None:
    lines = [line for line in err.splitlines() if "library scan" in line]
    assert len(lines) == 1
    assert lines[0].startswith("WARN: library scan")
    assert "Traceback" not in err
    private = (SCAN_KEY, BRIDGE_KEY, SECRET_TEXT, "example.invalid", ROOT, LIB_A)
    for text in (*private, str(cas.cfg.state_dir)):
        assert text not in err


@pytest.mark.parametrize(
    "error",
    [
        None,
        CredentialError(SECRET_TEXT),
        UnsafePathError(SECRET_TEXT),
        PermissionError(SECRET_TEXT),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, SECRET_TEXT),
    ],
    ids=lambda error: type(error).__name__,
)
def test_no_usable_key_sends_nothing(
    cas: Cas, capsys: pytest.CaptureFixture[str], error: Exception | None
) -> None:
    lookup = MagicMock(return_value=None, side_effect=error)
    with patch("cloudalbumsync.library_scan.resolve_scan_api_key", lookup):
        assert cas("flush") == 0
    assert cas.server.clients == []
    assert cas.outcome() == "no_key"
    assert cas.events == ["bridge"]
    _assert_one_safe_warning(cas, capsys.readouterr().err)


def test_bridge_key_is_never_used_instead(cas: Cas, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_SCAN_API_KEY)
    assert cas("flush") == 0
    assert cas.server.clients == []
    assert cas.outcome() == "no_key"


def test_key_that_cannot_be_sent(
    cas: Cas, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_SCAN_API_KEY, f"{SCAN_KEY}-\u20ac")
    assert cas("flush") == 0
    assert cas.server.requests == []
    assert cas.outcome() == "failed"
    _assert_one_safe_warning(cas, capsys.readouterr().err)


@pytest.mark.parametrize("answer", [httpx.Response(204), _status(403)])
def test_record_that_cannot_be_written_only_warns(
    cas: Cas, capsys: pytest.CaptureFixture[str], answer: httpx.Response
) -> None:
    cas.record_path.mkdir(parents=True)  # `os.replace` cannot put a file over a directory
    cas.server.scan = answer
    assert cas("flush") == 0
    assert cas.events == [LIST, SCAN_A, "bridge"]
    err = capsys.readouterr().err
    _assert_one_safe_warning(cas, err)
    assert SCAN_FILE in err


def test_unsafe_state_folder_only_warns(cas: Cas, capsys: pytest.CaptureFixture[str]) -> None:
    with patch("cloudalbumsync.library_scan.PinnedDir", side_effect=UnsafePathError(SECRET_TEXT)):
        assert cas("flush") == 0
    _assert_one_safe_warning(cas, capsys.readouterr().err)


def test_the_other_requests_use_only_the_bridge_key(cas: Cas) -> None:
    """The bridge reads Immich after the scan, through its own client with its own key."""
    bridge_server = Server(httpx.Response(200, json=[]))
    cas.cfg.state_dir.mkdir()
    (cas.cfg.state_dir / "export.db").touch()

    def bridge(cfg: AppConfig, **_kwargs: object) -> BridgeRunResult:
        _fetch_bridge_records(cfg)
        return BridgeRunResult("ok")

    cas.mocks["bridge"].side_effect = bridge
    with (
        patch("cloudalbumsync.cli.ImmichClient", side_effect=bridge_server.client),
        patch("cloudalbumsync.cli.ExportDbPathIndex"),
    ):
        assert cas("flush") == 0
    assert {request.headers["x-api-key"] for request in bridge_server.requests} == {BRIDGE_KEY}
    assert not any("/libraries" in target for target in bridge_server.targets)
    assert {request.headers["x-api-key"] for request in cas.server.requests} == {SCAN_KEY}
