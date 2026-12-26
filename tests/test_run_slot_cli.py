"""Runs of different configs take turns: the lock shared by all configs of a macOS user."""

from __future__ import annotations

import fcntl
import functools
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import lock as lock_mod
from cloudalbumsync import profiles
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import LockHeldError
from cloudalbumsync.lock import RunLock, RunSlot, inspect_lock
from cloudalbumsync.models import AppConfig, BridgeRunResult, SpoolRunResult, TransferRunResult
from cloudalbumsync.pause import save_pause
from tests.run_slot_holder import holder_process

COMMANDS = ["sync", "export", "transfer", "flush", "bridge"]
WAITING = [name for name in COMMANDS if name != "flush"]
HOLDER = "profile archive (cas sync)"
Phases = dict[str, MagicMock]
Cas = Callable[..., int]


@pytest.fixture
def cfg_path(tmp_path: Path) -> Path:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary")),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@pytest.fixture
def cfg(cfg_path: Path) -> AppConfig:
    return load_config(cfg_path)


def _is_free(path: Path) -> bool:
    """Probe the lock with a plain `flock`, without creating the file."""
    if not path.exists():
        return True
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


@pytest.fixture
def phases(run_slot_path: Path) -> Iterator[Phases]:
    """Replace the work of each phase; each one checks that this run holds the shared lock."""
    slot_was_free: list[bool] = []

    def result(value: object) -> Callable[..., object]:
        def run(*_args: object, **_kwargs: object) -> object:
            slot_was_free.append(_is_free(run_slot_path))
            return value

        return run

    meta = {"library_uuid": "LIB"}
    with (
        patch("cloudalbumsync.cli.check_osxphotos_cli"),
        patch("cloudalbumsync.cli.verify_photos_library_schema", return_value=meta),
        patch("cloudalbumsync.cli.refresh_photos_snapshot") as snapshot,
        patch("cloudalbumsync.cli.run_spool_export", side_effect=result(SpoolRunResult("ok"))) as s,
        patch("cloudalbumsync.cli.run_transfer", side_effect=result(TransferRunResult("ok"))) as t,
        patch(
            "cloudalbumsync.cli._run_bridge_phase", side_effect=result(BridgeRunResult("ok"))
        ) as b,
        patch("cloudalbumsync.cli.send_notification") as notify,
    ):
        yield {
            "snapshot": snapshot,
            "spool": s,
            "transfer": t,
            "bridge": b,
            "notify": notify,
            "free": MagicMock(side_effect=lambda: list(slot_was_free)),
        }


@pytest.fixture
def cas(cfg_path: Path, phases: Phases) -> Cas:
    return lambda *argv: main(["--config", str(cfg_path), *argv])


def _started(phases: Phases) -> list[str]:
    return [name for name in ("snapshot", "spool", "transfer", "bridge") if phases[name].called]


@pytest.mark.parametrize("command", COMMANDS)
def test_real_run_holds_the_shared_lock_while_it_works(
    cas: Cas, phases: Phases, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    assert cas(command) == 0
    held = phases["free"]()
    assert held
    assert not any(held)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert err[0].endswith(f"run lock acquired by custom config (cas {command})")
    assert err[1].endswith(f"run lock released by custom config (cas {command})")


def test_shared_lock_is_released_when_a_run_fails(
    cas: Cas, phases: Phases, run_slot_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    phases["transfer"].side_effect = LockHeldError("boom")
    assert cas("transfer") == 1
    assert "run lock released by" in capsys.readouterr().err
    assert _is_free(run_slot_path)


def test_flush_is_skipped_quietly_while_another_profile_runs(
    cas: Cas, phases: Phases, run_slot_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with holder_process(run_slot_path):
        assert cas("flush") == 0
    out = capsys.readouterr()
    transfer = json.loads(out.out)["transfer"]
    assert transfer["status"] == "skipped_busy"
    assert HOLDER in transfer["detail"]
    assert out.err == ""
    assert _started(phases) == []
    phases["notify"].assert_not_called()


@pytest.mark.parametrize("command", WAITING)
def test_other_commands_wait_then_fail_and_notify(
    cas: Cas,
    phases: Phases,
    run_slot_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    monkeypatch.setattr(lock_mod, "RUN_SLOT_MAX_WAIT_SECONDS", 0.05)
    with holder_process(run_slot_path):
        assert cas(command) == 1
    err = capsys.readouterr().err.splitlines()
    assert err[0] == f"Waiting for {HOLDER} to finish."
    assert err[1].startswith("ERROR: ")
    assert HOLDER in err[1]
    assert len(err) == 2
    assert _started(phases) == []
    phases["notify"].assert_called_once()


@pytest.mark.parametrize("command", COMMANDS)
def test_dry_run_never_takes_the_shared_lock(
    cas: Cas,
    phases: Phases,
    run_slot_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    assert cas(command, "--dry-run") == 0
    was_free = phases["free"]()
    assert was_free
    assert all(was_free)
    assert not run_slot_path.exists()
    with holder_process(run_slot_path):
        assert cas(command, "--dry-run") == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "argv", [("status",), ("doctor",), ("problems", "list"), ("launchd", "render")], ids=" ".join
)
def test_read_only_commands_never_take_the_shared_lock(
    cas: Cas, run_slot_path: Path, argv: tuple[str, ...]
) -> None:
    assert cas(*argv) == 0
    assert not run_slot_path.exists()


@pytest.mark.parametrize("command", COMMANDS)
def test_second_run_of_the_same_profile_fails_at_once(
    cas: Cas,
    cfg: AppConfig,
    phases: Phases,
    run_slot_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    with RunLock(cfg.state_dir, command="sync"), holder_process(run_slot_path):
        assert cas(command) == 1
    err = capsys.readouterr().err
    assert err.startswith("ERROR: Another CloudAlbumSync run is active")
    assert _started(phases) == []


def _release_during_wait(
    monkeypatch: pytest.MonkeyPatch, blocker: RunSlot, during: Callable[[], None]
) -> None:
    """Run `during` and free the lock the first time the waiting run sleeps."""

    def sleep(_seconds: float) -> None:
        during()
        blocker.release()

    monkeypatch.setattr("cloudalbumsync.cli.RunSlot", functools.partial(RunSlot, sleep=sleep))


def test_run_age_restarts_once_the_wait_is_over(
    cas: Cas, cfg: AppConfig, phases: Phases, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = RunSlot(profile="archive", command="sync")
    assert blocker.acquire(wait=False)
    owner = cfg.state_dir / lock_mod.LOCK_DIR_NAME / lock_mod.OWNER_FILE

    def age_the_run() -> None:
        data = json.loads(owner.read_text(encoding="utf-8"))
        data["started_at"] -= 7 * 3600
        owner.write_text(json.dumps(data), encoding="utf-8")
        assert inspect_lock(cfg.state_dir)["long_running"] is True

    _release_during_wait(monkeypatch, blocker, age_the_run)
    seen: list[bool] = []

    def transfer(*_args: object, **_kwargs: object) -> TransferRunResult:
        seen.append(inspect_lock(cfg.state_dir)["long_running"])
        return TransferRunResult("ok")

    phases["transfer"].side_effect = transfer
    assert cas("transfer") == 0
    assert seen == [False]


def test_pause_saved_during_the_wait_holds_the_run(
    cas: Cas,
    cfg: AppConfig,
    phases: Phases,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    blocker = RunSlot(profile="archive", command="sync")
    assert blocker.acquire(wait=False)

    def pause() -> None:
        save_pause(cfg.state_dir, now_ts=1.0, hours=None)

    _release_during_wait(monkeypatch, blocker, pause)
    assert cas("sync") == 0
    assert json.loads(capsys.readouterr().out)["spool"]["status"] == "paused_user"
    assert _started(phases) == []
    phases["notify"].assert_not_called()


def test_config_label(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conf = tmp_path.resolve() / "conf"
    monkeypatch.setattr(profiles, "CONFIG_DIR", conf)
    label = profiles.config_label
    assert label("archive", conf / "profiles" / "archive.yaml") == "archive"
    assert label(None, conf / "config.yaml") == "default"
    assert label(None, None) == "default"
    assert label(None, tmp_path / "config.yaml") == "custom config"
