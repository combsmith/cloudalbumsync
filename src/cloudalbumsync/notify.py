"""macOS Notification Center alerts passing text strictly through argv."""

from __future__ import annotations

import subprocess
import sys

from ._safe_io import resolve_trusted_binary
from .exceptions import UnsafePathError
from .sanitizers import terminal_safe_text

_NOTIFY_SCRIPT = r"""
on run argv
  display notification (item 2 of argv) with title (item 1 of argv)
end run
""".strip()


def send_notification(title: str, body: str) -> bool:
    """Display a macOS notification without interpolating strings into AppleScript source."""
    if sys.platform != "darwin":
        return False
    safe_title = terminal_safe_text(title)[:120]
    safe_body = terminal_safe_text(body)[:240]
    try:
        osascript = resolve_trusted_binary("osascript")
        proc = subprocess.run(
            [osascript, "-e", _NOTIFY_SCRIPT, safe_title, safe_body],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        return proc.returncode == 0
    except (UnsafePathError, OSError, subprocess.TimeoutExpired):
        return False
