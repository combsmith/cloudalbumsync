"""Read-only gate deciding how much of a run may proceed: the user pause and the power policy."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .exceptions import PauseStateError
from .models import PowerConfig
from .pause import load_pause
from .power import read_power_state

# `flush_only` drains the spool and runs the bridge, but downloads nothing.
GateMode = Literal["full", "flush_only", "pause"]
HELD_STATUSES = frozenset({"paused_user", "paused_power"})


@dataclass(frozen=True)
class RunGate:
    """What may run, plus the result status and detail to report for a held phase."""

    mode: GateMode
    status: str = ""
    detail: str = ""


def evaluate_run_gate(
    state_dir: Path, *, now_ts: float, power: PowerConfig | None = None
) -> RunGate:
    """Return the gate at `now_ts`; an expired or invalid pause does not hold runs.

    A user pause is reported ahead of a power hold. Without `power`, only the pause counts.
    """
    try:
        pause = load_pause(state_dir, now_ts=now_ts)
    except PauseStateError:
        pause = None  # `cas status` already warns about the invalid file
    if pause is not None:
        end = pause.to_dict()["paused_until"]
        return RunGate(mode="pause", status="paused_user", detail=f"paused_until={end}")
    return RunGate(mode="full") if power is None else _evaluate_power(power)


def _evaluate_power(policy: PowerConfig) -> RunGate:
    """Apply the strictest matching power rule; an `unknown` reading matches no rule."""
    if policy.on_battery == "full" and not policy.respect_low_power_mode:
        return RunGate(mode="full")
    state = read_power_state()
    holds: list[tuple[GateMode, str]] = []
    if state.source == "battery" and policy.on_battery != "full":
        holds.append((policy.on_battery, "power_source=battery"))
    if state.low_power_mode == "on" and policy.respect_low_power_mode:
        holds.append(("flush_only", "low_power_mode=on"))
    if not holds:
        return RunGate(mode="full")
    mode: GateMode = "pause" if any(rule == "pause" for rule, _ in holds) else "flush_only"
    reasons = ", ".join(reason for rule, reason in holds if rule == mode)
    return RunGate(mode=mode, status="paused_power", detail=reasons)
