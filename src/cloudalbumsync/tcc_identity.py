"""Capture and compare the Python interpreter's code-signing identity.

macOS keeps a privacy (TCC) grant across a binary update only when the new binary satisfies
the same designated requirement. This module records the interpreter's real path and
`codesign` identity, saves it as a baseline in `state_dir`, and reports drift so callers can
warn that an upgrade has invalidated Full Disk Access or Automation grants. It never opens
`TCC.db`.
"""

from __future__ import annotations

import json
import platform
import re
import subprocess
import sys
import sysconfig
from dataclasses import asdict, dataclass, fields
from enum import StrEnum
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, resolve_trusted_binary
from .exceptions import UnsafePathError
from .sanitizers import terminal_safe_text

BASELINE_FILE = "tcc_identity.json"
SCHEMA_VERSION = 1
MAX_BASELINE_BYTES = 64 * 1024
CODESIGN_TIMEOUT_SECONDS = 10.0
STATUS_TIMEOUT_SECONDS = 3.0  # evaluate_health runs every 15 minutes from SwiftBar
DRIFT_SUMMARY = (
    "An upgrade changed the Python binary that holds your macOS privacy grants. "
    "Scheduled runs may fail until you grant access again."
)
# Each step stays below the 240-character cap that `mcp_safe_text` applies to one string.
REGRANT_STEPS = (
    "Open System Settings > Privacy & Security > Full Disk Access and grant access to every "
    "listed binary.",
    "Open System Settings > Privacy & Security > Automation and allow the same binaries to "
    "control Photos.",
)
REINSTALL_STEP = (
    "Then run `cas launchd install` again to record the new binary "
    "(for a named profile: `cas --profile NAME launchd install`)."
)
_REASON_MAX_LEN = 200

# The value patterns keep trailing blanks, because matching them lazily takes quadratic time.
_TRAILING_BLANKS = " \t"
_CDHASH_RE = re.compile(r"^CDHash=([0-9A-Fa-f]{40,64})[ \t]*$", re.MULTILINE)
_DESIGNATED_RE = re.compile(r"^#?[ \t]*designated[ \t]*=>[ \t]*(\S.*)", re.MULTILINE)
_TEAM_RE = re.compile(r"^TeamIdentifier=(\S.*)", re.MULTILINE)
_ADHOC_DR_RE = re.compile(r'^cdhash\s+H"[0-9A-Fa-f]+"$')
_UNSIGNED_MARKER = "not signed at all"


class CaptureStatus(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class BaselineStatus(StrEnum):
    LOADED = "loaded"
    MISSING = "no_baseline"
    UNREADABLE = "unreadable"


class IdentityOutcome(StrEnum):
    UNAVAILABLE = "unavailable"
    NO_BASELINE = "no_baseline"
    UNREADABLE = "unreadable"
    UNCHANGED = "unchanged"
    DRIFT = "drift"


@dataclass(frozen=True)
class InterpreterIdentity:
    """Code-signing identity of the running Python interpreter."""

    executable: str
    python_version: str
    app_executable: str
    cdhash: str
    designated_requirement: str
    team_id: str

    @property
    def binaries(self) -> tuple[str, ...]:
        """Every recorded binary that macOS may attribute a privacy grant to."""
        return tuple(dict.fromkeys(p for p in (self.executable, self.app_executable) if p))

    @property
    def is_adhoc(self) -> bool:
        """True when the designated requirement is a bare cdhash (grants die on upgrade)."""
        return _ADHOC_DR_RE.match(self.designated_requirement) is not None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "is_adhoc": self.is_adhoc}

    @classmethod
    def from_dict(cls, raw: object) -> InterpreterIdentity:
        if not isinstance(raw, dict):
            raise ValueError("identity must be a JSON object")
        values: dict[str, str] = {}
        for field in fields(cls):
            value = raw.get(field.name)
            if not isinstance(value, str):
                raise ValueError(f"identity field {field.name!r} must be a string")
            values[field.name] = value
        return cls(**values)


@dataclass(frozen=True)
class IdentityCapture:
    """Result of capturing the current identity; `identity` is None when unavailable."""

    status: CaptureStatus
    identity: InterpreterIdentity | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "identity": self.identity.to_dict() if self.identity else None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BaselineLoad:
    """Result of loading the saved baseline; `identity` is set only when loaded."""

    status: BaselineStatus
    identity: InterpreterIdentity | None
    reason: str


@dataclass(frozen=True)
class IdentityComparison:
    """Typed comparison of the current identity against the saved baseline."""

    outcome: IdentityOutcome
    current: InterpreterIdentity | None
    baseline: InterpreterIdentity | None
    changed_fields: tuple[str, ...] = ()
    cdhash_changed: bool = False
    reason: str = ""

    @property
    def is_drift(self) -> bool:
        return self.outcome is IdentityOutcome.DRIFT

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "current": self.current.to_dict() if self.current else None,
            "baseline": self.baseline.to_dict() if self.baseline else None,
            "changed_fields": list(self.changed_fields),
            "cdhash_changed": self.cdhash_changed,
            "reason": self.reason,
        }


def _unavailable(reason: str) -> IdentityCapture:
    return IdentityCapture(status=CaptureStatus.UNAVAILABLE, identity=None, reason=reason)


def _short(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return terminal_safe_text(first)[:_REASON_MAX_LEN]


def parse_codesign_output(text: str) -> tuple[str, str, str]:
    """Extract `(cdhash, designated_requirement, team_id)` from `codesign -dvvv -r-` output.

    Raises `ValueError` when the cdhash or designated requirement is missing. A team ID of
    `not set` (ad-hoc signatures) is returned as an empty string.
    """
    cdhash = _CDHASH_RE.search(text)
    designated = _DESIGNATED_RE.search(text)
    if cdhash is None or designated is None:
        raise ValueError("missing CDHash or designated requirement")
    team = _TEAM_RE.search(text)
    team_id = team.group(1).rstrip(_TRAILING_BLANKS) if team else ""
    if team_id == "not set":
        team_id = ""
    return cdhash.group(1).lower(), designated.group(1).rstrip(_TRAILING_BLANKS), team_id


def _python_framework() -> str:
    """The `PYTHONFRAMEWORK` build variable, or "" when sysconfig cannot supply it."""
    try:
        return str(sysconfig.get_config_var("PYTHONFRAMEWORK") or "")
    except (ImportError, OSError):
        return ""


def _framework_app_path(base_prefix: str, framework_name: str) -> str:
    if not framework_name:
        return ""
    app = Path(base_prefix) / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    try:
        return str(app.resolve()) if app.is_file() else ""
    except (OSError, RuntimeError):  # symlink loop or permission error: treat as no app bundle
        return ""


def _run_codesign(codesign: str, target: str, timeout: float) -> IdentityCapture | str:
    """Return combined stdout+stderr on success, or an unavailable capture on failure."""
    try:
        proc = subprocess.run(
            [codesign, "-d", "-vvv", "-r-", target],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _unavailable(f"codesign timed out after {timeout:g}s")
    except OSError as exc:
        return _unavailable(f"codesign could not be run: {_short(str(exc))}")
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    if proc.returncode != 0:
        if _UNSIGNED_MARKER in output:
            return _unavailable("interpreter is not code-signed")
        detail = _short(proc.stderr or proc.stdout or "")
        return _unavailable(f"codesign exited {proc.returncode}: {detail}")
    return output


def capture_identity(
    *,
    executable: str | None = None,
    base_prefix: str | None = None,
    framework_name: str | None = None,
    timeout: float = CODESIGN_TIMEOUT_SECONDS,
) -> IdentityCapture:
    """Capture the interpreter's identity; never raises, returns "unavailable" with a reason."""
    if sys.platform != "darwin":
        return _unavailable("code-signing identity is only available on macOS")
    try:
        codesign = resolve_trusted_binary("codesign")
    except UnsafePathError:
        return _unavailable("codesign not found in trusted system directories")
    try:
        real = str(Path(executable if executable is not None else sys.executable).resolve())
    except (OSError, RuntimeError) as exc:
        return _unavailable(f"cannot resolve interpreter path: {_short(str(exc))}")
    framework = framework_name if framework_name is not None else _python_framework()
    app_executable = _framework_app_path(
        base_prefix if base_prefix is not None else sys.base_prefix, framework
    )
    output = _run_codesign(codesign, real, timeout)
    if isinstance(output, IdentityCapture):
        return output
    try:
        cdhash, requirement, team_id = parse_codesign_output(output)
    except ValueError as exc:
        return _unavailable(f"unexpected codesign output: {exc}")
    identity = InterpreterIdentity(
        executable=real,
        python_version=platform.python_version(),
        app_executable=app_executable,
        cdhash=cdhash,
        designated_requirement=requirement,
        team_id=team_id,
    )
    return IdentityCapture(status=CaptureStatus.AVAILABLE, identity=identity, reason="")


def save_baseline(state_dir: Path, identity: InterpreterIdentity) -> Path:
    """Atomically write the baseline as `state_dir/tcc_identity.json` with mode `0600`."""
    payload = json.dumps(
        {"schema_version": SCHEMA_VERSION, "identity": identity.to_dict()},
        indent=2,
        sort_keys=True,
    )
    with PinnedDir(state_dir, create=True) as pinned:
        return pinned.write_atomic(BASELINE_FILE, payload + "\n", mode=0o600)


def _read_bounded(state_dir: Path) -> str:
    with PinnedDir(state_dir) as pinned, pinned.open_text(BASELINE_FILE) as handle:
        # read() with large size reads the whole file; size is in characters for text mode.
        # Encode back to bytes to measure actual byte count, not character count.
        text = handle.read(MAX_BASELINE_BYTES + 1)
    if len(text.encode("utf-8")) > MAX_BASELINE_BYTES:
        raise ValueError(f"baseline is too large (> {MAX_BASELINE_BYTES} bytes)")
    return text


def load_baseline(state_dir: Path) -> BaselineLoad:
    """Load the saved baseline; never raises for missing, corrupt or unsafe files."""
    try:
        text = _read_bounded(state_dir)
    except FileNotFoundError:
        return BaselineLoad(status=BaselineStatus.MISSING, identity=None, reason="")
    except (OSError, UnsafePathError, ValueError) as exc:
        return _unreadable(exc)
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"expected schema_version {SCHEMA_VERSION} object")
        identity = InterpreterIdentity.from_dict(raw.get("identity"))
    except (ValueError, RecursionError) as exc:
        return _unreadable(exc)
    return BaselineLoad(status=BaselineStatus.LOADED, identity=identity, reason="")


def _unreadable(exc: Exception) -> BaselineLoad:
    reason = f"{BASELINE_FILE} unreadable: {_short(str(exc)) or type(exc).__name__}"
    return BaselineLoad(status=BaselineStatus.UNREADABLE, identity=None, reason=reason)


def compare_identity(capture: IdentityCapture, baseline: BaselineLoad) -> IdentityComparison:
    """Report drift only when the real path or designated requirement changed.

    A cdhash change alone is expected for Developer ID rebuilds and is surfaced as
    `cdhash_changed` without counting as drift.
    """
    current = capture.identity
    if capture.status is CaptureStatus.UNAVAILABLE or current is None:
        return IdentityComparison(
            IdentityOutcome.UNAVAILABLE, None, baseline.identity, reason=capture.reason
        )
    saved = baseline.identity
    if baseline.status is BaselineStatus.MISSING:
        return IdentityComparison(IdentityOutcome.NO_BASELINE, current, None)
    if baseline.status is BaselineStatus.UNREADABLE or saved is None:
        return IdentityComparison(IdentityOutcome.UNREADABLE, current, None, reason=baseline.reason)
    changed = tuple(
        name
        for name in ("executable", "designated_requirement")
        if getattr(current, name) != getattr(saved, name)
    )
    outcome = IdentityOutcome.DRIFT if changed else IdentityOutcome.UNCHANGED
    return IdentityComparison(
        outcome,
        current,
        saved,
        changed_fields=changed,
        cdhash_changed=current.cdhash != saved.cdhash,
    )


def check_identity(
    state_dir: Path, *, timeout: float = CODESIGN_TIMEOUT_SECONDS
) -> IdentityComparison:
    """Compare the running interpreter with the saved baseline without writing anything."""
    return compare_identity(capture_identity(timeout=timeout), load_baseline(state_dir))


def record_baseline(state_dir: Path, identity: InterpreterIdentity) -> str:
    """Save the baseline; return a failure reason instead of raising, or "" on success."""
    try:
        save_baseline(state_dir, identity)
    except (OSError, UnsafePathError) as exc:
        return f"could not save {BASELINE_FILE}: {_short(str(exc)) or type(exc).__name__}"
    return ""


def doctor_check(comparison: IdentityComparison) -> dict[str, Any]:
    """Describe the comparison for the doctor report as a mapping of short strings."""
    current = comparison.current
    if current is None:
        return {"status": "unavailable", "reason": comparison.reason}
    binaries = list(current.binaries)
    if comparison.is_drift and comparison.baseline is not None:
        return {
            "status": "WARN",
            "summary": DRIFT_SUMMARY,
            "changed": list(comparison.changed_fields),
            "old_path": comparison.baseline.executable,
            "new_path": current.executable,
            "binaries": binaries,
            "steps": [*REGRANT_STEPS, REINSTALL_STEP],
        }
    check: dict[str, Any] = {
        "status": "ok",
        "baseline": comparison.outcome.value,
        "binaries": binaries,
    }
    if current.is_adhoc:
        check["status"] = "WARN"
        check["summary"] = (
            "Python is ad-hoc signed, so its macOS privacy grants will not survive upgrades."
        )
    if comparison.outcome is IdentityOutcome.UNREADABLE:
        check["status"] = "WARN"
        check["reason"] = comparison.reason
        check["steps"] = ["Run `cas launchd install` to replace the unreadable baseline."]
    return check


def regrant_lines(comparison: IdentityComparison) -> list[str]:
    """Return terminal-safe re-grant instructions for a drifted identity, else nothing."""
    current, baseline = comparison.current, comparison.baseline
    if not comparison.is_drift or current is None or baseline is None:
        return []
    lines = [
        f"WARN: {DRIFT_SUMMARY}",
        f"  Old: {baseline.executable}",
        f"  New: {current.executable}",
        "  Binaries to grant again:",
        *(f"    {path}" for path in current.binaries),
        *(f"  {number}. {step}" for number, step in enumerate(REGRANT_STEPS, start=1)),
    ]
    return [terminal_safe_text(line) for line in lines]
