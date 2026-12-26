"""Gate deciding how much of a run may proceed, and the record of the exports it held.

Evaluating the gate writes nothing, except that the first check of a run may compile the network
helper into its cache. Only `cas sync` and `cas export` save or clear the record
(`export_hold.json`); status, doctor and MCP just read it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from ._safe_io import PinnedDir
from .exceptions import PauseStateError, UnsafePathError
from .models import NetworkConfig, PowerConfig
from .network_cost import read_network_state
from .pause import INDEFINITE_PAUSE_WARN_SECONDS, _format_utc, _parse_utc, load_pause
from .power import read_power_state

# `flush_only` drains the spool and runs the bridge, but downloads nothing.
GateMode = Literal["full", "flush_only", "pause"]
HELD_STATUSES = frozenset({"paused_user", "paused_power", "paused_network"})
# Holds the user did not ask for, so they are recorded and shown by `cas status`.
AUTOMATIC_HOLD_STATUSES = HELD_STATUSES - {"paused_user"}
# A flush that found another profile running; not a gate rule, so not in `HELD_STATUSES`.
SKIPPED_BUSY = "skipped_busy"

EXPORT_HOLD_FILE = "export_hold.json"
EXPORT_HOLD_WARN_SECONDS = INDEFINITE_PAUSE_WARN_SECONDS
MAX_EXPORT_HOLD_BYTES = 64 * 1024


@dataclass(frozen=True)
class RunGate:
    """What may run, plus the result status and detail to report for a held phase."""

    mode: GateMode
    status: str = ""
    detail: str = ""


def evaluate_run_gate(
    state_dir: Path,
    *,
    now_ts: float,
    power: PowerConfig | None = None,
    network: NetworkConfig | None = None,
    compile_helper: bool = False,
) -> RunGate:
    """Return the gate at `now_ts`; an expired or invalid pause does not hold runs.

    A user pause is reported ahead of the automatic holds, of which the strictest wins. A policy
    that is not passed holds nothing. `compile_helper` lets the network rule compile its helper.
    """
    try:
        pause = load_pause(state_dir, now_ts=now_ts)
    except PauseStateError:
        pause = None  # `cas status` already warns about the invalid file
    if pause is not None:
        end = pause.to_dict()["paused_until"]
        return RunGate(mode="pause", status="paused_user", detail=f"paused_until={end}")
    holds = [] if power is None else _power_holds(power)
    if network is not None and not any(hold.mode == "pause" for hold in holds):
        holds += _network_holds(network, state_dir, compile_helper=compile_helper)
    return _strictest(holds)


def _strictest(holds: list[RunGate]) -> RunGate:
    """Combine the matching rules; of equally strict ones, the first gives the status."""
    if not holds:
        return RunGate(mode="full")
    mode: GateMode = "pause" if any(hold.mode == "pause" for hold in holds) else "flush_only"
    deciding = [hold for hold in holds if hold.mode == mode]
    detail = ", ".join(hold.detail for hold in deciding)
    return RunGate(mode=mode, status=deciding[0].status, detail=detail)


def _power_holds(policy: PowerConfig) -> list[RunGate]:
    """Return the matching power rules; an `unknown` reading matches none."""
    if policy.on_battery == "full" and not policy.respect_low_power_mode:
        return []
    state = read_power_state()
    holds: list[RunGate] = []
    if state.source == "battery" and policy.on_battery != "full":
        holds.append(RunGate(policy.on_battery, "paused_power", "power_source=battery"))
    if state.low_power_mode == "on" and policy.respect_low_power_mode:
        holds.append(RunGate("flush_only", "paused_power", "low_power_mode=on"))
    return holds


def _network_holds(
    policy: NetworkConfig, state_dir: Path, *, compile_helper: bool
) -> list[RunGate]:
    """Return the matching network rules; a connection that cannot be read matches none."""
    if policy.on_expensive == "full":
        return []
    state = read_network_state(state_dir, compile_helper=compile_helper)
    if state is None:
        return []
    holds: list[RunGate] = []
    if state.expensive:
        holds.append(RunGate(policy.on_expensive, "paused_network", "network=expensive"))
    if state.constrained:
        holds.append(RunGate(policy.on_expensive, "paused_network", "network=constrained"))
    return holds


@dataclass(frozen=True)
class ExportHold:
    """Automatic holds since the last export that ran; `status` is untrusted text from a file."""

    first_held_at: datetime
    last_held_at: datetime
    status: str

    def is_overdue(self, now_ts: float) -> bool:
        return now_ts - self.first_held_at.timestamp() >= EXPORT_HOLD_WARN_SECONDS

    def to_dict(self) -> dict[str, str]:
        return {
            "first_held_at": _format_utc(self.first_held_at),
            "last_held_at": _format_utc(self.last_held_at),
            "status": self.status,
        }


def save_export_hold(state_dir: Path, *, now_ts: float, status: str) -> None:
    """Record a hold at `now_ts`, keeping the time of the first one; raises `OSError`."""
    now = datetime.fromtimestamp(math.floor(now_ts), UTC)
    previous = load_export_hold(state_dir)
    # A first hold in the future comes from a wrong clock and would delay the warning.
    first = previous.first_held_at if previous and previous.first_held_at <= now else now
    hold = ExportHold(first_held_at=first, last_held_at=now, status=status)
    content = json.dumps(hold.to_dict(), indent=2, sort_keys=True)
    with PinnedDir(state_dir, create=True) as pinned:
        pinned.write_atomic(EXPORT_HOLD_FILE, content, mode=0o600)


def load_export_hold(state_dir: Path) -> ExportHold | None:
    """Return the recorded hold; a missing, unreadable or invalid record counts as none."""
    try:
        with PinnedDir(state_dir) as pinned:
            text = pinned.read_text(EXPORT_HOLD_FILE, max_bytes=MAX_EXPORT_HOLD_BYTES)
        return _parse_export_hold(json.loads(text))
    except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError):
        return None


def clear_export_hold(state_dir: Path) -> None:
    """Remove the record, valid or not; a missing file or directory is fine."""
    try:
        with PinnedDir(state_dir) as pinned:
            pinned.unlink(EXPORT_HOLD_FILE)
    except FileNotFoundError:
        return


def _parse_export_hold(raw: object) -> ExportHold:
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    status = raw.get("status")
    if not isinstance(status, str) or not status:
        raise ValueError("status must be a non-empty string")
    first = _parse_utc(raw.get("first_held_at"), "first_held_at")
    last = _parse_utc(raw.get("last_held_at"), "last_held_at")
    if last < first:
        raise ValueError("last_held_at must not be before first_held_at")
    return ExportHold(first_held_at=first, last_held_at=last, status=status)
