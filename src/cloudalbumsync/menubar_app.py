"""Build, sign, install, remove and inspect `CloudAlbumSync.app`, the native menu bar app.

The app is compiled on the user's own Mac and signed ad hoc, so it needs no Apple developer
account. It only runs `cas`, and it shows every profile through `cas status --all`.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from . import __version__, launchd
from ._safe_io import PinnedDir, resolve_trusted_binary
from .exceptions import MenuBarError, UnsafePathError
from .launchd import cas_command_prefix
from .network_cost import _find_swiftc
from .swift_helper import SwiftHelper, _run_swiftc

EXECUTABLE = "CloudAlbumSync"
APP_NAME = f"{EXECUTABLE}.app"
MENUBAR_LABEL = "com.cloudalbumsync.menubar"  # both the bundle identifier and the agent label
AGENT_PLIST = f"{MENUBAR_LABEL}.plist"
DEFAULT_APP_DIR = Path.home() / "Applications"
CAS_PATH_FILE = "cas-bin.txt"
CODESIGN_TIMEOUT_SECONDS = 60
MENUBAR_APP = SwiftHelper(
    template="MenuBarApp",
    binary_prefix=EXECUTABLE,
    compiler_args=("-parse-as-library", "-framework", "SwiftUI", "-framework", "AppKit"),
)

BundleState = Literal["installed", "missing", "not_recognized"]


def install_menubar_app(app_dir: Path | None = None, *, login_agent: bool = True) -> list[str]:
    """Build the app, replace an earlier one, and optionally start it now and at each login.

    Returns the lines to show the user. A failed build leaves an installed app as it was.
    """
    if sys.platform != "darwin":
        raise MenuBarError("The menu bar app needs macOS.")
    cas_program = _cas_program()
    target_dir = _resolve_app_dir(app_dir)
    app = target_dir / APP_NAME
    with _file_errors("install"):
        _require_own_or_missing(target_dir)
        swiftc = _require_swiftc()
        with PinnedDir(target_dir, create=True):
            pass
        with _staging_dir(target_dir) as (staging, previous):
            built = _build_bundle(staging, swiftc, cas_program)
            _swap_in(built, app, previous)
        messages = [f"Installed {app}"]
        if login_agent:
            messages += _install_login_agent(app)
    return messages


def uninstall_menubar_app(app_dir: Path | None = None) -> list[str]:
    """Remove the login agent and the app; stop before both if the app is not ours."""
    target_dir = _resolve_app_dir(app_dir)
    with _file_errors("uninstall"):
        state = _require_own_or_missing(target_dir)
        messages = [f"Removed {name}" for name in _remove_login_agent()]
        if state == "installed":
            app = target_dir / APP_NAME
            with _staging_dir(target_dir) as (_staging, previous):
                if _displace_checked(app, previous, action="uninstall"):
                    shutil.rmtree(previous)
                    messages.append(f"Removed {app}")
    return messages or [f"The menu bar app is not installed in {target_dir}."]


def menubar_status(app_dir: Path | None = None) -> dict[str, Any]:
    """Describe the app and its login agent; changes nothing.

    `login_agent_loaded` is None when launchd could not be asked.
    """
    target_dir = _resolve_app_dir(app_dir)
    app = target_dir / APP_NAME
    state = _bundle_state(target_dir)
    return {
        "app_path": str(app),
        "bundle": state,
        "codesign": _signature_state(app) if state == "installed" else "not_applicable",
        "login_agent_installed": (launchd.LAUNCH_AGENTS_DIR / AGENT_PLIST).is_file(),
        "login_agent_loaded": _agent_loaded(),
    }


def render_menubar_status(status: dict[str, Any]) -> str:
    installed = "installed" if status["login_agent_installed"] else "not installed"
    loaded = {True: "loaded", False: "not loaded", None: "load state unknown"}
    return (
        f"App: {status['bundle'].replace('_', ' ')} ({status['app_path']})\n"
        f"Code signature: {status['codesign'].replace('_', ' ')}\n"
        f"Login agent: {installed}, {loaded[status['login_agent_loaded']]}\n"
    )


@contextmanager
def _file_errors(action: str) -> Iterator[None]:
    try:
        yield
    except (OSError, subprocess.SubprocessError) as exc:
        raise MenuBarError(f"Could not {action} the menu bar app: {exc}") from exc


def _resolve_app_dir(app_dir: Path | None) -> Path:
    return (app_dir or DEFAULT_APP_DIR).expanduser().resolve()


def _cas_program() -> str:
    """Return the `cas` path that the app runs; the app cannot use the interpreter fallback."""
    prefix = cas_command_prefix()
    if len(prefix) != 1 or not prefix[0].isprintable():
        raise MenuBarError(
            "No `cas` program that the menu bar app can start was found. Install CloudAlbumSync "
            "with pipx or uv tool, then try again."
        )
    return prefix[0]


def _require_swiftc() -> str:
    try:
        return _find_swiftc()
    except (OSError, subprocess.SubprocessError, UnsafePathError) as exc:
        raise MenuBarError(
            "Building the menu bar app needs the Xcode Command Line Tools. "
            "Run `xcode-select --install`, then try again."
        ) from exc


# --------------------------------------------------------------------------------- bundle


def _bundle_state(app_dir: Path) -> BundleState:
    """Identify the app by its `CFBundleIdentifier` without following any symlink."""
    try:
        with PinnedDir(app_dir) as pinned:
            if pinned.lstat(APP_NAME) is None:
                return "missing"
            return "installed" if _has_own_identifier(pinned) else "not_recognized"
    except FileNotFoundError:
        return "missing"
    except (OSError, UnsafePathError):
        return "not_recognized"


def _has_own_identifier(app_dir: PinnedDir, name: str = APP_NAME) -> bool:
    try:
        with (
            app_dir.subdir(name) as app,
            app.subdir("Contents") as contents,
            contents.open_bytes("Info.plist") as handle,
        ):
            data = handle.read(launchd._MAX_PLIST_BYTES + 1)
        if len(data) > launchd._MAX_PLIST_BYTES:
            return False
        info = plistlib.loads(data)
    except launchd._PLIST_READ_ERRORS:
        return False
    return isinstance(info, dict) and info.get("CFBundleIdentifier") == MENUBAR_LABEL


def _require_own_or_missing(app_dir: Path) -> BundleState:
    state = _bundle_state(app_dir)
    if state == "not_recognized":
        raise MenuBarError(
            f"{app_dir / APP_NAME} was not created by `cas menubar install`, or is damaged. "
            "Nothing was changed. Check it, and move it away yourself if you do not need it."
        )
    return state


def _build_bundle(staging: Path, swiftc: str, cas_program: str) -> Path:
    """Create the signed app in the private `staging` folder."""
    app = staging / APP_NAME
    with PinnedDir(app / "Contents", create=True) as contents:
        contents.write_atomic("Info.plist", _info_plist().decode("utf-8"), mode=0o600)
        with contents.subdir("Resources", create=True) as resources:
            resources.write_atomic(CAS_PATH_FILE, f"{cas_program}\n", mode=0o600)
        with contents.subdir("MacOS", create=True) as programs:
            program = programs.path / EXECUTABLE
    # The source file is written next to the compiler output, so build outside the app.
    with PinnedDir(staging / "build", create=True) as build:
        output = build.path / EXECUTABLE
    _run_swiftc(swiftc, MENUBAR_APP, output)
    os.rename(output, program)
    _sign(app)
    _make_owner_only(app, program)
    return app


def _info_plist() -> bytes:
    return plistlib.dumps(
        {
            "CFBundleExecutable": EXECUTABLE,
            "CFBundleIdentifier": MENUBAR_LABEL,
            "CFBundleInfoDictionaryVersion": "6.0",
            "CFBundleName": EXECUTABLE,
            "CFBundlePackageType": "APPL",
            "CFBundleShortVersionString": __version__,
            "CFBundleVersion": __version__,
            "LSMinimumSystemVersion": "14.0",
            "LSUIElement": True,
            "NSPrincipalClass": "NSApplication",
        },
        fmt=plistlib.FMT_XML,
    )


def _codesign(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [resolve_trusted_binary("codesign"), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=CODESIGN_TIMEOUT_SECONDS,
        check=False,
    )


def _sign(app: Path) -> None:
    proc = _codesign("--force", "--deep", "--sign", "-", str(app))
    if proc.returncode != 0:
        raise MenuBarError(f"codesign failed: {proc.stderr.strip()[:400]}")


def _signature_state(app: Path) -> Literal["valid", "invalid", "unknown"]:
    try:
        proc = _codesign("--verify", "--deep", "--strict", str(app))
    except (OSError, subprocess.SubprocessError, UnsafePathError):
        return "unknown"
    return "valid" if proc.returncode == 0 else "invalid"


def _make_owner_only(app: Path, program: Path) -> None:
    """Restrict everything in the app, including what `swiftc` and `codesign` wrote."""
    for path in (app, *app.rglob("*")):
        os.chmod(path, 0o700 if path.is_dir() or path == program else 0o600)


@contextmanager
def _staging_dir(target_dir: Path) -> Iterator[tuple[Path, Path]]:
    """Create a private staging folder; keep it if `previous.app` could not be moved out."""
    staging = Path(tempfile.mkdtemp(prefix=".cas-menubar-", dir=target_dir))
    previous = staging / "previous.app"
    try:
        yield staging, previous
    finally:
        if not os.path.lexists(previous):
            shutil.rmtree(staging, ignore_errors=True)


def _restore_displaced(previous: Path, app: Path) -> str:
    if not os.path.lexists(app):
        try:
            os.rename(previous, app)
            return "Nothing was replaced."
        except OSError:
            pass
    try:
        kept = Path(tempfile.mkdtemp(prefix=f".{APP_NAME}.kept-", dir=app.parent))
        rescue = kept / APP_NAME
        os.rename(previous, rescue)
        return f"The unrecognized item was preserved at {rescue}."
    except OSError:
        return f"The unrecognized item was preserved at {previous}."


def _displace_checked(app: Path, previous: Path, *, action: str) -> bool:
    """Move `app` into private staging and verify its identifier; restore if unrecognized."""
    if not os.path.lexists(app):
        return False
    os.rename(app, previous)
    try:
        with PinnedDir(previous.parent) as staged:
            is_ours = _has_own_identifier(staged, previous.name)
    except BaseException:
        _restore_displaced(previous, app)
        raise
    if not is_ours:
        detail = _restore_displaced(previous, app)
        raise MenuBarError(
            f"{app} changed during {action} and is no longer recognized as a "
            f"CloudAlbumSync menu bar app. {detail}"
        )
    return True


def _swap_in(built: Path, app: Path, previous: Path) -> None:
    """Move the finished app into place; revalidate and restore if the destination changed."""
    replaces = _displace_checked(app, previous, action="install")
    try:
        os.rename(built, app)
        if replaces:
            shutil.rmtree(previous)
    except BaseException:
        if replaces and os.path.lexists(previous):
            _restore_displaced(previous, app)
        raise


# ---------------------------------------------------------------------------- login agent


def _install_login_agent(app: Path) -> list[str]:
    plist = {
        "Label": MENUBAR_LABEL,
        "ProgramArguments": [str(app / "Contents" / "MacOS" / EXECUTABLE)],
        "LimitLoadToSessionType": "Aqua",
        "RunAtLoad": True,
        "KeepAlive": False,
    }
    with PinnedDir(launchd.LAUNCH_AGENTS_DIR.resolve(), create=True) as pinned:
        path = pinned.write_atomic(AGENT_PLIST, plistlib.dumps(plist).decode("utf-8"), mode=0o600)
    messages = [f"Installed {path}"]
    if not launchd._load_agent(MENUBAR_LABEL, path):
        messages.append(
            f"Note: macOS did not load {MENUBAR_LABEL}. The app starts at your next login, or "
            "when you open it yourself."
        )
    return messages


def _remove_login_agent() -> list[str]:
    try:
        with PinnedDir(launchd.LAUNCH_AGENTS_DIR.resolve()) as pinned:
            removed = launchd._remove_agents(pinned, (MENUBAR_LABEL,))
            left = pinned.lstat(AGENT_PLIST) is not None
    except FileNotFoundError:
        return []
    if left:
        raise MenuBarError(
            f"The login agent {MENUBAR_LABEL} could not be unloaded, or {AGENT_PLIST} is not a "
            "regular file. The app was not removed."
        )
    return removed


def _agent_loaded() -> bool | None:
    try:
        launchctl = resolve_trusted_binary("launchctl")
    except UnsafePathError:
        return None
    code = launchd._launchctl_rc(launchctl, "print", f"{launchd._gui_domain()}/{MENUBAR_LABEL}")
    return None if code is None else code == 0
