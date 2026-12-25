"""User-requested pause persisted as `pause_state.json` (never touched by read-only callers)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ._safe_io import PinnedDir
from .exceptions import PauseStateError, UnsafePathError
from .sanitizers import terminal_safe_text

PAUSE_STATE_FILE = "pause_state.json"
DEFAULT_PAUSE_HOURS = 4.0
INDEFINITE = "indefinite"
INDEFINITE_PAUSE_WARN_SECONDS = 7 * 24 * 3600
MAX_REASON_CHARS = 200
MAX_PAUSE_STATE_BYTES = 64 * 1024


@dataclass(frozen=True)
class PauseState:
    """One saved pause; `paused_until` is None for an indefinite pause."""

    paused_at: datetime
    paused_until: datetime | None
    reason: str = ""

    def is_active(self, now_ts: float) -> bool:
        return self.paused_until is None or now_ts < self.paused_until.timestamp()

    def is_overdue(self, now_ts: float) -> bool:
        """True for an indefinite pause old enough that it may have been forgotten."""
        age = now_ts - self.paused_at.timestamp()
        return self.paused_until is None and age >= INDEFINITE_PAUSE_WARN_SECONDS

    def to_dict(self) -> dict[str, str]:
        until = INDEFINITE if self.paused_until is None else _format_utc(self.paused_until)
        out = {"paused_until": until, "paused_at": _format_utc(self.paused_at)}
        if self.reason:
            out["reason"] = self.reason
        return out


def save_pause(
    state_dir: Path, *, now_ts: float, hours: float | None, reason: str = ""
) -> PauseState:
    """Atomically replace the saved pause; `hours=None` pauses until resumed."""
    pause = PauseState(
        paused_at=datetime.fromtimestamp(math.floor(now_ts), UTC),
        paused_until=None if hours is None else _end_time(now_ts, hours),
        reason=_clean_reason(reason),
    )
    content = json.dumps(pause.to_dict(), indent=2, sort_keys=True)
    try:
        with PinnedDir(state_dir, create=True) as pinned:
            pinned.write_atomic(PAUSE_STATE_FILE, content, mode=0o600)
    except OSError as exc:
        raise PauseStateError(f"Cannot write {PAUSE_STATE_FILE}: {exc}") from exc
    return pause


def load_pause(state_dir: Path, *, now_ts: float) -> PauseState | None:
    """Return the pause active at `now_ts`, or None; raise `PauseStateError` if invalid."""
    try:
        with PinnedDir(state_dir) as pinned:
            text = pinned.read_text(PAUSE_STATE_FILE, max_bytes=MAX_PAUSE_STATE_BYTES)
            pause = _parse(json.loads(text))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError) as exc:
        raise PauseStateError(f"{PAUSE_STATE_FILE} is unreadable or invalid: {exc}") from exc
    return pause if pause.is_active(now_ts) else None


def clear_pause(state_dir: Path) -> None:
    """Remove any saved pause, valid or not; a missing file or directory is fine."""
    try:
        with PinnedDir(state_dir) as pinned:
            pinned.unlink(PAUSE_STATE_FILE)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PauseStateError(f"Cannot remove {PAUSE_STATE_FILE}: {exc}") from exc


def _end_time(now_ts: float, hours: float) -> datetime:
    if not math.isfinite(hours) or hours <= 0:
        raise PauseStateError(f"--hours must be a finite number greater than zero, got {hours}")
    try:
        # Round up to whole seconds so a pause never ends earlier than requested.
        return datetime.fromtimestamp(math.ceil(now_ts + hours * 3600), UTC)
    except (OverflowError, ValueError, OSError) as exc:
        raise PauseStateError(f"--hours is too large to give a valid date: {hours}") from exc


def _parse(raw: object) -> PauseState:
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    until = raw.get("paused_until")
    reason = raw.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("reason must be a string")
    paused_at = _parse_utc(raw.get("paused_at"), "paused_at")
    paused_until = None if until == INDEFINITE else _parse_utc(until, "paused_until")
    if paused_until is not None and paused_until <= paused_at:
        raise ValueError("paused_until must be after paused_at")
    return PauseState(paused_at=paused_at, paused_until=paused_until, reason=_clean_reason(reason))


def _parse_utc(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO-8601 string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a UTC offset")
    return parsed.astimezone(UTC)


def _format_utc(value: datetime) -> str:
    # The `T...Z` form is not mistaken for an IPv6 address by `redact_sensitive_text`.
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_reason(reason: str) -> str:
    """Make untrusted text printable: no escapes, control characters or lone surrogates."""
    printable = reason.encode("utf-8", "replace").decode("utf-8")
    return terminal_safe_text(printable).strip()[:MAX_REASON_CHARS]
