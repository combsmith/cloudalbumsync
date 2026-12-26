"""The saved result of the last final heartbeat ping of `cas sync` and of `cas flush`.

An `unsent` record keeps its payload, so that the next run of the other command can deliver it.
There is one file per command, because a flush can run while a sync is active. The files never
contain a ping URL, and they are read as untrusted input.
"""

from __future__ import annotations

import json
import math
import stat
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir
from .exceptions import UnsafePathError
from .heartbeat import Heartbeat, HeartbeatCommand, PingResult, parse_payload, parse_result
from .pause import _format_utc, _parse_utc

MAX_RECORD_BYTES = 64 * 1024
# A late success must not hide a sync that no longer runs.
MAX_RESEND_AGE_SECONDS = 24 * 3600


@dataclass(frozen=True)
class HeartbeatRecord:
    """What became of a final ping; `heartbeat` is set only while the result is `unsent`."""

    time: datetime
    result: PingResult
    heartbeat: Heartbeat | None = None

    @classmethod
    def create(cls, result: PingResult, heartbeat: Heartbeat, *, now_ts: float) -> HeartbeatRecord:
        """Build the record of a ping sent at `now_ts`, in whole seconds like the saved file."""
        time = datetime.fromtimestamp(math.floor(now_ts), UTC)
        if result.outcome != "unsent":
            return cls(time, result)
        finished = heartbeat.finished_at
        if finished is not None:
            finished = finished.replace(microsecond=0)
        return cls(time, result, replace(heartbeat, finished_at=finished))

    def is_expired(self, now_ts: float) -> bool:
        """True when an `unsent` result is too old to be sent."""
        if self.heartbeat is None or self.heartbeat.finished_at is None:
            return False
        return now_ts - self.heartbeat.finished_at.timestamp() > MAX_RESEND_AGE_SECONDS

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "time": _format_utc(self.time),
            "outcome": self.result.outcome,
            "detail": self.result.detail,
        }
        if self.heartbeat is not None:
            data["payload"] = self.heartbeat.payload()
        return data


def record_file(command: HeartbeatCommand) -> str:
    return f"heartbeat_{command}.json"


def save_record(state_dir: Path, command: HeartbeatCommand, record: HeartbeatRecord) -> None:
    """Replace the record of `command`; raises `OSError` or `UnsafePathError`."""
    content = json.dumps(record.to_dict(), indent=2, sort_keys=True)
    with PinnedDir(state_dir, create=True) as pinned:
        pinned.write_atomic(record_file(command), content, mode=0o600)


def load_record(
    state_dir: Path, command: HeartbeatCommand, *, now_ts: float
) -> HeartbeatRecord | None:
    """Return the record of `command`; a missing, unreadable or invalid one counts as none."""
    try:
        with PinnedDir(state_dir) as pinned:
            text = pinned.read_text(record_file(command), max_bytes=MAX_RECORD_BYTES)
        return _parse_record(json.loads(text), command, now_ts)
    except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError):
        return None


def clear_record(state_dir: Path, command: HeartbeatCommand) -> None:
    """Remove the record, valid or not; a missing file or directory is fine."""
    try:
        with PinnedDir(state_dir) as pinned:
            pinned.unlink(record_file(command))
    except FileNotFoundError:
        return


def discard_unsent(state_dir: Path, command: HeartbeatCommand, *, now_ts: float) -> None:
    """Remove an `unsent` or invalid record; a `sent` or `rejected` one stays as history."""
    name = record_file(command)
    try:
        with PinnedDir(state_dir) as pinned:
            before = pinned.lstat(name)
            if before is None:
                return
            if not stat.S_ISREG(before.st_mode):
                pinned.unlink(name)
                return
            try:
                text = pinned.read_text(name, max_bytes=MAX_RECORD_BYTES)
                record: HeartbeatRecord | None = _parse_record(json.loads(text), command, now_ts)
            except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError):
                record = None
            if record is None or record.heartbeat is not None:
                pinned.unlink_if_matches(
                    name,
                    lambda st: (st.st_dev, st.st_ino) == (before.st_dev, before.st_ino),
                )
    except FileNotFoundError:
        return


def _parse_record(raw: object, command: HeartbeatCommand, now_ts: float) -> HeartbeatRecord:
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    time = _parse_utc(raw.get("time"), "time")
    if time.timestamp() > now_ts:
        raise ValueError("time must not be in the future")
    result = parse_result(raw.get("outcome"), raw.get("detail"))
    if result.outcome != "unsent":
        return HeartbeatRecord(time, result)
    heartbeat = parse_payload(raw.get("payload"))
    if heartbeat.command != command:
        raise ValueError("payload belongs to another command")
    if heartbeat.finished_at is None or heartbeat.finished_at > time:
        raise ValueError("finished_at must not be after time")
    return HeartbeatRecord(time, result, heartbeat)
