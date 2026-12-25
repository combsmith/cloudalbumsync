"""Read-only gate deciding how much of a scheduled run may proceed right now."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .exceptions import PauseStateError
from .pause import load_pause

# `flush_only` (drain the spool, download nothing) is reserved for the battery policy.
GateMode = Literal["full", "flush_only", "pause"]


@dataclass(frozen=True)
class RunGate:
    """What may run, plus the result status and detail to report when a run is held."""

    mode: GateMode
    status: str = ""
    detail: str = ""


def evaluate_run_gate(state_dir: Path, *, now_ts: float) -> RunGate:
    """Return the gate at `now_ts`; an expired or invalid pause does not hold runs."""
    try:
        pause = load_pause(state_dir, now_ts=now_ts)
    except PauseStateError:
        pause = None  # `cas status` already warns about the invalid file
    if pause is None:
        return RunGate(mode="full")
    end = pause.to_dict()["paused_until"]
    return RunGate(mode="pause", status="paused_user", detail=f"paused_until={end}")
