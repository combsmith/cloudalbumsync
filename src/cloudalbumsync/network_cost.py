"""Failure-tolerant reader for metered connections: phone hotspots and Low Data Mode.

A small bundled Swift helper asks macOS; it reports two flags and no network names or addresses.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from ._safe_io import resolve_trusted_binary
from .exceptions import MetadataBridgeError, UnsafePathError
from .models import NetworkConfig
from .swift_helper import SwiftHelper, compile_swift_helper, find_swift_helper

NETWORK_HELPER = SwiftHelper(template="NetworkCostHelper", binary_prefix="cas-network-cost")
HELPER_TIMEOUT_SECONDS = 5.0
XCODE_SELECT_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class NetworkState:
    """How macOS classifies the current connection."""

    expensive: bool
    constrained: bool


def parse_network_state(output: str) -> NetworkState | None:
    """Read the helper's JSON object; anything but exactly the two booleans gives None."""
    try:
        raw = json.loads(output)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or raw.keys() != {"expensive", "constrained"}:
        return None
    if not all(isinstance(value, bool) for value in raw.values()):
        return None
    return NetworkState(expensive=raw["expensive"], constrained=raw["constrained"])


def read_network_state(state_dir: Path, *, compile_helper: bool) -> NetworkState | None:
    """Return the state of the current connection, or None when it cannot be determined.

    Compiling can take two minutes, so without `compile_helper` only a cached helper is used.
    """
    if sys.platform != "darwin":
        return None
    try:
        binary = (
            compile_swift_helper(state_dir, NETWORK_HELPER, find_swiftc=_find_swiftc)
            if compile_helper
            else find_swift_helper(state_dir, NETWORK_HELPER)
        )
        return None if binary is None else parse_network_state(_run([str(binary)]))
    except (
        MetadataBridgeError,
        UnsafePathError,
        OSError,
        subprocess.SubprocessError,
        UnicodeError,
    ):
        return None


def _run(cmd: list[str], *, timeout: float = HELPER_TIMEOUT_SECONDS) -> str:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    ).stdout


def _find_swiftc() -> str:
    """Locate `swiftc`, but only when the Command Line Tools (or Xcode) are installed.

    Without them `/usr/bin/swiftc` is a stub that opens Apple's install dialog.
    """
    xcode_select = resolve_trusted_binary("xcode-select")
    selected = _run([xcode_select, "-p"], timeout=XCODE_SELECT_TIMEOUT_SECONDS).strip()
    if not selected or not Path(selected).is_dir():
        raise UnsafePathError("the Xcode Command Line Tools are not installed")
    return resolve_trusted_binary("swiftc")


def network_policy_check(state_dir: Path, policy: NetworkConfig) -> dict[str, str]:
    """Describe for `cas doctor` whether the policy is active; never compiles or runs anything.

    An inactive policy is `not_available` rather than an error: exports work without it.
    """
    if policy.on_expensive == "full":
        return {"status": "ok", "summary": "network.on_expensive is full: no connection is held"}
    if sys.platform != "darwin":
        return {
            "status": "not_available",
            "summary": "network.on_expensive is not active: it needs macOS",
        }
    if find_swift_helper(state_dir, NETWORK_HELPER) is None:
        return {
            "status": "not_available",
            "summary": "network.on_expensive is not active: there is no compiled helper",
            "step": (
                "The next `cas sync`, `cas export` or `cas flush` compiles it if the Xcode "
                "Command Line Tools are installed (`xcode-select --install`)."
            ),
        }
    return {"status": "ok", "summary": f"network.on_expensive is {policy.on_expensive}"}
