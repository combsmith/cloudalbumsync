"""launchd plist renderer and lifecycle manager (Aqua session, explicit absolute paths)."""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, resolve_trusted_binary
from .exceptions import UnsafePathError
from .tcc_identity import check_identity, record_baseline, regrant_lines

SYNC_LABEL = "com.combsmith.cloudalbumsync.sync"
FLUSH_LABEL = "com.combsmith.cloudalbumsync.flush"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


def _owner_only_writable(path: Path) -> bool:
    """True when `path` is owned by root or the current user and not group/world writable."""
    try:
        st = path.stat()
    except OSError:
        return False
    return st.st_uid in (0, os.getuid()) and not (st.st_mode & 0o022)


def _homebrew_stable_cas() -> str | None:
    """Return `<prefix>/bin/cas` when running from the Homebrew formula, else None.

    The formula's virtualenv is `<prefix>/Cellar/cloudalbumsync/<version>/libexec`, which an
    upgrade deletes. `<prefix>/bin` is not checked for group write access, because Homebrew
    makes it group-writable; the link must instead resolve to this virtualenv's own `cas`
    script, not another version's file or another executable in the keg.
    """
    for venv in (Path(sys.prefix), Path(sys.prefix).resolve()):
        rack = venv.parent.parent
        if venv.name != "libexec" or rack.name != "cloudalbumsync" or rack.parent.name != "Cellar":
            continue
        stable = rack.parent.parent / "bin" / "cas"
        try:
            resolved = stable.resolve()
        except (OSError, RuntimeError):
            resolved = None
        if (
            resolved is not None
            and resolved.is_file()
            and resolved == (venv / "bin" / "cas").resolve()
            and os.access(resolved, os.X_OK)
            and _owner_only_writable(resolved)
        ):
            return str(stable)
        raise UnsafePathError(
            f"{stable} does not belong to the Homebrew install. Run 'brew link cloudalbumsync'."
        )
    return None


def _resolve_cas_binary() -> str:
    homebrew_cas = _homebrew_stable_cas()
    if homebrew_cas is not None:
        return homebrew_cas
    try:
        # Include the active environment's console-script dir (venv / pipx installs).
        return resolve_trusted_binary("cas", extra_dirs=(Path(sys.prefix) / "bin",))
    except UnsafePathError:
        return str(Path(sys.executable).resolve())


def build_plist_dict(
    label: str,
    program_args: list[str],
    *,
    log_dir: Path,
    start_calendar_interval: dict[str, int] | None = None,
    start_interval_seconds: int | None = None,
) -> dict[str, Any]:
    """Build a LaunchAgent plist dictionary enforcing `Aqua` session and `Background` type."""
    plist: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": program_args,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONUNBUFFERED": "1",
        },
        "StandardOutPath": str(log_dir / f"{label}.out.log"),
        "StandardErrorPath": str(log_dir / f"{label}.err.log"),
        "RunAtLoad": False,
    }
    if start_calendar_interval is not None:
        plist["StartCalendarInterval"] = start_calendar_interval
    if start_interval_seconds is not None:
        plist["StartInterval"] = start_interval_seconds
    return plist


def render_launchd_plists(
    state_dir: Path, *, cas_binary: str | None = None, config_path: Path | None = None
) -> dict[str, bytes]:
    """Render XML plists for daily sync and 30-minute reconnect flush agents."""
    binary = cas_binary or _resolve_cas_binary()
    args_prefix = (
        [binary, "-m", "cloudalbumsync"]
        if binary == str(Path(sys.executable).resolve())
        else [binary]
    )
    if config_path is not None:
        args_prefix = [*args_prefix, "--config", str(config_path.resolve())]
    log_dir = state_dir.resolve() / "logs"
    sync_plist = build_plist_dict(
        SYNC_LABEL,
        [*args_prefix, "sync"],
        log_dir=log_dir,
        start_calendar_interval={"Hour": 2, "Minute": 15},
    )
    flush_plist = build_plist_dict(
        FLUSH_LABEL,
        [*args_prefix, "flush"],
        log_dir=log_dir,
        start_interval_seconds=1800,
    )
    return {
        f"{SYNC_LABEL}.plist": plistlib.dumps(sync_plist, fmt=plistlib.FMT_XML),
        f"{FLUSH_LABEL}.plist": plistlib.dumps(flush_plist, fmt=plistlib.FMT_XML),
    }


def install_launchd_agents(
    state_dir: Path,
    *,
    agents_dir: Path | None = None,
    load: bool = True,
    config_path: Path | None = None,
) -> list[Path]:
    """Write LaunchAgent plists atomically and optionally register them via `launchctl`."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    (state_dir.resolve() / "logs").mkdir(parents=True, exist_ok=True)
    rendered = render_launchd_plists(state_dir, config_path=config_path)
    written: list[Path] = []
    with PinnedDir(target_dir, create=True, mode=0o755) as pinned:
        for name, data in rendered.items():
            written.append(pinned.write_atomic(name, data.decode("utf-8"), mode=0o644))
    if load and sys.platform == "darwin":
        try:
            launchctl = resolve_trusted_binary("launchctl")
            for path in written:
                subprocess.run([launchctl, "load", "-w", str(path)], check=False, timeout=15)
        except UnsafePathError:
            pass
    return written


def install_and_record_identity(
    state_dir: Path, *, config_path: Path | None = None
) -> tuple[list[Path], list[str]]:
    """Install the LaunchAgents and save the interpreter identity as the new baseline.

    Returns the written plists and the lines to show the user: re-grant steps when the earlier
    baseline had drifted, and a note when the identity could not be captured or saved. Neither
    of those fails the install.
    """
    written = install_launchd_agents(state_dir, config_path=config_path)
    comparison = check_identity(state_dir)
    messages = regrant_lines(comparison)
    if comparison.current is None:
        problem = comparison.reason
    else:
        problem = record_baseline(state_dir, comparison.current)
    if problem:
        messages.append(f"Note: Python binary identity not recorded ({problem}).")
    return written, messages


def uninstall_launchd_agents(*, agents_dir: Path | None = None) -> list[str]:
    """Unload and delete CloudAlbumSync LaunchAgent plists."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    removed: list[str] = []
    if not target_dir.exists():
        return removed
    with PinnedDir(target_dir) as pinned:
        for label in (SYNC_LABEL, FLUSH_LABEL):
            name = f"{label}.plist"
            full = target_dir / name
            try:
                st = os.lstat(full)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # never follow or unload via a symlinked/non-regular entry
            if sys.platform == "darwin" and not _unload_agent(label, full):
                continue  # still loaded: keep the plist so the agent stays manageable
            pinned.unlink(name, missing_ok=True)
            removed.append(name)
    return removed


def _launchctl_ok(launchctl: str, *args: str) -> bool:
    try:
        res = subprocess.run(
            [launchctl, *args], check=False, timeout=15, capture_output=True, text=True
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0


def _unload_agent(label: str, plist: Path) -> bool:
    """Unload a LaunchAgent; return True only when it is verifiably no longer loaded."""
    try:
        launchctl = resolve_trusted_binary("launchctl")
    except UnsafePathError:
        return False
    if not _launchctl_ok(launchctl, "unload", str(plist)):
        _launchctl_ok(launchctl, "remove", label)
    return not _launchctl_ok(launchctl, "list", label)


def launchd_status(*, agents_dir: Path | None = None) -> dict[str, bool]:
    """Return install presence of sync and flush LaunchAgent plists."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    return {
        SYNC_LABEL: (target_dir / f"{SYNC_LABEL}.plist").is_file(),
        FLUSH_LABEL: (target_dir / f"{FLUSH_LABEL}.plist").is_file(),
    }
