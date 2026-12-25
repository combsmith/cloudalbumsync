"""Failure-tolerant reader for the macOS power source and Low Power Mode (`pmset`)."""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from ._safe_io import resolve_trusted_binary
from .exceptions import UnsafePathError

PowerSource = Literal["ac", "battery", "unknown"]
LowPowerMode = Literal["on", "off", "unknown"]
Runner = Callable[..., subprocess.CompletedProcess[str]]

PMSET_TIMEOUT_SECONDS = 3.0
LOW_POWER_KEYS = frozenset({"lowpowermode", "powermode"})
_SOURCE_RE = re.compile(r"Now drawing from '([^']*)'")
_SOURCES: dict[str, PowerSource] = {"AC Power": "ac", "Battery Power": "battery"}


@dataclass(frozen=True)
class PowerState:
    """Power source and Low Power Mode at one moment; `unknown` when it cannot be read."""

    source: PowerSource = "unknown"
    low_power_mode: LowPowerMode = "unknown"


def parse_power_source(output: str) -> PowerSource:
    """Read the quoted source name from the first line of `pmset -g batt` output."""
    first = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")
    match = _SOURCE_RE.match(first)
    return _SOURCES.get(match.group(1), "unknown") if match else "unknown"


def parse_low_power_mode(output: str) -> LowPowerMode:
    """Read `lowpowermode` and `powermode` from `pmset -g` output.

    Only the value 1 means on: `powermode` uses 0 for automatic and 2 for high power.
    Lines without a numeric value are ignored.
    """
    values: set[str] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] in LOW_POWER_KEYS and fields[1].isdecimal():
            values.add(fields[1])
    if not values:
        return "unknown"
    return "on" if "1" in values else "off"


def _run_pmset(args: list[str], runner: Runner) -> str:
    """Return `pmset` standard output, or an empty string when the call fails."""
    try:
        proc = runner(
            [resolve_trusted_binary("pmset"), *args],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=PMSET_TIMEOUT_SECONDS,
            check=False,
        )
    except (UnsafePathError, OSError, subprocess.SubprocessError, UnicodeError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def read_power_state(*, runner: Runner | None = None) -> PowerState:
    """Report the current power state; off macOS or on failure the values are `unknown`."""
    if sys.platform != "darwin":
        return PowerState()
    run = runner or subprocess.run
    return PowerState(
        source=parse_power_source(_run_pmset(["-g", "batt"], run)),
        low_power_mode=parse_low_power_mode(_run_pmset(["-g"], run)),
    )
