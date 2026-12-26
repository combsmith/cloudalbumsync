from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync import lock as lock_mod
from cloudalbumsync.exceptions import CloudAlbumSyncError, LockHeldError, UnsafePathError
from cloudalbumsync.lock import (
    LOCK_DIR_NAME,
    LONG_RUNNING_WARN_SECONDS,
    OWNER_FILE,
    RunLock,
    RunSlot,
    inspect_lock,
)
from tests.run_slot_holder import holder_process, let_go


def test_lock_acquire_heartbeat_release_and_contention(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    with RunLock(state, command="sync") as lock:
        info = inspect_lock(state)
        assert info["held"] is True
        assert info["stale"] is False
        assert info["long_running"] is False
        lock.heartbeat()
        with pytest.raises(LockHeldError):
            RunLock(state, command="flush").acquire()
    assert inspect_lock(state)["held"] is False


def test_lock_reaps_dead_pid_and_boot_mismatch_immediately(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock_dir = state / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True)
    (lock_dir / OWNER_FILE).write_text(
        json.dumps(
            {"pid": 999999, "boot_time": "old-boot", "proc_start": "Mon", "started_at": time.time()}
        ),
        encoding="utf-8",
    )
    with RunLock(state, command="sync"):
        assert inspect_lock(state)["pid"] == os.getpid()


def test_lock_does_not_reap_live_process_past_six_hours(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    with RunLock(state, command="sync") as lock:
        owner_path = lock.lock_path / OWNER_FILE
        data = json.loads(owner_path.read_text(encoding="utf-8"))
        data["started_at"] = time.time() - (7 * 3600)
        owner_path.write_text(json.dumps(data), encoding="utf-8")
        info = inspect_lock(state)
        assert info["long_running"] is True
        with pytest.raises(LockHeldError):
            RunLock(state, command="sync").acquire()


def test_lock_reaps_recycled_pid_by_proc_start(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock_dir = state / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True)
    (lock_dir / OWNER_FILE).write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "boot_time": "",
                "proc_start": "OLD START",
                "started_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    with (
        patch("cloudalbumsync.lock.get_proc_start", return_value="NEW START"),
        RunLock(state, command="sync"),
    ):
        assert inspect_lock(state)["held"] is True


def test_lock_grace_window_and_release_owner_check(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock_dir = state / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True)
    # Fresh empty lock dir must NOT be reaped during owner.json initialization.
    with pytest.raises(LockHeldError):
        RunLock(state, command="sync").acquire()

    # Aged empty lock dir IS reaped cleanly.
    old_ts = time.time() - 30.0
    os.utime(lock_dir, (old_ts, old_ts))
    with RunLock(state, command="sync") as lock:
        owner_path = lock.lock_path / OWNER_FILE
        data = json.loads(owner_path.read_text(encoding="utf-8"))
        data["pid"] = 999999
        owner_path.write_text(json.dumps(data), encoding="utf-8")
    # Ownership changed mid-run -> release() must NOT delete another owner's lock dir.
    assert lock_dir.exists()


def test_reap_refuses_when_lock_replaced_after_stale_observation(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock_dir = state / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True)
    contender = RunLock(state, command="sync")
    observed = contender._lock_inode()
    # A successor replaces the stale lock before the reap runs.
    lock_dir.rename(state / "old-lock")  # keep it alive so the inode cannot be reused
    lock_dir.mkdir()
    assert contender._reap_lock(observed) is False
    assert lock_dir.exists()
    assert contender._reap_lock(None) is False


def test_heartbeat_updates_timestamp_and_skips_replaced_lock(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    with RunLock(state, command="sync") as lock:
        owner_path = lock.lock_path / OWNER_FILE
        first = json.loads(owner_path.read_text(encoding="utf-8"))["heartbeat_ts"]
        with patch("cloudalbumsync.lock.time.time", return_value=first + 100.0):
            lock.heartbeat()
        assert json.loads(owner_path.read_text(encoding="utf-8"))["heartbeat_ts"] == first + 100.0
        lock._inode = (0, 0)  # lock directory was replaced under us
        lock.heartbeat()
        assert json.loads(owner_path.read_text(encoding="utf-8"))["heartbeat_ts"] == first + 100.0
        lock._inode = lock._lock_inode()


def test_failed_owner_write_does_not_leave_unowned_lock(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock = RunLock(state, command="sync")
    with (
        patch.object(RunLock, "_write_owner", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        lock.acquire()
    assert not (state / LOCK_DIR_NAME).exists()
    with RunLock(state, command="sync"):
        assert inspect_lock(state)["held"] is True


def test_boot_mismatch_alone_marks_live_owner_stale(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock_dir = state / LOCK_DIR_NAME
    lock_dir.mkdir(parents=True)
    (lock_dir / OWNER_FILE).write_text(
        json.dumps(
            {"pid": os.getpid(), "boot_time": "old-boot", "proc_start": "", "started_at": 1.0}
        ),
        encoding="utf-8",
    )
    with patch("cloudalbumsync.lock.get_boot_time", return_value="new-boot"):
        assert inspect_lock(state)["stale"] is True
        with RunLock(state, command="sync"):
            assert inspect_lock(state)["pid"] == os.getpid()


# --------------------------------------------------------------------------- shared run lock


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_run_slot_file_is_private_and_lines_name_the_run(
    run_slot_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    slot = RunSlot(profile="archive", command="sync")
    assert slot.acquire(wait=True) is True
    assert run_slot_path.stat().st_mode & 0o777 == 0o600
    recorded = json.loads(run_slot_path.read_text(encoding="utf-8"))
    assert (recorded["profile"], recorded["command"]) == ("archive", "sync")
    assert recorded["pid"] == os.getpid()
    slot.release()
    slot.release()  # a second release does nothing
    assert run_slot_path.read_text(encoding="utf-8") == ""
    out = capsys.readouterr()
    assert out.out == ""
    utc = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
    lines = out.err.splitlines()
    assert len(lines) == 2
    assert re.fullmatch(rf"{utc} run lock acquired by profile archive \(cas sync\)", lines[0])
    assert re.fullmatch(rf"{utc} run lock released by profile archive \(cas sync\)", lines[1])


def test_run_slot_tightens_the_mode_of_an_existing_file(run_slot_path: Path) -> None:
    run_slot_path.parent.mkdir(parents=True)
    run_slot_path.touch()
    run_slot_path.chmod(0o640)
    slot = RunSlot(profile="archive", command="sync")
    assert slot.acquire(wait=False)
    slot.release()
    assert run_slot_path.stat().st_mode & 0o777 == 0o600


def test_run_slot_skip_mode_reports_the_holder(
    run_slot_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with holder_process(run_slot_path):
        slot = RunSlot(profile="default", command="flush")
        assert slot.acquire(wait=False) is False
        assert slot.holder == "profile archive (cas sync)"
        slot.release()  # not held: must not disturb the holder
        assert RunSlot(profile="default", command="flush").acquire(wait=False) is False
    assert capsys.readouterr().err == ""


def test_run_slot_waits_until_the_holder_is_done(
    run_slot_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lock_mod, "RUN_SLOT_POLL_SECONDS", 0.02)
    with holder_process(run_slot_path) as proc:
        slot = RunSlot(profile="default", command="sync", max_wait=30.0)
        got: list[bool] = []
        waiter = threading.Thread(target=lambda: got.append(slot.acquire(wait=True)))
        waiter.start()
        waiter.join(timeout=0.3)
        assert waiter.is_alive()
        assert got == []
        let_go(proc)
        waiter.join(timeout=20)
        assert got == [True]
        slot.release()
    err = capsys.readouterr().err.splitlines()
    assert err[0] == "Waiting for profile archive (cas sync) to finish."
    assert ["acquired" in line for line in err[1:]] == [True, False]


def test_run_slot_maximum_wait(run_slot_path: Path) -> None:
    clock = FakeClock()
    with holder_process(run_slot_path):
        slot = RunSlot(profile="default", command="sync", clock=clock, sleep=clock.sleep)
        with pytest.raises(LockHeldError, match=r"6 h.* profile archive \(cas sync\)"):
            slot.acquire(wait=True)
    assert clock.now == pytest.approx(lock_mod.RUN_SLOT_MAX_WAIT_SECONDS)
    # The failed attempt left nothing locked.
    after = RunSlot(profile="default", command="sync")
    assert after.acquire(wait=False)
    after.release()


def test_run_slot_is_free_after_the_holder_is_killed(run_slot_path: Path) -> None:
    with holder_process(run_slot_path) as proc:
        proc.kill()
        proc.wait(timeout=10)
        assert "archive" in run_slot_path.read_text(encoding="utf-8")  # no cleanup happened
        slot = RunSlot(profile="default", command="flush")
        assert slot.acquire(wait=False) is True
        slot.release()


@pytest.mark.parametrize("left_over", ["dead", "[]", "{}", "{not json"])
def test_run_slot_never_names_a_run_that_is_not_the_holder(
    run_slot_path: Path, left_over: str
) -> None:
    """A new holder may not have written its name yet; the file then describes an older run."""
    if left_over == "dead":
        done = subprocess.Popen([sys.executable, "-c", ""])
        done.wait(timeout=30)
        left_over = json.dumps({"profile": "archive", "command": "sync", "pid": done.pid})
    run_slot_path.parent.mkdir(parents=True)
    run_slot_path.write_text(left_over, encoding="utf-8")
    fd = os.open(run_slot_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        clock = FakeClock()
        slot = RunSlot(profile="default", command="flush", clock=clock, sleep=clock.sleep)
        assert slot.acquire(wait=False) is False
        assert slot.holder == "another run"
        assert clock.now < 2.0
    finally:
        os.close(fd)


def test_run_slot_refuses_a_symlink_and_reports_other_errors(run_slot_path: Path) -> None:
    run_slot_path.parent.mkdir(parents=True)
    target = run_slot_path.parent / "target"
    target.write_text("keep", encoding="utf-8")
    run_slot_path.symlink_to(target)
    slot = RunSlot(profile="default", command="sync")
    with pytest.raises(UnsafePathError, match="symlink"):
        slot.acquire(wait=True)
    assert target.read_text(encoding="utf-8") == "keep"
    run_slot_path.unlink()
    run_slot_path.mkdir()
    with pytest.raises(CloudAlbumSyncError, match="shared run lock"):
        slot.acquire(wait=True)


def test_waiting_does_not_count_as_a_long_run(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    with RunLock(state, command="sync") as lock:
        later = time.time() + LONG_RUNNING_WARN_SECONDS + 60.0
        with patch("cloudalbumsync.lock.time.time", return_value=later):
            assert inspect_lock(state)["long_running"] is True
            lock.restart_clock()
            info = inspect_lock(state)
        assert info["long_running"] is False
        assert info["age_seconds"] == 0.0
    lock.restart_clock()  # not held any more: must not recreate anything
    assert inspect_lock(state)["held"] is False
