"""`cas sync` and `cas flush` ping the monitor, and a ping never changes the run (#139, #141)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import lock as lock_mod
from cloudalbumsync.cli import _dry_run_phases, main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.credentials import HEARTBEAT_URL_VARS
from cloudalbumsync.exceptions import (
    ConfigError,
    CredentialError,
    ImmichApiError,
    LockHeldError,
    SpoolError,
    TCCPermissionError,
    TransferError,
)
from cloudalbumsync.health import evaluate_health
from cloudalbumsync.heartbeat import Heartbeat, PingResult
from cloudalbumsync.lock import RunLock, RunSlot, inspect_lock
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    HealthLayerStatus,
    HealthReport,
    MonitoringProvider,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.network_cost import NetworkState
from cloudalbumsync.pause import save_pause
from cloudalbumsync.power import PowerState
from tests.run_slot_holder import holder_process

NOW = 1_800_000_000.0
TOKEN = "fake-check-token"
HOST = "ping.example.invalid"
SENT = PingResult("sent")
BATTERY = PowerState("battery", "off")
JOBS = ("sync", "flush")
ALL_LAYERS = ("spool", "transfer", "bridge", "freshness")


def _url(job: str) -> str:
    return f"https://{HOST}/{TOKEN}-{job}"


def _report(*warn: str) -> HealthReport:
    rows = tuple(
        HealthLayerStatus(name, "warn" if name in warn else "ok", "secret summary")
        for name in ALL_LAYERS
    )
    return HealthReport(overall="warn" if warn else "ok", generated_at=NOW, layers=rows)


@dataclass
class Cas:
    """Runs `cas` with every phase mocked, and records events and pings in order."""

    cfg_path: Path
    mocks: dict[str, MagicMock]
    pings: list[tuple[str, Heartbeat]] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    answers: list[PingResult] = field(default_factory=list)
    lock_is_ours: bool = True  # False when the test itself holds the run lock

    def __call__(self, *argv: str) -> int:
        return main(["--config", str(self.cfg_path), *argv])

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)

    def configure(self, old: str, new: str) -> None:
        text = self.cfg_path.read_text(encoding="utf-8")
        assert old in text
        self.cfg_path.write_text(text.replace(old, new), encoding="utf-8")

    def send(self, url: str, heartbeat: Heartbeat, *, provider: MonitoringProvider) -> PingResult:
        assert provider == self.cfg.monitoring.provider
        if self.lock_is_ours:
            assert inspect_lock(self.cfg.state_dir)["held"] is (heartbeat.status == "start")
        self.pings.append((url, heartbeat))
        self.events.append(f"ping {heartbeat.status}")
        return self.answers.pop(0) if self.answers else SENT

    def phase(self, name: str, result: object) -> Callable[..., object]:
        def run(*_args: object, **_kwargs: object) -> object:
            self.events.append(name)
            return result

        return run

    def sent(self) -> list[tuple[Any, ...]]:
        """Status, layer, reason and warning layers of each ping, as the service gets them."""
        bodies = [heartbeat.payload() for _, heartbeat in self.pings]
        return [(b["status"], b["layer"], b["reason"], *b["warn_layers"]) for b in bodies]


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
    for job, variable in HEARTBEAT_URL_VARS.items():
        monkeypatch.setenv(variable, _url(job))
    names = {
        "preflight": "check_osxphotos_cli",
        "schema": "verify_photos_library_schema",
        "snapshot": "refresh_photos_snapshot",
        "spool": "run_spool_export",
        "transfer": "run_transfer",
        "bridge": "_run_bridge_phase",
        "notify": "send_notification",
        "health": "evaluate_health",
        "sender": "send_heartbeat",
        "clock": "time.time",
    }
    patchers = {name: patch(f"cloudalbumsync.cli.{target}") for name, target in names.items()}
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    run = Cas(path, mocks)
    mocks["clock"].return_value = NOW
    mocks["schema"].return_value = {"library_uuid": "LIB"}
    mocks["preflight"].side_effect = run.phase("preflight", None)
    mocks["spool"].side_effect = run.phase("spool", SpoolRunResult("ok"))
    mocks["transfer"].side_effect = run.phase("transfer", TransferRunResult("ok"))
    mocks["bridge"].side_effect = run.phase("bridge", BridgeRunResult("ok"))
    mocks["health"].side_effect = run.phase("health", _report())
    mocks["sender"].side_effect = run.send
    yield run
    for patcher in patchers.values():
        patcher.stop()


# --------------------------------------------------------------------------- finished runs


@pytest.mark.parametrize(
    ("job", "phases"),
    [
        ("sync", ["preflight", "spool", "transfer", "bridge"]),
        ("flush", ["transfer", "bridge"]),
    ],
)
def test_start_comes_first_and_the_result_after_the_lock(
    cas: Cas, job: str, phases: list[str]
) -> None:
    """`Cas.send` also checks that the run lock is free again for the final ping."""
    assert cas(job) == 0
    assert cas.events == ["ping start", *phases, "health", "ping ok"]
    assert [url for url, _ in cas.pings] == [_url(job)] * 2
    assert [heartbeat.command for _, heartbeat in cas.pings] == [job] * 2
    assert cas.pings[1][1].finished_at == datetime.fromtimestamp(NOW, UTC)


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("warn", [("spool",), ("bridge", "freshness"), ALL_LAYERS])
def test_warn_names_the_layers_that_are_not_ok(cas: Cas, job: str, warn: tuple[str, ...]) -> None:
    cas.mocks["health"].side_effect = [_report(*warn)]
    assert cas(job) == 0
    expected = [name for name in ALL_LAYERS if name in warn]
    assert cas.sent() == [("start", None, None), ("warn", None, None, *expected)]
    assert "secret summary" not in json.dumps(cas.pings[1][1].payload())


@pytest.mark.parametrize("exc", [sqlite3.DatabaseError("x"), OSError("x"), ValueError("x")])
def test_health_report_that_cannot_be_built(cas: Cas, exc: Exception) -> None:
    cas.mocks["health"].side_effect = exc
    assert cas("flush") == 0
    assert cas.sent()[-1] == ("warn", None, "health_unavailable")


def test_the_real_health_report_is_accepted(cas: Cas) -> None:
    cas.mocks["health"].side_effect = evaluate_health
    save_pause(cas.cfg.state_dir, now_ts=1.0, hours=None)  # overdue, so `freshness` warns
    assert cas("flush", "--ignore-pause") == 0
    status, _, reason, *layers = cas.sent()[-1]
    assert (status, reason) == ("warn", None)
    assert "freshness" in layers
    assert "unknown" not in layers


# --------------------------------------------------------------------------- failed runs


@pytest.mark.parametrize(
    ("phase", "exc", "layer", "reason"),
    [
        ("preflight", TCCPermissionError("x"), "preflight", "tcc_denied"),
        ("spool", SpoolError("x"), "spool", "export_failed"),
        ("transfer", TransferError("x"), "transfer", "nas_transfer_failed"),
        ("bridge", ImmichApiError("x"), "bridge", "immich_api_failed"),
    ],
)
def test_domain_error_pings_fail(
    cas: Cas, phase: str, exc: Exception, layer: str, reason: str
) -> None:
    cas.mocks[phase].side_effect = exc
    assert cas("sync") == 1
    assert cas.sent() == [("start", None, None), ("fail", layer, reason)]
    cas.mocks["health"].assert_not_called()
    cas.mocks["notify"].assert_called_once()


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize(
    "exc", [subprocess.TimeoutExpired("rsync", 5), sqlite3.DatabaseError("malformed")]
)
def test_other_error_pings_fail_and_is_raised_unchanged(cas: Cas, job: str, exc: Exception) -> None:
    cas.mocks["transfer"].side_effect = exc
    with pytest.raises(type(exc)) as err:
        cas(job)
    assert err.value is exc
    assert err.value.__context__ is None
    assert cas.sent() == [("start", None, None), ("fail", None, "unexpected_error")]


def test_used_up_export_attempts(cas: Cas, capsys: pytest.CaptureFixture[str]) -> None:
    cas.mocks["spool"].side_effect = [SpoolRunResult("exhausted_attempts")]
    assert cas("sync") == 1
    assert cas.sent()[1:] == [("fail", "spool", "export_attempts_exhausted")]
    assert "ERROR: export attempts exhausted" in capsys.readouterr().err


@pytest.mark.parametrize("job", JOBS)
def test_overlapping_profiles_ping_fail_without_start(cas: Cas, job: str) -> None:
    with patch("cloudalbumsync.cli._require_isolated_profile", side_effect=ConfigError("x")):
        assert cas(job) == 1
    assert cas.sent() == [("fail", "preflight", "config_invalid")]


def test_config_that_cannot_be_loaded_pings_nothing(cas: Cas) -> None:
    cas.configure("provider: healthchecks", "provider: wrong")
    assert cas("sync") == 1
    cas.mocks["sender"].assert_not_called()


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3)])
def test_interrupted_run_has_no_final_ping(cas: Cas, exc: BaseException) -> None:
    cas.mocks["transfer"].side_effect = exc
    with pytest.raises(type(exc)):
        cas("sync")
    assert cas.sent() == [("start", None, None)]


# --------------------------------------------------------------------------- held runs


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("status", ["paused_user", "paused_power", "paused_network"])
def test_held_run_sends_one_ping(
    cas: Cas, power_state: MagicMock, network_state: MagicMock, job: str, status: str
) -> None:
    if status == "paused_user":
        save_pause(cas.cfg.state_dir, now_ts=NOW, hours=1)
    elif status == "paused_power":
        power_state.return_value = BATTERY
        cas.configure("on_battery: flush_only", "on_battery: pause")
    else:
        network_state.return_value = NetworkState(expensive=True, constrained=False)
        cas.configure("on_expensive: flush_only", "on_expensive: pause")
    assert cas(job) == 0
    assert cas.sent() == [("held", None, status)]
    assert cas.events == ["ping held"]


def test_flush_only_sync_continues_and_is_not_held(cas: Cas, power_state: MagicMock) -> None:
    power_state.return_value = BATTERY
    assert cas("sync") == 0
    assert cas.events == ["ping start", "transfer", "bridge", "health", "ping ok"]


@pytest.mark.parametrize(
    ("on_battery", "last"),
    [("pause", ("held", None, "paused_power")), ("flush_only", ("ok", None, None))],
)
def test_hold_that_begins_during_the_export(
    cas: Cas, power_state: MagicMock, on_battery: str, last: tuple[object, ...]
) -> None:
    cas.configure("on_battery: flush_only", f"on_battery: {on_battery}")

    def export(*_args: object, gate: Callable[[], Any], **_kwargs: object) -> SpoolRunResult:
        power_state.return_value = BATTERY
        return SpoolRunResult(gate().status)

    cas.mocks["spool"].side_effect = export
    assert cas("sync") == 0
    assert cas.sent() == [("start", None, None), last]


def test_flush_skipped_for_another_profile_is_held(cas: Cas, run_slot_path: Path) -> None:
    with holder_process(run_slot_path):
        assert cas("flush") == 0
    assert cas.sent() == [("held", None, "skipped_busy")]


def test_pause_saved_while_waiting_is_held(cas: Cas) -> None:
    blocker = RunSlot(profile="archive", command="sync")
    assert blocker.acquire(wait=False)
    state_dir = cas.cfg.state_dir

    def pause_and_release(_seconds: float) -> None:
        save_pause(state_dir, now_ts=NOW, hours=None)
        blocker.release()

    def slot(**kwargs: Any) -> RunSlot:
        return RunSlot(sleep=pause_and_release, **kwargs)

    with patch("cloudalbumsync.cli.RunSlot", side_effect=slot):
        assert cas("sync") == 0
    assert cas.sent() == [("held", None, "paused_user")]


@pytest.mark.parametrize(
    ("job", "ping"),
    [
        ("flush", ("held", None, "run_lock_held")),
        ("sync", ("fail", "preflight", "run_lock_held")),
    ],
)
def test_run_lock_taken(
    cas: Cas, capsys: pytest.CaptureFixture[str], job: str, ping: tuple[object, ...]
) -> None:
    cas.lock_is_ours = False
    with RunLock(cas.cfg.state_dir, command="sync"):
        assert cas(job) == 1
    assert capsys.readouterr().err.startswith("ERROR: Another CloudAlbumSync run is active")
    cas.mocks["notify"].assert_called_once()
    assert cas.sent() == [ping]


def test_sync_that_gives_up_waiting_fails(
    cas: Cas, run_slot_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lock_mod, "RUN_SLOT_MAX_WAIT_SECONDS", 0.05)
    with holder_process(run_slot_path):
        assert cas("sync") == 1
    assert cas.sent() == [("fail", "preflight", "run_lock_held")]


def test_lock_error_after_a_flush_began_is_a_failure(cas: Cas) -> None:
    """Releasing the lock can also raise `LockHeldError`, and would hide a failed transfer."""
    cas.mocks["transfer"].side_effect = LockHeldError("guard busy")
    assert cas("flush") == 1
    assert cas.sent()[-1] == ("fail", "preflight", "run_lock_held")


# --------------------------------------------------------------------------- no ping


def _assert_silent(cas: Cas) -> None:
    cas.mocks["sender"].assert_not_called()
    cas.mocks["health"].assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        ("sync", "--dry-run"),
        ("flush", "--dry-run"),
        ("export",),
        ("transfer",),
        ("bridge",),
        ("pause",),
        ("resume",),
        ("problems", "list"),
        ("launchd", "render"),
    ],
    ids=" ".join,
)
def test_other_commands_and_dry_runs_never_ping(cas: Cas, argv: tuple[str, ...]) -> None:
    with patch("cloudalbumsync.cli.resolve_heartbeat_url") as resolve:
        assert cas(*argv) == 0
    resolve.assert_not_called()
    _assert_silent(cas)


@pytest.mark.parametrize("argv", [("export",), ("transfer",), ("sync", "--dry-run")], ids=" ".join)
def test_failure_of_another_command_never_pings(cas: Cas, argv: tuple[str, ...]) -> None:
    for name in ("spool", "transfer"):
        cas.mocks[name].side_effect = TransferError("x")
    assert cas(*argv) == 1
    _assert_silent(cas)


def test_setup_dry_run_never_pings(cas: Cas) -> None:
    assert list(_dry_run_phases(cas.cfg)) == ["spool", "transfer", "bridge"]
    _assert_silent(cas)


@pytest.mark.parametrize("job", JOBS)
def test_disabled_provider_never_reads_the_url(cas: Cas, job: str) -> None:
    cas.configure("provider: healthchecks", "provider: disabled")
    with patch("cloudalbumsync.cli.resolve_heartbeat_url") as resolve:
        assert cas(job) == 0
    resolve.assert_not_called()
    _assert_silent(cas)


def test_command_without_a_url_stays_silent(
    cas: Cas, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(HEARTBEAT_URL_VARS["sync"])
    assert cas("sync") == 0
    _assert_silent(cas)
    assert "heartbeat" not in capsys.readouterr().err
    assert cas("flush") == 0
    assert len(cas.pings) == 2


def test_url_is_read_once(cas: Cas) -> None:
    with patch("cloudalbumsync.cli.resolve_heartbeat_url", return_value=_url("sync")) as resolve:
        assert cas("sync") == 0
    resolve.assert_called_once()
    assert len(cas.pings) == 2


# --------------------------------------------------------------------------- the run is unchanged

RUNS: dict[str, tuple[str, dict[str, object]]] = {
    "finished": ("sync", {}),
    "domain error": ("flush", {"transfer": TransferError("NAS offline")}),
    "other error": ("sync", {"transfer": subprocess.TimeoutExpired("rsync", 5)}),
    "exhausted": ("sync", {"spool": [SpoolRunResult("exhausted_attempts")]}),
    "quarantine": ("sync", {"spool": [SpoolRunResult("ok", quarantined_uuids=("U",))]}),
    "paused": ("flush", {}),
}
PROBLEMS = {
    "timeout": PingResult("unsent", "timeout"),
    "not found": PingResult("rejected", "check not found"),
    "HTTP error": PingResult("rejected", "HTTP 404"),
}


def _observe(cas: Cas, capsys: pytest.CaptureFixture[str], name: str) -> tuple[object, list[str]]:
    """What a person or launchd sees of a run, and its standard error lines."""
    command, effects = RUNS[name]
    if name == "paused":
        save_pause(cas.cfg.state_dir, now_ts=NOW, hours=1)
    defaults = {key: cas.mocks[key].side_effect for key in effects}
    for key, effect in effects.items():
        cas.mocks[key].side_effect = effect
    cas.mocks["notify"].reset_mock()
    code: object
    try:
        code = cas(command)
    except subprocess.TimeoutExpired as exc:
        code = repr(exc)
    for key, default in defaults.items():
        cas.mocks[key].side_effect = default
    out = capsys.readouterr()
    # The lock lines start with the wall-clock time.
    lines = [line for line in out.err.splitlines() if " run lock " not in line]
    return (code, out.out, cas.mocks["notify"].call_args_list[:]), lines


@pytest.mark.parametrize("name", RUNS)
@pytest.mark.parametrize("problem", [None, *PROBLEMS])
def test_ping_outcome_never_changes_the_run(
    cas: Cas, capsys: pytest.CaptureFixture[str], name: str, problem: str | None
) -> None:
    cas.configure("provider: healthchecks", "provider: disabled")
    expected, expected_err = _observe(cas, capsys, name)
    assert cas.pings == []
    cas.configure("provider: disabled", "provider: healthchecks")
    if problem is not None:
        cas.answers = [PROBLEMS[problem]] * 2
    seen, err = _observe(cas, capsys, name)
    assert seen == expected
    warnings = [line for line in err if line.startswith("WARN: heartbeat")]
    assert [line for line in err if line not in warnings] == expected_err
    assert len(warnings) == (0 if problem is None else len(cas.pings))
    assert 1 <= len(cas.pings) <= 2
    assert all(PROBLEMS[str(problem)].detail in line for line in warnings)
    assert TOKEN not in "".join(err)
    assert HOST not in "".join(err)


@pytest.mark.parametrize("name", RUNS)
@pytest.mark.parametrize("provider", ["uptime_kuma", "ntfy"])
def test_skipped_ping_prints_nothing(
    cas: Cas, capsys: pytest.CaptureFixture[str], name: str, provider: str
) -> None:
    cas.configure("provider: healthchecks", "provider: disabled")
    expected = _observe(cas, capsys, name)
    cas.configure("provider: disabled", f"provider: {provider}")
    cas.answers = [PingResult("skipped")] * 2
    assert _observe(cas, capsys, name) == expected
    assert cas.pings


@pytest.mark.parametrize(
    "exc",
    [CredentialError(_url("sync")), OSError(_url("sync")), UnicodeDecodeError("a", b"", 0, 1, "x")],
    ids=lambda exc: type(exc).__name__,
)
@pytest.mark.parametrize("name", RUNS)
def test_unreadable_url_never_changes_the_run(
    cas: Cas, capsys: pytest.CaptureFixture[str], name: str, exc: Exception
) -> None:
    cas.configure("provider: healthchecks", "provider: disabled")
    expected, expected_err = _observe(cas, capsys, name)
    cas.configure("provider: disabled", "provider: healthchecks")
    with patch("cloudalbumsync.cli.resolve_heartbeat_url", side_effect=exc):
        seen, err = _observe(cas, capsys, name)
    assert seen == expected
    assert err[0].startswith("WARN: heartbeat")
    assert err[1:] == expected_err
    assert TOKEN not in err[0]
    assert HOST not in err[0]
    _assert_silent(cas)
