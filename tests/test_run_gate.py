"""Runs held by `cas pause`: the gate, `--ignore-pause`, expiry and unaffected commands."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import SpoolError
from cloudalbumsync.lock import RunLock
from cloudalbumsync.models import AppConfig, BridgeRunResult, SpoolRunResult, TransferRunResult
from cloudalbumsync.pause import PAUSE_STATE_FILE, clear_pause, save_pause
from cloudalbumsync.run_gate import evaluate_run_gate

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
HOUR = 3600.0
END = "2027-01-15T10:00:00Z"
UUID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def cfg_path(tmp_path: Path) -> Path:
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
    return path


@pytest.fixture
def cfg(cfg_path: Path) -> AppConfig:
    return load_config(cfg_path)


@dataclass
class Phases:
    """Mocks for everything a run may start, plus the fake clock."""

    clock: MagicMock
    preflight: MagicMock
    snapshot: MagicMock
    spool: MagicMock
    transfer: MagicMock
    bridge: MagicMock
    notify: MagicMock
    process: MagicMock
    popen: MagicMock

    def started(self) -> list[str]:
        names = ("spool", "transfer", "bridge")
        return [name for name in names if getattr(self, name).called]


@pytest.fixture
def phases() -> Iterator[Phases]:
    with (
        patch("cloudalbumsync.cli.time.time", return_value=NOW) as clock,
        patch("cloudalbumsync.cli.check_osxphotos_cli") as preflight,
        patch(
            "cloudalbumsync.cli.verify_photos_library_schema", return_value={"library_uuid": UUID}
        ),
        patch("cloudalbumsync.cli.refresh_photos_snapshot") as snapshot,
        patch("cloudalbumsync.cli.run_spool_export", return_value=SpoolRunResult("ok")) as spool,
        patch("cloudalbumsync.cli.run_transfer", return_value=TransferRunResult("ok")) as transfer,
        patch("cloudalbumsync.cli._run_bridge_phase", return_value=BridgeRunResult("ok")) as bridge,
        patch("cloudalbumsync.cli.send_notification") as notify,
        patch("subprocess.run") as process,
        patch("subprocess.Popen") as popen,
    ):
        process.return_value = MagicMock(returncode=0, stdout="", stderr="")
        yield Phases(clock, preflight, snapshot, spool, transfer, bridge, notify, process, popen)


Cas = Callable[..., int]


@pytest.fixture
def cas(cfg_path: Path, phases: Phases) -> Cas:
    return lambda *argv: main(["--config", str(cfg_path), *argv])


EXPECTED_PHASES = {
    "sync": ["spool", "transfer", "bridge"],
    "export": ["spool"],
    "transfer": ["transfer"],
    "flush": ["transfer", "bridge"],
    "bridge": ["bridge"],
}


def test_gate_modes(cfg: AppConfig) -> None:
    assert evaluate_run_gate(cfg.state_dir, now_ts=NOW).mode == "full"
    save_pause(cfg.state_dir, now_ts=NOW, hours=2, reason="travel")
    held = evaluate_run_gate(cfg.state_dir, now_ts=NOW + 2 * HOUR - 1)
    assert (held.mode, held.status, held.detail) == ("pause", "paused_user", f"paused_until={END}")
    assert evaluate_run_gate(cfg.state_dir, now_ts=NOW + 2 * HOUR).mode == "full"
    save_pause(cfg.state_dir, now_ts=NOW, hours=None)
    assert evaluate_run_gate(cfg.state_dir, now_ts=NOW).detail == "paused_until=indefinite"


def test_invalid_pause_file_does_not_hold_runs(cas: Cas, cfg: AppConfig, phases: Phases) -> None:
    cfg.state_dir.mkdir()
    (cfg.state_dir / PAUSE_STATE_FILE).write_text("{not json", encoding="utf-8")
    assert evaluate_run_gate(cfg.state_dir, now_ts=NOW).mode == "full"
    assert cas("flush") == 0
    assert phases.started() == ["transfer", "bridge"]


@pytest.mark.parametrize(
    ("command", "key"), [("sync", "spool"), ("export", "spool"), ("flush", "transfer")]
)
def test_paused_run_does_nothing_and_succeeds(
    cas: Cas,
    cfg: AppConfig,
    phases: Phases,
    capsys: pytest.CaptureFixture[str],
    command: str,
    key: str,
) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    assert cas(command) == 0
    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert list(payload) == [key]
    assert payload[key]["status"] == "paused_user"
    assert END in payload[key]["detail"]
    assert out.err == ""
    assert phases.started() == []
    for mock in (phases.preflight, phases.snapshot, phases.notify, phases.process, phases.popen):
        mock.assert_not_called()
    # No lock, lock guard, state database or skip list was created.
    assert [p.name for p in cfg.state_dir.iterdir()] == [PAUSE_STATE_FILE]


def test_paused_run_ignores_a_held_lock(cas: Cas, cfg: AppConfig) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    with RunLock(cfg.state_dir, command="export"):
        assert cas("flush") == 0


@pytest.mark.parametrize("command", ["sync", "export", "flush"])
def test_ignore_pause_runs_and_keeps_the_pause(
    cas: Cas, cfg: AppConfig, phases: Phases, command: str
) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    before = (cfg.state_dir / PAUSE_STATE_FILE).read_bytes()
    assert cas(command, "--ignore-pause") == 0
    assert phases.started() == EXPECTED_PHASES[command]
    assert (cfg.state_dir / PAUSE_STATE_FILE).read_bytes() == before
    if phases.spool.called:
        assert phases.spool.call_args.kwargs["gate"] is None


@pytest.mark.parametrize("command", ["transfer", "bridge"])
def test_ignore_pause_is_rejected_elsewhere(cas: Cas, command: str) -> None:
    with pytest.raises(SystemExit) as exc:
        cas(command, "--ignore-pause")
    assert exc.value.code == 2


@pytest.mark.parametrize("command", ["sync", "export", "flush"])
def test_run_proceeds_once_timed_pause_has_ended(
    cas: Cas, cfg: AppConfig, phases: Phases, command: str
) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    phases.clock.return_value = NOW + 2 * HOUR
    assert cas(command) == 0
    assert phases.started() == EXPECTED_PHASES[command]


@pytest.mark.parametrize(
    "argv",
    [("transfer",), ("bridge",), *((name, "--dry-run") for name in EXPECTED_PHASES)],
    ids=" ".join,
)
def test_other_commands_and_dry_runs_ignore_pause(
    cas: Cas, cfg: AppConfig, phases: Phases, argv: tuple[str, ...]
) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    assert cas(*argv) == 0
    assert phases.started() == EXPECTED_PHASES[argv[0]]
    if phases.spool.called:
        assert phases.spool.call_args.kwargs["gate"] is None


@pytest.mark.parametrize("command", ["sync", "export"])
def test_pause_during_export_ends_the_run_quietly(
    cas: Cas, phases: Phases, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    phases.spool.return_value = SpoolRunResult(
        "paused_user", attempts=2, quarantined_uuids=(UUID,), detail=f"paused_until={END}"
    )
    assert cas(command) == 0
    assert json.loads(capsys.readouterr().out)["spool"]["status"] == "paused_user"
    assert phases.started() == ["spool"]
    phases.notify.assert_not_called()


def test_export_gate_follows_the_saved_pause(cas: Cas, cfg: AppConfig, phases: Phases) -> None:
    assert cas("export") == 0
    gate = phases.spool.call_args.kwargs["gate"]
    assert gate().mode == "full"
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    assert gate().mode == "pause"
    phases.clock.return_value = NOW + 2 * HOUR
    assert gate().mode == "full"
    save_pause(cfg.state_dir, now_ts=NOW, hours=None)
    assert gate().mode == "pause"
    clear_pause(cfg.state_dir)
    assert gate().mode == "full"


def test_real_failures_still_notify(cas: Cas, phases: Phases) -> None:
    phases.spool.side_effect = SpoolError("boom")
    assert cas("export") == 1
    phases.notify.assert_called_once()
