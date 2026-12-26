"""launchd plist renderer and lifecycle manager (Aqua session, explicit absolute paths).

The default config and each named profile have their own pair of agents, told apart by label.
"""

from __future__ import annotations

import hashlib
import os
import plistlib
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from time import sleep
from typing import Any
from xml.parsers.expat import ExpatError

from . import config as _config_mod
from ._safe_io import PinnedDir, resolve_trusted_binary
from .exceptions import UnsafePathError
from .profiles import is_valid_profile_name
from .tcc_identity import check_identity, record_baseline, regrant_lines

LABEL_PREFIX = "com.combsmith.cloudalbumsync"
# Labels of the default config, unchanged since v0.1.0 so that existing installs keep working.
SYNC_LABEL = f"{LABEL_PREFIX}.sync"
FLUSH_LABEL = f"{LABEL_PREFIX}.flush"
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
# Profile names contain no dots, so the default labels can never look like a profile's.
_PLIST_NAME_RE = re.compile(
    rf"(?P<label>{re.escape(LABEL_PREFIX)}\.(?:(?P<profile>[^.]+)\.)?(?:sync|flush))\.plist"
)
_MAX_PLIST_BYTES = 1_000_000
# What `plistlib` and a safe open can raise for a damaged, foreign or unreadable file.
_PLIST_READ_ERRORS = (
    OSError,
    UnsafePathError,
    ExpatError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OverflowError,
    RecursionError,
)
_FIRST_SYNC_MINUTE = 2 * 60 + 30  # 02:30, after the default config's 02:15
_SYNC_WINDOW_MINUTES = 210  # so the last possible start is 05:59
_BOOTOUT_POLLS = 20
_BOOTOUT_POLL_SECONDS = 0.5


def agent_labels(profile: str | None = None) -> tuple[str, str]:
    """Return the sync and flush labels of a named profile, or of the default config."""
    if profile is None:
        return SYNC_LABEL, FLUSH_LABEL
    return f"{LABEL_PREFIX}.{profile}.sync", f"{LABEL_PREFIX}.{profile}.flush"


def daily_sync_time(profile: str) -> dict[str, int]:
    """Return a named profile's daily start, from 02:30 to 05:59, computed from its name.

    Two names can share a minute; their runs then take turns through the shared run slot.
    """
    digest = hashlib.sha256(profile.encode("utf-8")).digest()
    offset = int.from_bytes(digest[:8], "big") % _SYNC_WINDOW_MINUTES
    hour, minute = divmod(_FIRST_SYNC_MINUTE + offset, 60)
    return {"Hour": hour, "Minute": minute}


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


def cas_command_prefix(cas_binary: str | None = None) -> list[str]:
    """Return the argv start that runs `cas`, by default from the trusted resolver.

    When no trusted `cas` program exists this is the Python interpreter, which needs `-m`.
    """
    binary = cas_binary or _resolve_cas_binary()
    if binary == str(Path(sys.executable).resolve()):
        return [binary, "-m", "cloudalbumsync"]
    return [binary]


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
    state_dir: Path,
    *,
    cas_binary: str | None = None,
    config_path: Path | None = None,
    profile: str | None = None,
) -> dict[str, bytes]:
    """Render XML plists for daily sync and 30-minute reconnect flush agents.

    A named profile is started with `--profile`; `config_path` is used only without one.
    """
    args_prefix = cas_command_prefix(cas_binary)
    if profile is not None:
        args_prefix = [*args_prefix, "--profile", profile]
    elif config_path is not None:
        args_prefix = [*args_prefix, "--config", str(config_path.resolve())]
    sync_label, flush_label = agent_labels(profile)
    log_dir = state_dir.resolve() / "logs"
    sync_plist = build_plist_dict(
        sync_label,
        [*args_prefix, "sync"],
        log_dir=log_dir,
        start_calendar_interval=(
            {"Hour": 2, "Minute": 15} if profile is None else daily_sync_time(profile)
        ),
    )
    flush_plist = build_plist_dict(
        flush_label,
        [*args_prefix, "flush"],
        log_dir=log_dir,
        start_interval_seconds=1800,
    )
    return {
        f"{sync_label}.plist": plistlib.dumps(sync_plist, fmt=plistlib.FMT_XML),
        f"{flush_label}.plist": plistlib.dumps(flush_plist, fmt=plistlib.FMT_XML),
    }


def install_launchd_agents(
    state_dir: Path,
    *,
    agents_dir: Path | None = None,
    load: bool = True,
    config_path: Path | None = None,
    profile: str | None = None,
    on_problem: Callable[[str], None] | None = None,
) -> list[Path]:
    """Write LaunchAgent plists atomically and optionally register them via `launchctl`.

    `on_problem` receives one message for each agent that could not be loaded.
    """
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    (state_dir.resolve() / "logs").mkdir(parents=True, exist_ok=True)
    rendered = render_launchd_plists(state_dir, config_path=config_path, profile=profile)
    written: list[Path] = []
    with PinnedDir(target_dir, create=True, mode=0o755) as pinned:
        for name, data in rendered.items():
            written.append(pinned.write_atomic(name, data.decode("utf-8"), mode=0o644))
    if load and sys.platform == "darwin":
        for label, path in zip(agent_labels(profile), written, strict=True):
            if not _load_agent(label, path) and on_problem is not None:
                on_problem(
                    f"Note: macOS did not load {label}. It is loaded at your next login, or "
                    "when you repeat the install from a logged-in desktop session."
                )
    return written


def install_and_record_identity(
    state_dir: Path, *, config_path: Path | None = None, profile: str | None = None
) -> tuple[list[Path], list[str]]:
    """Install the LaunchAgents and save the interpreter identity as the new baseline.

    Returns the written plists and the lines to show the user: re-grant steps when the earlier
    baseline had drifted, and a note when an agent could not be loaded or the identity could not
    be captured or saved. None of those fails the install.
    """
    messages: list[str] = []
    written = install_launchd_agents(
        state_dir, config_path=config_path, profile=profile, on_problem=messages.append
    )
    comparison = check_identity(state_dir)
    messages.extend(regrant_lines(comparison))
    if comparison.current is None:
        problem = comparison.reason
    else:
        problem = record_baseline(state_dir, comparison.current)
    if problem:
        messages.append(f"Note: Python binary identity not recorded ({problem}).")
    return written, messages


def uninstall_launchd_agents(
    *, agents_dir: Path | None = None, profile: str | None = None
) -> list[str]:
    """Unload and delete the LaunchAgent plists of one profile, or of the default config."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    if not target_dir.exists():
        return []
    with PinnedDir(target_dir) as pinned:
        return _remove_agents(pinned, agent_labels(profile))


def uninstall_all_launchd_agents(*, agents_dir: Path | None = None) -> list[str]:
    """Unload and delete every plist CloudAlbumSync wrote, also for profiles that are gone."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    if not target_dir.exists():
        return []
    with PinnedDir(target_dir) as pinned:
        return _remove_agents(pinned, tuple(_find_agents(pinned)))


def _remove_agents(pinned: PinnedDir, labels: tuple[str, ...]) -> list[str]:
    removed: list[str] = []
    for label in labels:
        name = f"{label}.plist"
        st = pinned.lstat(name)
        if st is None or not stat.S_ISREG(st.st_mode):
            continue  # never follow or unload via a symlinked/non-regular entry
        if sys.platform == "darwin" and not _unload_agent(label):
            continue  # still loaded: keep the plist so the agent stays manageable
        pinned.unlink(name, missing_ok=True)
        removed.append(name)
    return removed


def _find_agents(pinned: PinnedDir) -> dict[str, str | None]:
    """Map the label of each plist CloudAlbumSync wrote to its profile (None: default config)."""
    found: dict[str, str | None] = {}
    for name in pinned.listdir():
        match = _PLIST_NAME_RE.fullmatch(name)
        if match is None:
            continue
        label, profile = match["label"], match["profile"]
        if profile is not None and not is_valid_profile_name(profile):
            continue
        if _is_own_plist(pinned, name, label):
            found[label] = profile
    return found


def _is_own_plist(pinned: PinnedDir, name: str, label: str) -> bool:
    """True if a regular, readable plist has this label and starts CloudAlbumSync."""
    try:
        with pinned.open_bytes(name) as handle:
            data = handle.read(_MAX_PLIST_BYTES + 1)
        if len(data) > _MAX_PLIST_BYTES:
            return False
        plist = plistlib.loads(data)
    except _PLIST_READ_ERRORS:
        return False
    return (
        isinstance(plist, dict)
        and plist.get("Label") == label
        and _starts_cloudalbumsync(plist.get("ProgramArguments"))
    )


def _starts_cloudalbumsync(args: object) -> bool:
    """Check only the text: an upgrade may have removed the program the plist points to."""
    if not isinstance(args, list) or not args or not isinstance(args[0], str):
        return False
    return Path(args[0]).name == "cas" or args[1:3] == ["-m", "cloudalbumsync"]


def _launchctl_rc(launchctl: str, *args: str) -> int | None:
    try:
        res = subprocess.run(
            [launchctl, *args], check=False, timeout=15, capture_output=True, text=True
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.returncode


def _launchctl_ok(launchctl: str, *args: str) -> bool:
    return _launchctl_rc(launchctl, *args) == 0


def _gui_domain() -> str:
    """Return the launchd domain of the user's desktop session, where `Aqua` agents live."""
    return f"gui/{os.getuid()}"


def _bootout(launchctl: str, label: str) -> bool:
    """Unload an agent and wait until it is gone: `bootout` can return while it still stops."""
    target = f"{_gui_domain()}/{label}"
    _launchctl_ok(launchctl, "bootout", target)
    for _ in range(_BOOTOUT_POLLS):
        rc = _launchctl_rc(launchctl, "print", target)
        if rc is not None and rc != 0:
            return True
        sleep(_BOOTOUT_POLL_SECONDS)
    return False


def _load_agent(label: str, plist: Path) -> bool:
    """Load a LaunchAgent, replacing a loaded one so that a changed plist takes effect."""
    try:
        launchctl = resolve_trusted_binary("launchctl")
    except UnsafePathError:
        return False
    # Like the former `load -w`: clear a "disabled" mark, which would make bootstrap fail.
    _launchctl_ok(launchctl, "enable", f"{_gui_domain()}/{label}")
    if not _bootout(launchctl, label):
        return False
    return _launchctl_ok(launchctl, "bootstrap", _gui_domain(), str(plist))


def _agent_config(plist: Path) -> str | None:
    """Return the `--config` value the installed flush plist passes, or None when it has none."""
    try:
        data = plistlib.loads(plist.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError, ExpatError):
        return None
    if not isinstance(data, dict):
        return None
    args = data.get("ProgramArguments", [])
    if not isinstance(args, list):
        return None
    argv = [str(a) for a in args]
    for i, arg in enumerate(argv[:-1]):
        if arg == "--config":
            return argv[i + 1]
    return None


def _default_agent_matches(config_path: Path | None) -> bool:
    """Tell whether the installed default flush agent runs the wanted config (None: the default)."""
    installed = _agent_config(LAUNCH_AGENTS_DIR / f"{FLUSH_LABEL}.plist")
    if config_path is not None:
        return installed is not None and Path(installed) == config_path.resolve()
    return installed is None or Path(installed) == _config_mod.DEFAULT_CONFIG_PATH.resolve()


def start_flush_agent(config_path: Path | None = None, profile: str | None = None) -> bool:
    """Ask launchd to start the flush LaunchAgent; False when it is not loaded.

    Without a profile, the default agent is started only if it was installed for `config_path`
    (or the default config when None); otherwise False, so the caller flushes the requested
    configuration itself.

    The agent runs with its own privacy grants, whichever app asked for the flush. `kickstart`
    returns at once, so True means started, not finished.
    """
    if sys.platform != "darwin":
        return False
    # A profile has its own agent, named for it, so only the default agent needs this check.
    if profile is None and not _default_agent_matches(config_path):
        return False
    try:
        launchctl = resolve_trusted_binary("launchctl")
    except UnsafePathError:
        return False
    _, flush_label = agent_labels(profile)
    return _launchctl_ok(launchctl, "kickstart", f"{_gui_domain()}/{flush_label}")


def _unload_agent(label: str) -> bool:
    """Unload a LaunchAgent; return True only when it is verifiably no longer loaded."""
    try:
        launchctl = resolve_trusted_binary("launchctl")
    except UnsafePathError:
        return False
    return _bootout(launchctl, label)


def launchd_status(
    *, agents_dir: Path | None = None, profile: str | None = None
) -> dict[str, bool]:
    """Return install presence of the sync and flush plists of one profile or the default."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    return {label: (target_dir / f"{label}.plist").is_file() for label in agent_labels(profile)}


def installed_agent_profiles(*, agents_dir: Path | None = None) -> set[str | None]:
    """Return the profiles that have a CloudAlbumSync plist (None: the default config)."""
    target_dir = (agents_dir or LAUNCH_AGENTS_DIR).resolve()
    if not target_dir.exists():
        return set()
    with PinnedDir(target_dir) as pinned:
        return set(_find_agents(pinned).values())
