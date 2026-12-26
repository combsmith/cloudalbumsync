"""Runs held by the power policy: battery, Low Power Mode, overrides and mid-export changes."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import spool
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    PowerConfig,
    SpoolConfig,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.pause import save_pause
from cloudalbumsync.power import LowPowerMode, PowerSource, PowerState
from cloudalbumsync.run_gate import EXPORT_HOLD_FILE, GateMode, RunGate, evaluate_run_gate
from cloudalbumsync.sync_db import SyncStateStore

NOW = 1_800_000_000.0
UUID = "11111111-1111-4111-8111-111111111111"
AC = PowerState("ac", "off")
BATTERY = PowerState("battery", "off")
LOW_POWER = PowerState("ac", "on")
UNKNOWN = PowerState()
RUN_COMMANDS = ("sync", "export", "flush")


# --------------------------------------------------------------------------- the gate


@pytest.mark.parametrize("low_power_mode", ["on", "off", "unknown"])
@pytest.mark.parametrize("source", ["ac", "battery", "unknown"])
@pytest.mark.parametrize("respect", [True, False])
@pytest.mark.parametrize("on_battery", ["pause", "flush_only", "full"])
def test_gate_for_each_policy_and_power_state(
    tmp_path: Path,
    power_state: MagicMock,
    on_battery: GateMode,
    respect: bool,
    source: PowerSource,
    low_power_mode: LowPowerMode,
) -> None:
    power_state.return_value = PowerState(source, low_power_mode)
    expected = "full"
    if respect and low_power_mode == "on":
        expected = "flush_only"
    if source == "battery" and on_battery != "full":
        expected = "pause" if on_battery == "pause" else "flush_only"
    policy = PowerConfig(on_battery=on_battery, respect_low_power_mode=respect)
    gate = evaluate_run_gate(tmp_path, now_ts=NOW, power=policy)
    assert gate.mode == expected
    assert gate.status == ("" if expected == "full" else "paused_power")


@pytest.mark.parametrize(
    ("on_battery", "state", "detail"),
    [
        ("flush_only", BATTERY, "power_source=battery"),
        ("full", PowerState("battery", "on"), "low_power_mode=on"),
        ("flush_only", PowerState("battery", "on"), "power_source=battery, low_power_mode=on"),
        ("pause", PowerState("battery", "on"), "power_source=battery"),
    ],
)
def test_gate_detail_names_the_rules_that_decided(
    tmp_path: Path, power_state: MagicMock, on_battery: GateMode, state: PowerState, detail: str
) -> None:
    power_state.return_value = state
    policy = PowerConfig(on_battery=on_battery)
    assert evaluate_run_gate(tmp_path, now_ts=NOW, power=policy).detail == detail


def test_user_pause_is_reported_ahead_of_a_power_hold(
    tmp_path: Path, power_state: MagicMock
) -> None:
    power_state.return_value = BATTERY
    policy = PowerConfig(on_battery="pause")
    save_pause(tmp_path, now_ts=NOW, hours=1)
    assert evaluate_run_gate(tmp_path, now_ts=NOW, power=policy).status == "paused_user"
    after = evaluate_run_gate(tmp_path, now_ts=NOW + 3600, power=policy)
    assert (after.mode, after.status) == ("pause", "paused_power")


# --------------------------------------------------------------------------- the commands


@dataclass
class Run:
    """Mocks for everything a run may start, and a way to run `cas` with a power policy."""

    cfg_path: Path
    preflight: MagicMock
    snapshot: MagicMock
    spool: MagicMock
    transfer: MagicMock
    bridge: MagicMock
    notify: MagicMock
    process: MagicMock
    popen: MagicMock

    def __call__(self, *argv: str, on_battery: str = "flush_only") -> int:
        text = self.cfg_path.read_text(encoding="utf-8")
        self.cfg_path.write_text(
            text.replace("on_battery: flush_only", f"on_battery: {on_battery}"), encoding="utf-8"
        )
        return main(["--config", str(self.cfg_path), *argv])

    def started(self) -> list[str]:
        return [n for n in ("spool", "transfer", "bridge") if getattr(self, n).called]

    def assert_no_export_process(self) -> None:
        for mock in (self.preflight, self.snapshot, self.popen, self.notify):
            mock.assert_not_called()
        # The run lock may ask the system for process details; nothing else may start.
        assert not [call for call in self.process.call_args_list if "osxphotos" in str(call)]

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)


@pytest.fixture
def run(tmp_path: Path) -> Iterator[Run]:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary"))
        .replace("free_min_gb: 15", "free_min_gb: 0"),
        encoding="utf-8",
    )
    path.chmod(0o600)
    cli = "cloudalbumsync.cli."
    meta = {"library_uuid": UUID}
    with (
        patch(cli + "time.time", return_value=NOW),
        patch(cli + "verify_photos_library_schema", return_value=meta),
        patch(cli + "check_osxphotos_cli") as preflight,
        patch(cli + "refresh_photos_snapshot") as snapshot,
        patch(cli + "run_spool_export", return_value=SpoolRunResult("ok")) as spool_run,
        patch(cli + "run_transfer", return_value=TransferRunResult("ok")) as transfer,
        patch(cli + "_run_bridge_phase", return_value=BridgeRunResult("ok")) as bridge,
        patch(cli + "send_notification") as notify,
        patch("subprocess.run") as process,
        patch("subprocess.Popen") as popen,
    ):
        yield Run(path, preflight, snapshot, spool_run, transfer, bridge, notify, process, popen)


ALL_PHASES = {
    "sync": ["spool", "transfer", "bridge"],
    "export": ["spool"],
    "flush": ["transfer", "bridge"],
    "transfer": ["transfer"],
    "bridge": ["bridge"],
}


def _payloads(text: str) -> dict[str, Any]:
    """Merge the JSON objects a run printed one after another."""
    decoder, merged, text = json.JSONDecoder(), {}, text.strip()
    while text:
        obj, end = decoder.raw_decode(text)
        merged.update(obj)
        text = text[end:].lstrip()
    return merged


@pytest.mark.parametrize("state", [BATTERY, LOW_POWER], ids=["battery", "low_power"])
def test_flush_only_sync_skips_the_export_and_drains(
    run: Run, power_state: MagicMock, capsys: pytest.CaptureFixture[str], state: PowerState
) -> None:
    power_state.return_value = state
    assert run("sync") == 0
    out = _payloads(capsys.readouterr().out)
    assert list(out) == ["spool", "transfer", "bridge"]
    assert out["spool"]["status"] == "paused_power"
    assert run.started() == ["transfer", "bridge"]
    assert run.transfer.call_args.kwargs["library_uuid"] == UUID
    run.assert_no_export_process()


def test_flush_only_export_does_nothing(
    run: Run, power_state: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    power_state.return_value = BATTERY
    assert run("export") == 0
    out = _payloads(capsys.readouterr().out)
    assert out["spool"]["status"] == "paused_power"
    assert run.started() == []
    run.assert_no_export_process()
    assert [p.name for p in run.cfg.state_dir.iterdir()] == [EXPORT_HOLD_FILE]


def test_flush_only_leaves_flush_alone(
    run: Run, power_state: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    power_state.return_value = BATTERY
    assert run("flush") == 0
    assert "paused_power" not in capsys.readouterr().out
    assert run.started() == ["transfer", "bridge"]


@pytest.mark.parametrize("command", RUN_COMMANDS)
def test_battery_pause_holds_every_phase(
    run: Run, power_state: MagicMock, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    power_state.return_value = BATTERY
    assert run(command, on_battery="pause") == 0
    out = _payloads(capsys.readouterr().out)
    key = "transfer" if command == "flush" else "spool"
    assert list(out) == [key]
    assert out[key]["status"] == "paused_power"
    assert run.started() == []
    run.assert_no_export_process()
    if command == "flush":
        assert not run.cfg.state_dir.exists()
    else:
        assert [p.name for p in run.cfg.state_dir.iterdir()] == [EXPORT_HOLD_FILE]


@pytest.mark.parametrize("command", RUN_COMMANDS)
@pytest.mark.parametrize(
    ("on_battery", "state"), [("full", BATTERY), ("pause", AC), ("pause", UNKNOWN)]
)
def test_run_is_complete_when_no_rule_applies(
    run: Run, power_state: MagicMock, command: str, on_battery: str, state: PowerState
) -> None:
    power_state.return_value = state
    assert run(command, on_battery=on_battery) == 0
    assert run.started() == ALL_PHASES[command]


@pytest.mark.parametrize(
    "argv",
    [
        *((name, "--ignore-pause") for name in RUN_COMMANDS),
        *((name, "--dry-run") for name in ALL_PHASES),
        ("transfer",),
        ("bridge",),
    ],
    ids=" ".join,
)
def test_overrides_and_unheld_commands(
    run: Run, power_state: MagicMock, argv: tuple[str, ...]
) -> None:
    power_state.return_value = PowerState("battery", "on")
    assert run(*argv, on_battery="pause") == 0
    assert run.started() == ALL_PHASES[argv[0]]
    if run.spool.called:
        assert run.spool.call_args.kwargs["gate"] is None


# --------------------------------------------------------------------------- mid-export change


def _unplug_during_export(run: Run, power_state: MagicMock) -> None:
    """Let the export's own gate check notice battery power; any later reading fails."""

    def export(*_args: object, gate: Callable[[], RunGate], **_kw: object) -> SpoolRunResult:
        power_state.side_effect = [BATTERY]
        held = gate()
        return SpoolRunResult(
            held.status, attempts=2, quarantined_uuids=(UUID,), detail=held.detail
        )

    run.spool.side_effect = export


@pytest.mark.parametrize(
    ("command", "on_battery", "phases"),
    [
        ("sync", "flush_only", ["spool", "transfer", "bridge"]),
        ("sync", "pause", ["spool"]),
        ("export", "flush_only", ["spool"]),
        ("export", "pause", ["spool"]),
    ],
)
def test_unplugging_during_an_export(
    run: Run,
    power_state: MagicMock,
    capsys: pytest.CaptureFixture[str],
    command: str,
    on_battery: str,
    phases: list[str],
) -> None:
    # The check that stopped the export also decides what follows.
    _unplug_during_export(run, power_state)
    assert run(command, on_battery=on_battery) == 0
    assert _payloads(capsys.readouterr().out)["spool"]["status"] == "paused_power"
    assert run.started() == phases
    run.notify.assert_not_called()


def _spool_cfg(root: Path) -> AppConfig:
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool", free_min_gb=0.0, max_attempts=1),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    cfg.state_dir.mkdir()
    return cfg


@pytest.mark.parametrize("mode", ["flush_only", "pause"])
def test_power_hold_stops_a_running_export_and_keeps_finished_assets(
    tmp_path: Path, mode: GateMode
) -> None:
    cfg = _spool_cfg(tmp_path.resolve())
    held = RunGate(mode=mode, status="paused_power", detail="power_source=battery")
    gate = MagicMock(side_effect=[RunGate("full"), held])
    sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
    with (
        patch.object(spool, "DISK_RECHECK_SECONDS", 0.0),
        patch.object(spool, "build_osxphotos_command", return_value=sleeper),
        patch.object(spool, "record_export_signatures") as record,
    ):
        result = spool.run_spool_export(
            cfg, SyncStateStore(cfg.state_dir), poll_interval=0.01, gate=gate
        )
    assert (result.status, result.detail) == ("paused_power", "power_source=battery")
    assert result.attempts == 1
    # Only assets that finished before the stop may be recorded as exported.
    assert record.call_args.kwargs["rel_to_uuid"] == {}
