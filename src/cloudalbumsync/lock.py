"""Process-identity-aware run lock resisting split-brain reaps and PID recycling."""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, resolve_trusted_binary
from .exceptions import LockHeldError

LONG_RUNNING_WARN_SECONDS = 6 * 3600
LOCK_DIR_NAME = "run.lock"
OWNER_FILE = "owner.json"


def get_boot_time() -> str:
    """Return a stable identifier for the current OS boot session."""
    if sys.platform == "darwin":
        try:
            sysctl = resolve_trusted_binary("sysctl")
            proc = subprocess.run(
                [sysctl, "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
    proc_stat = Path("/proc/stat")
    if proc_stat.is_file():
        for line in proc_stat.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("btime "):
                return line.strip()
    return "unknown"


def get_proc_start(pid: int) -> str:
    """Return process start timestamp string for PID-reuse detection."""
    if pid <= 0:
        return ""
    try:
        ps_bin = resolve_trusted_binary("ps")
        proc = subprocess.run(
            [ps_bin, "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


class RunLock:
    """Atomic directory lock with boot-time/lstart stale reaping and heartbeat updates."""

    def __init__(self, state_dir: Path, *, command: str = "sync") -> None:
        self.state_dir = state_dir.resolve()
        self.command = command
        self._held = False
        self._started_at = 0.0
        self._boot_time = get_boot_time()
        self._proc_start = get_proc_start(os.getpid())

    @property
    def lock_path(self) -> Path:
        return self.state_dir / LOCK_DIR_NAME

    def _read_owner(self, lock_dir: Path) -> dict[str, Any] | None:
        try:
            with PinnedDir(lock_dir) as pinned:
                raw = json.loads(pinned.read_text(OWNER_FILE))
                return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _is_stale(self, owner: dict[str, Any] | None) -> tuple[bool, str]:
        if owner is None:
            try:
                age = time.time() - self.lock_path.stat().st_mtime
            except OSError:
                return True, "lock directory vanished"
            if age < 10.0:
                return False, "owner metadata still initializing"
            return True, "missing or unreadable owner metadata"
        owner_boot = str(owner.get("boot_time", ""))
        if owner_boot and self._boot_time != "unknown" and owner_boot != self._boot_time:
            return True, "lock belongs to a previous OS boot"
        try:
            pid = int(owner.get("pid", 0) or 0)
        except (TypeError, ValueError):
            return True, "owner metadata has an invalid pid"
        if not _pid_alive(pid):
            return True, f"owner pid {pid} is no longer running"
        recorded_start = str(owner.get("proc_start", ""))
        current_start = get_proc_start(pid)
        if recorded_start and current_start and recorded_start != current_start:
            return True, f"pid {pid} was recycled"
        return False, ""

    def _reap_lock(self) -> None:
        graveyard = self.state_dir / f"{LOCK_DIR_NAME}.stale.{os.getpid()}.{int(time.time())}"
        try:
            os.rename(self.lock_path, graveyard)
        except FileNotFoundError:
            return
        shutil.rmtree(graveyard, ignore_errors=True)

    def _write_owner(self, now_ts: float) -> None:
        payload = {
            "pid": os.getpid(),
            "boot_time": self._boot_time,
            "proc_start": self._proc_start,
            "hostname": socket.gethostname(),
            "started_at": self._started_at,
            "heartbeat_ts": now_ts,
            "command": self.command,
        }
        with PinnedDir(self.lock_path) as pinned:
            pinned.write_atomic(
                OWNER_FILE, json.dumps(payload, indent=2, sort_keys=True), mode=0o600
            )

    def acquire(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                os.mkdir(self.lock_path, 0o700)
                self._started_at = time.time()
                self._write_owner(self._started_at)
                self._held = True
                return
            except FileExistsError:
                owner = self._read_owner(self.lock_path)
                stale, _reason = self._is_stale(owner)
                if stale:
                    self._reap_lock()
                    continue
                pid = owner.get("pid") if owner else "unknown"
                raise LockHeldError(f"Another CloudAlbumSync run is active (pid={pid})") from None
        raise LockHeldError("Could not acquire run lock after reaping stale lock")

    def heartbeat(self) -> None:
        if self._held:
            self._write_owner(time.time())

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        owner = self._read_owner(self.lock_path)
        if owner is None:
            return
        try:
            owner_pid = int(owner.get("pid", 0) or 0)
        except (TypeError, ValueError):
            return
        if owner_pid != os.getpid():
            return
        if self._proc_start and str(owner.get("proc_start", "")) != self._proc_start:
            return
        shutil.rmtree(self.lock_path, ignore_errors=True)

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def inspect_lock(state_dir: Path) -> dict[str, Any]:
    """Return lock health metadata without modifying or reaping anything."""
    lock_dir = state_dir.resolve() / LOCK_DIR_NAME
    if not lock_dir.exists():
        return {"held": False, "stale": False, "age_seconds": 0.0, "long_running": False}
    try:
        with PinnedDir(lock_dir) as pinned:
            owner = json.loads(pinned.read_text(OWNER_FILE))
    except Exception:
        return {"held": True, "stale": True, "age_seconds": 0.0, "long_running": False}
    started = float(owner.get("started_at", 0.0) or 0.0)
    age = max(0.0, time.time() - started) if started > 0 else 0.0
    pid = int(owner.get("pid", 0) or 0)
    alive = _pid_alive(pid)
    return {
        "held": True,
        "stale": not alive,
        "pid": pid,
        "command": owner.get("command", ""),
        "age_seconds": round(age, 1),
        "long_running": alive and age > LONG_RUNNING_WARN_SECONDS,
    }
