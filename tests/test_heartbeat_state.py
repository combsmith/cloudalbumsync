"""A missed ping goes out with the next run, and `cas doctor` shows the heartbeat state (#140)."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.credentials import HEARTBEAT_URL_VARS
from cloudalbumsync.exceptions import CredentialError, TransferError, UnsafePathError
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.heartbeat import Heartbeat, HeartbeatCommand, PingResult, send_heartbeat
from cloudalbumsync.heartbeat_state import (
    MAX_RECORD_BYTES,
    HeartbeatRecord,
    clear_record,
    discard_unsent,
    load_record,
    record_file,
    save_record,
)
from cloudalbumsync.lock import RunLock
from cloudalbumsync.mcp_server import get_doctor_report
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    HealthReport,
    MonitoringProvider,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.pause import save_pause
from cloudalbumsync.remediation import HINTS

NOW = 1_800_000_000.0
HOUR = 3600.0
TOKEN = "fake-check-token"
HOST = "ping.example.invalid"
SENT = PingResult("sent")
TIMEOUT = PingResult("unsent", "timeout")
NOT_FOUND = PingResult("rejected", "check not found")
SKIPPED = PingResult("skipped")
COMMANDS: tuple[HeartbeatCommand, ...] = ("sync", "flush")
OTHER: dict[str, HeartbeatCommand] = {"sync": "flush", "flush": "sync"}


def _url(command: str) -> str:
    return f"https://{HOST}/{TOKEN}-{command}"


def _time(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def _record(
    command: HeartbeatCommand = "sync", result: PingResult = TIMEOUT, *, at: float = NOW
) -> HeartbeatRecord:
    heartbeat = Heartbeat(
        "warn", command, reason=None, warn_layers=("bridge", "freshness"), finished_at=_time(at)
    )
    return HeartbeatRecord.create(result, heartbeat, now_ts=at)


# --------------------------------------------------------------------------- record files


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    return tmp_path.resolve() / "state"


@pytest.mark.parametrize("command", COMMANDS)
def test_unsent_record_round_trip(state_dir: Path, command: HeartbeatCommand) -> None:
    record = _record(command)
    save_record(state_dir, command, record)
    path = state_dir / f"heartbeat_{command}.json"
    assert os.listdir(state_dir) == [path.name]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "time": "2027-01-15T08:00:00Z",
        "outcome": "unsent",
        "detail": "timeout",
        "payload": record.heartbeat.payload() if record.heartbeat else None,
    }
    assert load_record(state_dir, command, now_ts=NOW) == record
    assert load_record(state_dir, OTHER[command], now_ts=NOW) is None


@pytest.mark.parametrize("result", [SENT, SKIPPED, NOT_FOUND, PingResult("rejected", "HTTP 404")])
def test_only_an_unsent_record_has_a_payload(state_dir: Path, result: PingResult) -> None:
    save_record(state_dir, "sync", _record(result=result))
    raw = json.loads((state_dir / record_file("sync")).read_text(encoding="utf-8"))
    assert raw == {
        "time": "2027-01-15T08:00:00Z",
        "outcome": result.outcome,
        "detail": result.detail,
    }
    loaded = load_record(state_dir, "sync", now_ts=NOW)
    assert loaded is not None
    assert (loaded.result, loaded.heartbeat) == (result, None)


@pytest.mark.parametrize(
    "heartbeat",
    [
        Heartbeat("ok", "sync", finished_at=_time(NOW)),
        Heartbeat("held", "sync", reason="paused_user", finished_at=_time(NOW)),
        Heartbeat("fail", "sync", "transfer", "nas_transfer_failed", finished_at=_time(NOW)),
        Heartbeat("fail", "sync", reason="unexpected_error", finished_at=_time(NOW)),
    ],
    ids=lambda heartbeat: heartbeat.status,
)
def test_rebuilt_payload_is_the_original(state_dir: Path, heartbeat: Heartbeat) -> None:
    save_record(state_dir, "sync", HeartbeatRecord.create(TIMEOUT, heartbeat, now_ts=NOW))
    loaded = load_record(state_dir, "sync", now_ts=NOW + HOUR)
    assert loaded is not None
    assert loaded.heartbeat is not None
    assert loaded.heartbeat.payload() == heartbeat.payload()


@pytest.mark.parametrize(
    "result",
    [
        PingResult("unsent", detail)
        for detail in ("HTTP 503", "HTTP 429", "rate limited", "connection failed")
    ],
    ids=lambda result: result.detail,
)
def test_every_retryable_result_keeps_its_payload(state_dir: Path, result: PingResult) -> None:
    save_record(state_dir, "sync", _record(result=result))
    assert load_record(state_dir, "sync", now_ts=NOW) == _record(result=result)


def _edit(state_dir: Path, **changes: object) -> None:
    """Change fields of a saved record; `payload_x` changes the field `x` of its payload."""
    save_record(state_dir, "sync", _record())
    path = state_dir / record_file("sync")
    raw = json.loads(path.read_text(encoding="utf-8"))
    for key, value in changes.items():
        target = raw["payload"] if key.startswith("payload_") else raw
        target[key.removeprefix("payload_")] = value
    path.write_text(json.dumps(raw), encoding="utf-8")


@pytest.mark.parametrize(
    "change",
    [
        {"time": None},
        {"time": "yesterday"},
        {"time": "2027-01-15T08:00:00"},
        {"time": "2027-01-15T08:00:01Z"},
        {"outcome": "delivered"},
        {"outcome": []},
        {"outcome": "sent", "detail": "HTTP 503"},
        {"outcome": "skipped", "detail": "timeout"},
        {"outcome": "unsent", "detail": "HTTP 404"},
        {"outcome": "rejected", "detail": "HTTP 503"},
        {"detail": _url("sync")},
        {"detail": "check not found"},
        {"detail": "HTTP 5031"},
        {"detail": "HTTP 503\n"},
        {"detail": None},
        {"payload": None},
        {"payload": [1]},
        {"payload_schema": 2},
        {"payload_schema": True},
        {"payload_status": "start"},
        {"payload_status": "Summer album"},
        {"payload_status": {}},
        {"payload_command": "flush"},
        {"payload_command": "bridge"},
        {"payload_layer": "freshness"},
        {"payload_layer": ["spool"]},
        {"payload_reason": "Summer album"},
        {"payload_reason": "unknown"},
        {"payload_reason": ["tcc_denied"]},
        {"payload_warn_layers": None},
        {"payload_warn_layers": "spool"},
        {"payload_warn_layers": ["Summer album"]},
        {"payload_warn_layers": [["spool"]]},
        {"payload_warn_layers": ["spool"] * 2},
        {"payload_finished_at": None},
        {"payload_finished_at": "2027-01-15T08:00:01Z"},
        {"payload_finished_at": "0001-01-01T00:00:00+23:00"},
    ],
    ids=str,
)
def test_changed_record_is_dropped(state_dir: Path, change: dict[str, object]) -> None:
    _edit(state_dir, **change)
    assert load_record(state_dir, "sync", now_ts=NOW) is None


def test_added_text_never_reaches_a_payload(state_dir: Path) -> None:
    _edit(state_dir, payload_album="Summer album", payload_cas_version="Summer album", x="y")
    loaded = load_record(state_dir, "sync", now_ts=NOW)
    assert loaded == _record()
    assert loaded is not None
    assert loaded.heartbeat is not None
    assert "Summer" not in json.dumps(loaded.heartbeat.payload())


def _oversized(path: Path) -> None:
    path.write_text(path.read_text(encoding="utf-8") + " " * MAX_RECORD_BYTES, encoding="utf-8")


def _symlinked(path: Path) -> None:
    path.rename(path.with_name("target"))
    path.symlink_to("target")


DAMAGE: dict[str, Callable[[Path], object]] = {
    "missing": Path.unlink,
    "empty": lambda path: path.write_bytes(b""),
    "truncated": lambda path: path.write_bytes(path.read_bytes()[:40]),
    "not UTF-8": lambda path: path.write_bytes(b"\xff\xfe"),
    "not an object": lambda path: path.write_text("[]", encoding="utf-8"),
    "deeply nested": lambda path: path.write_text("[" * 60_000, encoding="utf-8"),
    "oversized": _oversized,
    "symlink": _symlinked,
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_damaged_file_counts_as_none(state_dir: Path, damage: str) -> None:
    save_record(state_dir, "sync", _record())
    DAMAGE[damage](state_dir / record_file("sync"))
    assert load_record(state_dir, "sync", now_ts=NOW) is None


def test_missing_folder(state_dir: Path) -> None:
    assert load_record(state_dir, "sync", now_ts=NOW) is None
    clear_record(state_dir, "sync")
    assert not state_dir.exists()


def test_discard_unsent_preserves_concurrent_replacement(state_dir: Path) -> None:
    save_record(state_dir, "sync", _record())
    newer = _record(result=SENT, at=NOW + 60)
    real_read = PinnedDir.read_text

    def replace_after_read(
        self: PinnedDir, name: str, *, encoding: str = "utf-8", max_bytes: int | None = None
    ) -> str:
        text = real_read(self, name, encoding=encoding, max_bytes=max_bytes)
        save_record(state_dir, "sync", newer)
        return text

    with patch.object(PinnedDir, "read_text", replace_after_read):
        discard_unsent(state_dir, "sync", now_ts=NOW)
    assert load_record(state_dir, "sync", now_ts=NOW + 60) == newer


def test_expiry_follows_the_end_of_the_run() -> None:
    day = 24 * HOUR
    assert not _record().is_expired(NOW + day)
    assert _record().is_expired(NOW + day + 1)
    assert not _record(result=NOT_FOUND).is_expired(NOW + 30 * day)  # history for `cas doctor`


# --------------------------------------------------------------------------- runs


@dataclass
class Cas:
    """Runs `cas` with every phase mocked; a run sees a network that is `online` or not."""

    cfg_path: Path
    clock: MagicMock
    transfer: MagicMock
    online: bool = True
    pings: list[tuple[str, Heartbeat]] = field(default_factory=list)
    during_ping: Callable[[], object] | None = None
    answer: PingResult = SENT

    def __call__(self, *argv: str) -> int:
        self.pings.clear()
        return main(["--config", str(self.cfg_path), *argv])

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)

    @property
    def state(self) -> Path:
        return self.cfg.state_dir

    def configure(self, old: str, new: str) -> None:
        text = self.cfg_path.read_text(encoding="utf-8")
        assert old in text
        self.cfg_path.write_text(text.replace(old, new), encoding="utf-8")

    def send(self, url: str, heartbeat: Heartbeat, *, provider: MonitoringProvider) -> PingResult:
        assert provider == self.cfg.monitoring.provider
        self.pings.append((url, heartbeat))
        if self.during_ping is not None:
            action, self.during_ping = self.during_ping, None
            action()
        return self.answer if self.online else TIMEOUT

    def sent(self) -> list[tuple[str, str]]:
        """Command of the URL and status of each ping of the last run."""
        assert all(url == _url(heartbeat.command) for url, heartbeat in self.pings)
        return [(heartbeat.command, heartbeat.status) for _, heartbeat in self.pings]

    def load(self, command: HeartbeatCommand) -> HeartbeatRecord | None:
        return load_record(self.state, command, now_ts=self.clock.return_value)

    def outcome(self, command: HeartbeatCommand) -> str | None:
        record = self.load(command)
        return None if record is None else record.result.outcome


@pytest.fixture
def cas(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cas]:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary"))
        .replace("provider: disabled", "provider: healthchecks"),
        encoding="utf-8",
    )
    path.chmod(0o600)
    for command, variable in HEARTBEAT_URL_VARS.items():
        monkeypatch.setenv(variable, _url(command))
    results: dict[str, object] = {
        "check_osxphotos_cli": None,
        "verify_photos_library_schema": {"library_uuid": "LIB"},
        "refresh_photos_snapshot": None,
        "run_spool_export": SpoolRunResult("ok"),
        "run_transfer": TransferRunResult("ok"),
        "_run_bridge_phase": BridgeRunResult("ok"),
        "send_notification": None,
        "evaluate_health": HealthReport(overall="ok", generated_at=NOW, layers=()),
        "time.time": NOW,
    }
    patchers = {
        name: patch(f"cloudalbumsync.cli.{name}", return_value=result)
        for name, result in results.items()
    }
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    run = Cas(path, mocks["time.time"], mocks["run_transfer"])
    with patch("cloudalbumsync.cli.send_heartbeat", side_effect=run.send):
        yield run
    for patcher in patchers.values():
        patcher.stop()


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("result", [SENT, TIMEOUT, NOT_FOUND, SKIPPED], ids=lambda r: r.outcome)
def test_final_ping_is_recorded(cas: Cas, command: HeartbeatCommand, result: PingResult) -> None:
    cas.answer = result
    assert cas(command) == 0
    record = cas.load(command)
    assert record is not None
    assert (record.time, record.result) == (_time(NOW), result)
    assert (record.heartbeat is not None) is (result.outcome == "unsent")
    assert cas.load(OTHER[command]) is None
    text = (cas.state / record_file(command)).read_text(encoding="utf-8")
    assert TOKEN not in text
    assert HOST not in text


def test_failed_run_is_recorded(cas: Cas) -> None:
    cas.online = False
    cas.transfer.side_effect = TransferError("NAS offline")
    assert cas("sync") == 1
    record = cas.load("sync")
    assert record is not None
    assert record.heartbeat is not None
    assert (record.heartbeat.status, record.heartbeat.reason) == ("fail", "nas_transfer_failed")


@pytest.mark.parametrize("command", COMMANDS)
def test_offline_then_online(cas: Cas, command: HeartbeatCommand) -> None:
    cas.online = False
    assert cas(command) == 0
    cas.online = True
    cas.clock.return_value = NOW + HOUR
    assert cas(OTHER[command]) == 0
    assert cas.sent() == [(command, "ok"), (OTHER[command], "start"), (OTHER[command], "ok")]
    assert cas.pings[0][1].finished_at == _time(NOW)
    record = cas.load(command)
    assert record is not None
    assert (record.time, record.result) == (_time(NOW + HOUR), SENT)
    assert cas(OTHER[command]) == 0
    assert len(cas.pings) == 2


def test_own_result_is_superseded(cas: Cas) -> None:
    """The old result is gone before the new run starts, so a flush cannot deliver it."""
    cas.online = False
    assert cas("sync") == 0
    seen: list[object] = []
    cas.during_ping = lambda: seen.append(cas.load("sync"))
    cas.online = True
    assert cas("sync") == 0
    assert seen == [None]
    assert cas.sent() == [("sync", "start"), ("sync", "ok")]


@pytest.mark.parametrize("provider", ["disabled", "healthchecks"])
def test_own_result_is_superseded_without_a_url(
    cas: Cas, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    save_record(cas.state, "sync", _record())
    cas.configure("provider: healthchecks", f"provider: {provider}")
    monkeypatch.delenv(HEARTBEAT_URL_VARS["sync"])
    assert cas("sync") == 0
    assert cas.pings == []
    assert not (cas.state / record_file("sync")).exists()


def test_own_sent_result_stays_until_the_next_one(cas: Cas) -> None:
    save_record(cas.state, "sync", _record(result=NOT_FOUND))
    cas.transfer.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        cas("sync")
    assert cas.outcome("sync") == "rejected"


def test_repeated_failure_keeps_the_original(cas: Cas) -> None:
    cas.online = False
    assert cas("sync") == 0
    before = cas.load("sync")
    cas.clock.return_value = NOW + HOUR
    assert cas("flush") == 0
    assert cas.sent() == [("sync", "ok"), ("flush", "start"), ("flush", "ok")]
    assert cas.load("sync") == before
    assert cas.outcome("flush") == "unsent"


def test_rejected_result_is_never_sent_again(cas: Cas) -> None:
    cas.online = False
    assert cas("sync") == 0
    cas.online, cas.answer = True, NOT_FOUND
    assert cas("flush") == 0
    assert cas.outcome("sync") == "rejected"
    assert cas("flush") == 0
    assert cas.sent() == [("flush", "start"), ("flush", "ok")]


@dataclass
class Service:
    """The real sender behind `cas`, with a service that is reachable or not."""

    online: bool = True
    requests: list[httpx.Request] = field(default_factory=list)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.online:
            raise httpx.ConnectError("offline")
        return httpx.Response(200)

    def send(self, url: str, heartbeat: Heartbeat, *, provider: MonitoringProvider) -> PingResult:
        transport = httpx.MockTransport(self.answer)
        return send_heartbeat(url, heartbeat, provider=provider, transport=transport)

    def calls(self) -> int:
        count = len(self.requests)
        self.requests.clear()
        return count


@pytest.fixture
def service(cas: Cas) -> Iterator[Service]:
    run = Service()
    with patch("cloudalbumsync.cli.send_heartbeat", side_effect=run.send):
        yield run


@pytest.mark.parametrize("old", [SENT, TIMEOUT, NOT_FOUND], ids=lambda r: r.outcome)
def test_skipped_result_replaces_an_older_one_and_is_never_sent(
    cas: Cas, service: Service, capsys: pytest.CaptureFixture[str], old: PingResult
) -> None:
    cas.configure("provider: healthchecks", "provider: ntfy")
    save_record(cas.state, "sync", _record(result=old, at=NOW - HOUR))
    assert cas("sync") == 0
    record = cas.load("sync")
    assert record is not None
    assert (record.time, record.result, record.heartbeat) == (_time(NOW), SKIPPED, None)
    assert cas("flush") == 0
    assert cas.load("sync") == record
    assert service.calls() == 0
    assert _heartbeat_lines(capsys) == []


def test_missed_ntfy_failure_is_sent_with_the_next_run(cas: Cas, service: Service) -> None:
    cas.configure("provider: healthchecks", "provider: ntfy")
    service.online = False
    cas.transfer.side_effect = TransferError("NAS offline")
    assert cas("sync") == 1
    assert (service.calls(), cas.outcome("sync")) == (1, "unsent")
    service.online, cas.transfer.side_effect = True, None
    assert cas("flush") == 0
    assert service.requests[0].content == b"sync failed: transfer, nas_transfer_failed"
    assert service.calls() == 1
    assert (cas.outcome("sync"), cas.outcome("flush")) == ("sent", "skipped")


def test_saved_result_after_a_change_to_ntfy_is_skipped(cas: Cas, service: Service) -> None:
    save_record(cas.state, "sync", _record())
    cas.configure("provider: healthchecks", "provider: ntfy")
    assert cas("flush") == 0
    assert (service.calls(), cas.outcome("sync")) == (0, "skipped")


def test_uptime_kuma_gets_one_request_per_run(cas: Cas, service: Service) -> None:
    cas.configure("provider: healthchecks", "provider: uptime_kuma")
    assert cas("sync") == 0
    assert [request.method for request in service.requests] == ["GET"]
    assert cas.outcome("sync") == "sent"


def test_expired_result_is_deleted(cas: Cas) -> None:
    save_record(cas.state, "sync", _record())
    cas.clock.return_value = NOW + 24 * HOUR + 1
    assert cas("flush") == 0
    assert cas.sent() == [("flush", "start"), ("flush", "ok")]
    assert not (cas.state / record_file("sync")).exists()


def test_held_run_resends(cas: Cas) -> None:
    save_record(cas.state, "sync", _record())
    save_pause(cas.state, now_ts=NOW, hours=1)
    assert cas("flush") == 0
    assert cas.sent() == [("sync", "warn"), ("flush", "held")]


def test_flush_during_a_sync_resends(cas: Cas) -> None:
    save_record(cas.state, "sync", _record())
    with RunLock(cas.state, command="sync"):
        assert cas("flush") == 1
    assert cas.sent() == [("sync", "warn"), ("flush", "held")]


@pytest.mark.parametrize("newer", [None, _record(result=NOT_FOUND), _record(at=NOW - 60)])
def test_resend_never_replaces_a_newer_record(cas: Cas, newer: HeartbeatRecord | None) -> None:
    """A sync that starts or ends while a flush resends its old result owns the file."""
    save_record(cas.state, "sync", _record(at=NOW - HOUR))

    def sync_runs() -> None:
        if newer is None:
            clear_record(cas.state, "sync")
        else:
            save_record(cas.state, "sync", newer)

    cas.during_ping = sync_runs
    assert cas("flush") == 0
    loaded = cas.load("sync")
    assert (loaded and loaded.to_dict()) == (newer and newer.to_dict())


@pytest.mark.parametrize("argv", [("sync", "--dry-run"), ("export",), ("bridge",)], ids=" ".join)
def test_other_commands_leave_the_records_alone(cas: Cas, argv: tuple[str, ...]) -> None:
    for command in COMMANDS:
        save_record(cas.state, command, _record(command))
    assert cas(*argv) == 0
    assert cas.pings == []
    assert [cas.load(command) for command in COMMANDS] == [_record(c) for c in COMMANDS]


def test_missing_url_of_the_other_command(cas: Cas, monkeypatch: pytest.MonkeyPatch) -> None:
    save_record(cas.state, "sync", _record())
    monkeypatch.delenv(HEARTBEAT_URL_VARS["sync"])
    assert cas("flush") == 0
    assert cas.sent() == [("flush", "start"), ("flush", "ok")]
    assert cas.load("sync") == _record()


def _heartbeat_lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    err = capsys.readouterr().err
    assert TOKEN not in err
    assert HOST not in err
    return [line for line in err.splitlines() if line.startswith("WARN: heartbeat")]


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("command", COMMANDS)
def test_damaged_file_never_matters(
    cas: Cas, capsys: pytest.CaptureFixture[str], command: HeartbeatCommand, damage: str
) -> None:
    save_record(cas.state, "sync", _record())
    DAMAGE[damage](cas.state / record_file("sync"))
    assert cas(command) == 0
    assert cas.sent() == [(command, "start"), (command, "ok")]
    assert _heartbeat_lines(capsys) == []
    assert cas.outcome(command) == "sent"


@pytest.mark.parametrize("fails", [False, True])
def test_unwritable_file_prints_one_line(
    cas: Cas, capsys: pytest.CaptureFixture[str], fails: bool
) -> None:
    """A folder in place of the file makes both the deletion and the final write fail."""
    (cas.state / record_file("sync")).mkdir(parents=True)
    if fails:
        cas.transfer.side_effect = TransferError("NAS offline")
    assert cas("sync") == int(fails)
    assert cas.sent() == [("sync", "start"), ("sync", "fail" if fails else "ok")]
    lines = _heartbeat_lines(capsys)
    assert len(lines) == 1
    assert "heartbeat_sync.json" in lines[0]


@pytest.mark.parametrize("exc", [OSError(28, "No space left"), UnsafePathError("x")])
def test_write_problem_never_changes_the_run(
    cas: Cas, capsys: pytest.CaptureFixture[str], exc: Exception
) -> None:
    with patch("cloudalbumsync.cli.save_record", side_effect=exc):
        assert cas("flush") == 0
    assert len(_heartbeat_lines(capsys)) == 1


# --------------------------------------------------------------------------- doctor


def _doctor(cas: Cas, *, redact: bool = True) -> dict[str, Any]:
    """The heartbeat check of a report that may neither ping nor write a record."""
    with (
        patch.object(httpx.Client, "send") as send,
        patch.object(PinnedDir, "write_atomic") as write,
    ):
        report = run_doctor(cas.cfg, redact=redact)
    send.assert_not_called()
    write.assert_not_called()
    text = json.dumps(report)
    assert TOKEN not in text
    assert HOST not in text
    check = report["checks"]["heartbeat"]
    assert isinstance(check, dict)
    assert not _has_error_check({"heartbeat": check})
    return check


def _findings(check: dict[str, Any]) -> list[str]:
    hints = check.get("hints", [])
    assert all(hint["hint"] == HINTS[hint["finding"]] for hint in hints)
    return [hint["finding"] for hint in hints]


@pytest.mark.parametrize("redact", [False, True])
def test_doctor_shows_each_command(cas: Cas, redact: bool) -> None:
    save_record(cas.state, "sync", _record())
    assert _doctor(cas, redact=redact) == {
        "state": "ok",
        "provider": "healthchecks",
        "sync": {
            "url": "stored",
            "last_outcome": "unsent",
            "last_detail": "timeout",
            "last_time": "2027-01-15T08:00:00Z",
        },
        "flush": {"url": "stored", "last_outcome": None},
    }


@pytest.mark.parametrize("provider", ["healthchecks", "uptime_kuma", "ntfy"])
def test_doctor_shows_a_skipped_ping(cas: Cas, provider: str) -> None:
    cas.configure("provider: healthchecks", f"provider: {provider}")
    save_record(cas.state, "sync", _record(result=SKIPPED))
    check = _doctor(cas)
    assert (check["state"], check["provider"]) == ("ok", provider)
    assert check["sync"] == {
        "url": "stored",
        "last_outcome": "skipped",
        "last_detail": "",
        "last_time": "2027-01-15T08:00:00Z",
    }
    assert _findings(check) == []


def test_doctor_with_a_disabled_provider(cas: Cas) -> None:
    cas.configure("provider: healthchecks", "provider: disabled")
    with patch("cloudalbumsync.health.resolve_heartbeat_url") as resolve:
        assert _doctor(cas) == {"state": "not_applicable", "provider": "disabled"}
    resolve.assert_not_called()


def test_doctor_without_any_url(cas: Cas, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTBEAT_URL_VARS["sync"])
    check = _doctor(cas)
    assert (check["sync"]["url"], check["flush"]["url"]) == ("missing", "stored")
    assert _findings(check) == []
    monkeypatch.delenv(HEARTBEAT_URL_VARS["flush"])
    check = _doctor(cas)
    assert check["state"] == "not_available"
    assert _findings(check) == ["heartbeat.no_url"]


def test_doctor_after_a_rejected_ping(cas: Cas) -> None:
    save_record(cas.state, "flush", _record("flush", NOT_FOUND))
    check = _doctor(cas)
    assert check["flush"]["last_detail"] == "check not found"
    assert _findings(check) == ["heartbeat.rejected"]


@pytest.mark.parametrize(
    "exc",
    [
        CredentialError(_url("sync")),
        UnsafePathError(_url("sync")),
        OSError(_url("sync")),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, _url("sync")),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_doctor_with_an_unreadable_url(cas: Cas, exc: Exception) -> None:
    with patch("cloudalbumsync.health.resolve_heartbeat_url", side_effect=exc):
        check = _doctor(cas)
    assert check["sync"]["url"] == check["flush"]["url"] == "unreadable"
    assert _findings(check) == ["heartbeat.url_unreadable"]


@pytest.mark.parametrize("damage", DAMAGE)
def test_doctor_with_a_damaged_record(cas: Cas, damage: str) -> None:
    save_record(cas.state, "sync", _record())
    DAMAGE[damage](cas.state / record_file("sync"))
    assert _doctor(cas)["sync"] == {"url": "stored", "last_outcome": None}


def test_mcp_report_has_the_check(cas: Cas) -> None:
    save_record(cas.state, "sync", _record(result=NOT_FOUND))
    expected = _doctor(cas)
    with patch("cloudalbumsync.mcp_server.load_config", return_value=cas.cfg):
        assert get_doctor_report()["checks"]["heartbeat"] == expected


def test_health_report_does_not_change(cas: Cas) -> None:
    before = evaluate_health(cas.cfg).to_dict()
    save_record(cas.state, "sync", _record(result=NOT_FOUND))
    after = evaluate_health(cas.cfg).to_dict()
    assert after["layers"] == before["layers"]
    assert "heartbeat" not in after["checks"]


def test_record_time_is_in_whole_seconds() -> None:
    record = _record(at=NOW + 0.75)
    assert record.time == _time(NOW)
    assert record.heartbeat is not None
    assert record.heartbeat.finished_at == _time(NOW)
    assert record.time + timedelta(hours=1) == _time(NOW + HOUR)
