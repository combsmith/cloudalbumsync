"""The scan key check of `cas doctor --probe-immich` and the last scan request in status (#182)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cloudalbumsync import credentials, mcp_server
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY, ENV_SCAN_API_KEY
from cloudalbumsync.exceptions import CredentialError, ImmichApiError
from cloudalbumsync.health import evaluate_health, render_swiftbar, run_doctor
from cloudalbumsync.immich import ImmichClient, record_immich_canary
from cloudalbumsync.library_scan import (
    SCAN_FILE,
    ScanOutcome,
    ScanRequest,
    _save_outcome,
    load_scan_request,
)
from cloudalbumsync.models import AppConfig, HealthLayerStatus, HealthReport
from cloudalbumsync.remediation import HINTS
from cloudalbumsync.sync_db import SyncStateStore
from tests.test_bridge_state import HOUR, NOW
from tests.test_immich_visibility import _health_cfg, _seen_after

BASE_URL = "https://immich.example.invalid"
ROOT = "/ext/main"
SCAN_KEY = "fake-scan"
BRIDGE_KEY = "fake-bridge"
SECRET_TEXT = "server-secret-text"
LIB_A = "aaaaaaaa-0000-4000-8000-000000000001"
LIB_B = "bbbbbbbb-0000-4000-8000-000000000002"
KEY_INFO = "GET /api/api-keys/me"
LIST = "GET /api/libraries"
NEEDED = ["library.read", "library.update"]
WARNING_OUTCOMES = {"no_key", "rejected", "not_permitted", "no_library", "several_libraries"}
OUTCOMES = get_args(ScanOutcome)
GIB = 1024**3
DISK_USAGE = SimpleNamespace(total=1000 * GIB, used=500 * GIB, free=500 * GIB)

Step = httpx.Response | Exception


def _key(*permissions: object) -> httpx.Response:
    body = {"id": LIB_B, "name": SECRET_TEXT, "permissions": list(permissions)}
    return httpx.Response(200, json=body)


def _libraries(*paths: str) -> httpx.Response:
    rows = [
        {"id": library_id, "importPaths": [path], "name": SECRET_TEXT}
        for library_id, path in zip((LIB_A, LIB_B), paths, strict=False)
    ]
    return httpx.Response(200, json=rows)


@dataclass
class Server:
    """Mock Immich that records every request sent with the scan key."""

    key: Step = field(default_factory=lambda: _key(*NEEDED))
    libraries: Step = field(default_factory=lambda: _libraries(ROOT))
    requests: list[httpx.Request] = field(default_factory=list, init=False)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers["x-api-key"] != SCAN_KEY:
            return httpx.Response(401)  # the other checks use the everyday key
        self.requests.append(request)
        step = self.key if request.url.path == "/api/api-keys/me" else self.libraries
        if isinstance(step, Exception):
            raise step
        return step

    def client(self, url: str, key: str, *, timeout_seconds: float = 30.0) -> ImmichClient:
        transport = httpx.MockTransport(self.handle)
        return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

    @property
    def targets(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.requests]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(ENV_API_KEY, BRIDGE_KEY)
    monkeypatch.setenv(ENV_SCAN_API_KEY, SCAN_KEY)
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    with (
        patch("cloudalbumsync.immich.time.sleep"),
        patch("cloudalbumsync.health.shutil.disk_usage", return_value=DISK_USAGE),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.75.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": None},
        ),
    ):
        yield


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    settings = {
        "state_dir": str(root / "state"),
        "secrets_file": str(root / "secrets.env"),
        "spool": {"dir": str(root / "spool")},
        "nas": {"host": "nas.example.invalid", "user": "archiver", "remote_path": "/volume1/p"},
        "immich": {
            "mode": "immich_api",
            "url": BASE_URL,
            "external_root": ROOT,
            "scan_after_transfer": True,
        },
        "photos": {"library_path": str(root / "P.photoslibrary"), "writeback_enabled": True},
    }
    path = root / "config.yaml"
    path.write_text(json.dumps(settings), encoding="utf-8")  # JSON is valid YAML
    path.chmod(0o600)
    return path


@pytest.fixture
def cfg(config_path: Path) -> AppConfig:
    return load_config(config_path)


def _turned_off(cfg: AppConfig) -> AppConfig:
    return replace(cfg, immich=replace(cfg.immich, scan_after_transfer=False))


def _probe(cfg: AppConfig, server: Server) -> dict[str, Any]:
    with patch("cloudalbumsync.health.ImmichClient", side_effect=server.client):
        check: dict[str, Any] = run_doctor(cfg, probe_immich=True)["checks"]["immich_scan_key"]
    return check


def _hint(code: str) -> list[dict[str, str]]:
    return [{"finding": f"immich_scan.{code}", "hint": HINTS[f"immich_scan.{code}"]}]


# --------------------------------------------------------------------------- client


def test_client_returns_only_the_permissions() -> None:
    server = Server(key=_key("library.read", "all"))
    with server.client(BASE_URL, SCAN_KEY) as client:
        assert client.get_api_key_permissions() == frozenset({"library.read", "all"})
    assert server.targets == [KEY_INFO]


@pytest.mark.parametrize(
    "body", [None, [], {}, {"permissions": None}, {"permissions": "all"}, {"permissions": [1]}]
)
def test_malformed_key_answer_raises(body: object) -> None:
    server = Server(key=httpx.Response(200, json=body))
    with server.client(BASE_URL, SCAN_KEY) as client, pytest.raises(ImmichApiError):
        client.get_api_key_permissions()


# --------------------------------------------------------------------------- key check (AC 1-4, 10)


def test_narrow_key_is_ok_without_a_hint(cfg: AppConfig) -> None:
    server = Server()
    assert _probe(cfg, server) == {"state": "ok"}
    assert server.targets == [KEY_INFO, LIST]


@pytest.mark.parametrize("permissions", [["all"], [*NEEDED, "asset.read"], ["all", *NEEDED]])
def test_broader_key_is_ok_with_a_hint(cfg: AppConfig, permissions: list[str]) -> None:
    check = _probe(cfg, Server(key=_key(*permissions)))
    assert check == {"state": "ok", "hints": _hint("broad_key")}
    assert not _has_error_check({"immich_scan_key": check})


@pytest.mark.parametrize(
    ("permissions", "missing"),
    [
        (["library.read"], ["library.update"]),
        (["library.update", "asset.read"], ["library.read"]),
        ([], NEEDED),
    ],
)
def test_missing_permission_is_named(
    cfg: AppConfig, permissions: list[str], missing: list[str]
) -> None:
    server = Server(key=_key(*permissions))
    assert _probe(cfg, server) == {
        "state": "missing_permission",
        "missing": missing,
        "hints": _hint("missing_permission"),
    }
    assert server.targets == [KEY_INFO]


@pytest.mark.parametrize(
    ("answers", "state"),
    [
        ({"key": httpx.Response(401, text=SECRET_TEXT)}, "rejected"),
        ({"libraries": httpx.Response(401)}, "rejected"),
        ({"libraries": httpx.Response(403, text=SECRET_TEXT)}, "not_admin"),
        ({"key": _key("all"), "libraries": httpx.Response(403)}, "not_admin"),
        ({"libraries": _libraries()}, "no_library"),
        ({"libraries": _libraries("/other")}, "no_library"),
        ({"libraries": _libraries(ROOT, ROOT)}, "several_libraries"),
        ({"key": httpx.ConnectError(SECRET_TEXT)}, "unreachable"),
        ({"libraries": httpx.ReadTimeout(SECRET_TEXT)}, "unreachable"),
        ({"key": httpx.Response(403)}, "error"),
        ({"key": httpx.Response(404)}, "error"),
        ({"key": httpx.Response(200, text="<html>")}, "error"),
        ({"libraries": httpx.Response(503)}, "error"),
        ({"libraries": httpx.Response(200, json={})}, "error"),
        ({"key": httpx.LocalProtocolError(SECRET_TEXT)}, "error"),
        ({"key": httpx.UnsupportedProtocol(SECRET_TEXT)}, "error"),
        ({"key": httpx.InvalidURL(SECRET_TEXT)}, "error"),
    ],
)
def test_problem_states(cfg: AppConfig, answers: dict[str, Step], state: str) -> None:
    server = Server(**answers)
    check = _probe(cfg, server)
    assert check == {"state": state, "hints": _hint(state)}
    assert set(server.targets) <= {KEY_INFO, LIST}
    assert _has_error_check({"immich_scan_key": check})


@pytest.mark.parametrize("error", [None, CredentialError(SECRET_TEXT), OSError(SECRET_TEXT)])
def test_no_usable_key(cfg: AppConfig, error: Exception | None) -> None:
    server = Server()
    lookup = MagicMock(return_value=None, side_effect=error)
    with patch("cloudalbumsync.library_scan.resolve_scan_api_key", lookup):
        assert _probe(cfg, server) == {"state": "no_key", "hints": _hint("no_key")}
    assert server.requests == []


def test_key_that_cannot_be_a_header(cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_SCAN_API_KEY, f"{SCAN_KEY}-\u20ac")
    assert _probe(cfg, Server())["state"] == "error"


def test_setting_off_is_not_applicable(cfg: AppConfig) -> None:
    server = Server()
    with patch("cloudalbumsync.library_scan.resolve_scan_api_key") as lookup:
        check = _probe(_turned_off(cfg), server)
    assert check == {"state": "not_applicable", "hints": _hint("not_applicable")}
    lookup.assert_not_called()
    assert server.requests == []
    assert not _has_error_check({"immich_scan_key": check})


def test_no_request_without_the_flag_or_from_mcp(
    config_path: Path, cfg: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    _save_outcome(cfg.state_dir, "rejected")
    with (
        patch.object(httpx.Client, "send") as send,
        patch.object(mcp_server, "load_config", return_value=cfg),
    ):
        assert main(["--config", str(config_path), "doctor"]) == 0
        reports = [
            json.loads(capsys.readouterr().out),
            mcp_server.get_doctor_report(),
            mcp_server.get_health_status(),
        ]
    send.assert_not_called()
    for report in reports:
        assert "immich_scan_key" not in report["checks"]
        assert report["checks"]["last_scan_request"]["outcome"] == "rejected"


@pytest.mark.parametrize("flags", [(), ("--redact",)])
def test_doctor_output_holds_nothing_private(
    config_path: Path, cfg: AppConfig, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    _save_outcome(cfg.state_dir, "no_library")
    server = Server(key=_key("all"), libraries=_libraries(ROOT, ROOT))
    with patch("cloudalbumsync.health.ImmichClient", side_effect=server.client):
        assert main(["--config", str(config_path), "doctor", "--probe-immich", *flags]) == 0
    out, err = capsys.readouterr()
    checks = json.loads(out)["checks"]
    assert checks["immich_scan_key"]["state"] == "several_libraries"
    assert checks["last_scan_request"]["hints"] == _hint("no_library")
    for private in (SCAN_KEY, SECRET_TEXT, LIB_A, LIB_B, ROOT, "immich.example.invalid"):
        assert private not in out + err


# --------------------------------------------------------------------------- reader (AC 9)


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_reader_returns_what_the_writer_saved(tmp_path: Path, outcome: ScanOutcome) -> None:
    with patch("cloudalbumsync.library_scan.time.time", return_value=NOW):
        _save_outcome(tmp_path.resolve(), outcome)
    record = load_scan_request(tmp_path.resolve())
    assert record == ScanRequest(outcome, float(int(NOW)))
    assert record.needs_attention == (outcome in WARNING_OUTCOMES)


GOOD = {"time": "2026-12-23T00:00:00Z", "outcome": "queued"}


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[]",
        "null",
        "[" * 100_000,
        "\ufeff{}",
        json.dumps({"outcome": "queued"}),
        json.dumps({"time": GOOD["time"]}),
        json.dumps({**GOOD, "outcome": SECRET_TEXT}),
        json.dumps({**GOOD, "outcome": ["queued"]}),
        json.dumps({**GOOD, "time": "yesterday"}),
        json.dumps({**GOOD, "time": "2026-12-23T00:00:00"}),
        json.dumps({**GOOD, "time": "0001-01-01T00:00:00+14:00"}),
        json.dumps({**GOOD, "time": 1.0}),
        json.dumps({**GOOD, "time": None}),
        json.dumps({**GOOD, "padding": "x" * 100_000}),
    ],
)
def test_damaged_record_leaves_the_status_unchanged(cfg: AppConfig, content: str) -> None:
    expected = evaluate_health(_turned_off(cfg), now_ts=NOW)
    assert evaluate_health(cfg, now_ts=NOW) == expected  # no record yet
    cfg.state_dir.mkdir(exist_ok=True)
    (cfg.state_dir / SCAN_FILE).write_text(content, encoding="utf-8")
    assert load_scan_request(cfg.state_dir) is None
    assert evaluate_health(cfg, now_ts=NOW) == expected
    assert "last_scan_request" not in run_doctor(cfg)["checks"]


def test_unreadable_record_is_ignored(cfg: AppConfig) -> None:
    target = cfg.state_dir / "other.json"
    target.parent.mkdir()
    target.write_text(json.dumps(GOOD), encoding="utf-8")
    (cfg.state_dir / SCAN_FILE).symlink_to(target)
    assert load_scan_request(cfg.state_dir) is None
    (cfg.state_dir / SCAN_FILE).unlink()
    (cfg.state_dir / SCAN_FILE).mkdir()
    assert load_scan_request(cfg.state_dir) is None


# --------------------------------------------------------------------------- status (AC 5, 6, 8-10)


def _save(cfg: AppConfig, outcome: str, *, at: float) -> None:
    cfg.state_dir.mkdir(exist_ok=True)
    when = datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = json.dumps({"time": when, "outcome": outcome})
    (cfg.state_dir / SCAN_FILE).write_text(record, encoding="utf-8")


def _bridge_layer(report: HealthReport) -> HealthLayerStatus:
    return next(layer for layer in report.layers if layer.layer == "bridge")


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_bridge_layer_shows_outcome_and_age(cfg: AppConfig, outcome: str) -> None:
    now = float(int(NOW))
    _save(cfg, outcome, at=now - 3 * HOUR)
    report = evaluate_health(cfg, now_ts=now)
    layer = _bridge_layer(report)
    assert f"; scan request: {outcome}, 3.0 h ago; Immich canary" in layer.summary
    assert layer.status == ("warn" if outcome in WARNING_OUTCOMES else "ok")
    expected = {"outcome": outcome, "age_seconds": 3 * HOUR}
    assert layer.details["last_scan_request"] == expected
    assert report.checks["last_scan_request"] == expected
    assert f"scan request: {outcome}, 3.0 h ago" in render_swiftbar(report)


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_doctor_adds_the_hint_and_is_not_failed_by_history(cfg: AppConfig, outcome: str) -> None:
    _save(cfg, outcome, at=NOW)
    check = run_doctor(cfg)["checks"]["last_scan_request"]
    assert check.get("hints", []) == ([] if outcome == "queued" else _hint(outcome))
    assert not _has_error_check({"last_scan_request": check})


def test_clock_set_back_gives_no_negative_age(cfg: AppConfig) -> None:
    _save(cfg, "queued", at=NOW + HOUR)
    layer = _bridge_layer(evaluate_health(cfg, now_ts=NOW))
    assert layer.details["last_scan_request"]["age_seconds"] == 0.0


def test_setting_off_ignores_the_record(cfg: AppConfig) -> None:
    off = _turned_off(cfg)
    before = evaluate_health(off, now_ts=NOW)
    _save(cfg, "rejected", at=NOW)
    assert evaluate_health(off, now_ts=NOW) == before
    assert "last_scan_request" not in run_doctor(off)["checks"]


def test_free_disk_change_leaves_the_status_unchanged(cfg: AppConfig) -> None:
    """Full-report comparisons must not depend on the free space of the test machine."""
    reports = []
    for free_gib in (100, 50):
        disk = SimpleNamespace(f_frsize=GIB, f_blocks=200, f_bfree=free_gib, f_bavail=free_gib)
        with patch("os.statvfs", return_value=disk):  # what shutil.disk_usage reads
            reports.append(evaluate_health(cfg, now_ts=NOW))
    spools = [next(la for la in report.layers if la.layer == "spool") for report in reports]
    assert [spool.details["free_gb"] for spool in spools] == [DISK_USAGE.free / GIB] * 2
    assert reports[0] == reports[1]


@pytest.mark.parametrize("outcome", ["queued", "rejected"])
def test_warnings_come_first_in_the_summary(cfg: AppConfig, outcome: str) -> None:
    """SwiftBar cuts the text, so good news must not push a canary warning out."""
    SyncStateStore(cfg.state_dir)
    record_immich_canary(
        cfg.state_dir, offline=(0, False), live_count=0, matched_count=0, synced_count=1
    )
    _save(cfg, outcome, at=NOW)
    summary = _bridge_layer(evaluate_health(cfg, now_ts=NOW)).summary
    scan_first = summary.index("scan request") < summary.index("Immich canary")
    assert scan_first == (outcome == "rejected")


@pytest.mark.parametrize("enabled", [True, False])
def test_hourly_scan_hint_only_while_the_setting_is_off(tmp_path: Path, enabled: bool) -> None:
    base = _health_cfg(tmp_path, _seen_after(5 * HOUR))
    cfg = replace(base, immich=replace(base.immich, scan_after_transfer=enabled))
    with patch("cloudalbumsync.health.time.time", return_value=NOW):
        check = run_doctor(cfg)["checks"]["new_photo_delay"]
    assert ("hints" in check) == (not enabled)


# --------------------------------------------------------------------------- sandbox (AC 11)


def test_sandbox_shows_a_constant_successful_request(capsys: pytest.CaptureFixture[str]) -> None:
    first, second = (evaluate_health(sandbox=True, now_ts=t) for t in (NOW, 1.0))
    layer = _bridge_layer(first)
    assert layer == _bridge_layer(second)
    assert layer.status == "ok"
    assert layer.details["last_scan_request"] == {"outcome": "queued", "age_seconds": 300.0}
    assert first.checks["last_scan_request"] == layer.details["last_scan_request"]
    assert main(["status", "--sandbox"]) == 0
    assert "scan request: queued, 5 min ago" in capsys.readouterr().out
