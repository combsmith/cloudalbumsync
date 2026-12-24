from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.exceptions import LockHeldError
from cloudalbumsync.lock import LOCK_DIR_NAME, OWNER_FILE, RunLock, inspect_lock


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
