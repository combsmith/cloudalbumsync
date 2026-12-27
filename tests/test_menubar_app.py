"""`cas menubar`: building, signing, installing, removing and inspecting CloudAlbumSync.app."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync import launchd, menubar_app, network_cost
from cloudalbumsync.cli import _build_parser, main
from cloudalbumsync.exceptions import UnsafePathError
from cloudalbumsync.sandbox import sandbox_health_report

LABEL = "com.cloudalbumsync.menubar"
CAS = "/opt/homebrew/bin/cas"
SOURCE = files("cloudalbumsync.templates").joinpath("MenuBarApp.swift")


def _done(cmd: list[str], code: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(cmd, code, stdout="", stderr=stderr)


class Mac:
    """A pretend Mac: answers `swiftc`, `codesign` and `launchctl`, and records each call."""

    def __init__(self, home: Path) -> None:
        self.app_dir = home / "Applications"
        self.agents_dir = home / "Library" / "LaunchAgents"
        self.app = self.app_dir / "CloudAlbumSync.app"
        self.plist = self.agents_dir / f"{LABEL}.plist"
        self.calls: list[list[str]] = []
        self.failures: dict[str, int | Exception] = {}
        self.loaded = False
        self.stays_loaded = False

    def run(self, cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        tool = Path(cmd[0]).name
        failure = self.failures.get(tool, 0)
        if isinstance(failure, Exception):
            raise failure
        if tool == "launchctl":
            return _done(cmd, failure or self._launchctl(cmd[1]))
        if tool == "swiftc" and not failure:
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"binary")
        if tool == "codesign" and "--sign" in cmd and not failure:
            signature = Path(cmd[-1]) / "Contents" / "_CodeSignature"
            signature.mkdir()
            (signature / "CodeResources").write_text("signed")
        return _done(cmd, failure, "boom" if failure else "")

    def _launchctl(self, action: str) -> int:
        if action == "bootstrap":
            self.loaded = True
        elif action == "bootout" and not self.stays_loaded:
            self.loaded = False
        elif action == "print":
            return 0 if self.loaded else 113
        return 0

    def commands(self, tool: str) -> list[list[str]]:
        return [cmd[1:] for cmd in self.calls if Path(cmd[0]).name == tool]


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mac:
    fake = Mac(tmp_path.resolve())
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(subprocess, "run", fake.run)
    monkeypatch.setattr(menubar_app, "DEFAULT_APP_DIR", fake.app_dir)
    monkeypatch.setattr(menubar_app, "_find_swiftc", lambda: "/usr/bin/swiftc")
    monkeypatch.setattr(menubar_app, "cas_command_prefix", lambda: [CAS])
    monkeypatch.setattr(launchd, "LAUNCH_AGENTS_DIR", fake.agents_dir)
    monkeypatch.setattr(launchd, "sleep", lambda _seconds: None)
    for module in (menubar_app, launchd):
        monkeypatch.setattr(module, "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    return fake


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _status(capsys: pytest.CaptureFixture[str], *options: str) -> dict[str, Any]:
    capsys.readouterr()
    assert main(["menubar", "status", "--json", *options]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


def _foreign_app(mac: Mac, identifier: str = "org.example.other") -> None:
    contents = mac.app / "Contents"
    contents.mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))


# ------------------------------------------------------------------------------- install


def test_install_builds_an_owner_only_bundle(mac: Mac) -> None:
    assert main(["menubar", "install"]) == 0
    modes = {
        str(path.relative_to(mac.app)): stat.S_IMODE(path.stat().st_mode)
        for path in [mac.app, *mac.app.rglob("*")]
    }
    assert modes == {
        ".": 0o700,
        "Contents": 0o700,
        "Contents/Info.plist": 0o600,
        "Contents/MacOS": 0o700,
        "Contents/MacOS/CloudAlbumSync": 0o700,
        "Contents/Resources": 0o700,
        "Contents/Resources/cas-bin.txt": 0o600,
        "Contents/_CodeSignature": 0o700,
        "Contents/_CodeSignature/CodeResources": 0o600,
    }
    assert (mac.app / "Contents/Resources/cas-bin.txt").read_text() == f"{CAS}\n"
    assert os.listdir(mac.app_dir) == ["CloudAlbumSync.app"]  # no build folder is left


def test_info_plist_is_xml_for_a_menu_bar_only_app(mac: Mac) -> None:
    assert main(["menubar", "install"]) == 0
    data = (mac.app / "Contents/Info.plist").read_bytes()
    assert data.startswith(b"<?xml")
    info = plistlib.loads(data)
    assert info["CFBundleIdentifier"] == LABEL
    assert info["CFBundleExecutable"] == "CloudAlbumSync"
    assert info["CFBundlePackageType"] == "APPL"
    assert info["LSUIElement"] is True
    assert info["LSMinimumSystemVersion"] == "14.0"


def test_install_compiles_strictly_and_signs_ad_hoc(mac: Mac) -> None:
    assert main(["menubar", "install"]) == 0
    (compiled,) = mac.commands("swiftc")
    options = [arg for arg in compiled if not arg.startswith("/")]
    assert options == [
        "-warnings-as-errors",
        *("-parse-as-library", "-framework", "SwiftUI", "-framework", "AppKit"),
        "-o",
    ]
    (signed,) = mac.commands("codesign")
    assert signed[:-1] == ["--force", "--deep", "--sign", "-"]
    assert Path(signed[-1]).name == "CloudAlbumSync.app"


def test_install_writes_and_loads_the_login_agent(mac: Mac) -> None:
    assert main(["menubar", "install"]) == 0
    assert plistlib.loads(mac.plist.read_bytes()) == {
        "Label": LABEL,
        "ProgramArguments": [str(mac.app / "Contents/MacOS/CloudAlbumSync")],
        "LimitLoadToSessionType": "Aqua",
        "RunAtLoad": True,
        "KeepAlive": False,
    }
    assert stat.S_IMODE(mac.plist.stat().st_mode) == 0o600
    assert ["bootstrap", f"gui/{os.getuid()}", str(mac.plist)] in mac.commands("launchctl")


def test_install_without_login_agent_only_builds_the_app(mac: Mac, tmp_path: Path) -> None:
    other = tmp_path.resolve() / "My Apps"
    assert main(["menubar", "install", "--app-dir", str(other), "--no-login-agent"]) == 0
    assert (other / "CloudAlbumSync.app").is_dir()
    assert not mac.app_dir.exists()
    assert not mac.agents_dir.exists()
    assert mac.commands("launchctl") == []


def test_install_reports_an_agent_that_macos_did_not_load(
    mac: Mac, capsys: pytest.CaptureFixture[str]
) -> None:
    mac.failures["launchctl"] = 1
    assert main(["menubar", "install"]) == 0
    assert "did not load" in capsys.readouterr().out
    assert mac.plist.is_file()


def test_reinstall_replaces_the_app(mac: Mac) -> None:
    assert main(["menubar", "install"]) == 0
    (mac.app / "Contents" / "stale").write_text("old")
    assert main(["menubar", "install"]) == 0
    assert not (mac.app / "Contents" / "stale").exists()
    assert os.listdir(mac.app_dir) == ["CloudAlbumSync.app"]


@pytest.mark.parametrize("tool", ["swiftc", "codesign"])
@pytest.mark.parametrize("failure", [1, OSError("exec"), subprocess.TimeoutExpired("tool", 1)])
def test_failed_build_keeps_the_installed_app(
    mac: Mac, tool: str, failure: int | Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0
    before = _tree(mac.app_dir)
    mac.failures[tool] = failure
    assert main(["menubar", "install"]) == 1
    assert capsys.readouterr().err.startswith("ERROR: ")
    assert _tree(mac.app_dir) == before
    assert not mac.plist.exists()


def test_failed_swap_puts_the_old_app_back(mac: Mac, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0
    before = _tree(mac.app_dir)
    rename = os.rename
    failed: list[Path] = []

    def new_app_cannot_move_in(src: Path, dst: Path) -> None:
        if dst == mac.app and not failed:
            assert not mac.app.exists()  # the old app is already out of the way
            failed.append(src)
            raise OSError("disk full")
        rename(src, dst)

    monkeypatch.setattr(os, "rename", new_app_cannot_move_in)
    assert main(["menubar", "install"]) == 1
    assert len(failed) == 1
    assert _tree(mac.app_dir) == before


def test_install_never_replaces_another_app(mac: Mac, capsys: pytest.CaptureFixture[str]) -> None:
    _foreign_app(mac)
    before = _tree(mac.app_dir)
    assert main(["menubar", "install"]) == 1
    assert "not created by `cas menubar install`" in capsys.readouterr().err
    assert _tree(mac.app_dir) == before
    assert mac.calls == []


def test_install_restores_foreign_app_swapped_in_during_build(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0
    original_build = menubar_app._build_bundle
    foreign_snapshot: dict[str, bytes | None] = {}

    def build_and_swap_foreign(staging: Path, swiftc: str, cas_program: str) -> Path:
        built = original_build(staging, swiftc, cas_program)
        shutil.rmtree(mac.app)
        _foreign_app(mac)
        foreign_snapshot.update(_tree(mac.app))
        return built

    monkeypatch.setattr(menubar_app, "_build_bundle", build_and_swap_foreign)
    assert main(["menubar", "install"]) == 1
    assert "no longer recognized" in capsys.readouterr().err
    assert _tree(mac.app) == foreign_snapshot
    assert os.listdir(mac.app_dir) == ["CloudAlbumSync.app"]
    assert not mac.plist.exists()


def test_install_preserves_foreign_app_when_restore_path_occupied(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0
    original_build = menubar_app._build_bundle
    real_rename = os.rename

    def build_and_swap_foreign(staging: Path, swiftc: str, cas_program: str) -> Path:
        built = original_build(staging, swiftc, cas_program)
        shutil.rmtree(mac.app)
        _foreign_app(mac)
        return built

    def rename_with_collision(src: Path, dst: Path) -> None:
        real_rename(src, dst)
        if Path(src) == mac.app:
            (mac.app_dir / "CloudAlbumSync.app").mkdir()
            (mac.app_dir / "CloudAlbumSync.app" / "other").write_text("busy")

    monkeypatch.setattr(menubar_app, "_build_bundle", build_and_swap_foreign)
    monkeypatch.setattr(os, "rename", rename_with_collision)
    assert main(["menubar", "install"]) == 1
    err = capsys.readouterr().err
    assert "preserved at" in err
    kept = list(mac.app_dir.glob(".CloudAlbumSync.app.kept-*"))
    assert len(kept) == 1
    plist_data = (kept[0] / "CloudAlbumSync.app/Contents/Info.plist").read_bytes()
    assert plistlib.loads(plist_data)["CFBundleIdentifier"] == "org.example.other"


def test_interrupt_during_identifier_check_restores_bundle(
    mac: Mac, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0
    before = _tree(mac.app)

    def interrupt(_app_dir: Any, _name: str = menubar_app.APP_NAME) -> bool:
        raise KeyboardInterrupt

    monkeypatch.setattr(menubar_app, "_has_own_identifier", interrupt)
    with pytest.raises(KeyboardInterrupt):
        menubar_app.install_menubar_app(mac.app_dir, login_agent=False)
    assert _tree(mac.app) == before


def test_failed_restore_and_rescue_keep_previous_in_staging(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import tempfile

    assert main(["menubar", "install", "--no-login-agent"]) == 0
    original_build = menubar_app._build_bundle
    real_rename = os.rename
    real_mkdtemp = tempfile.mkdtemp

    def build_and_swap_foreign(staging: Path, swiftc: str, cas_program: str) -> Path:
        built = original_build(staging, swiftc, cas_program)
        shutil.rmtree(mac.app)
        _foreign_app(mac)
        return built

    def rename_with_collision(src: Path, dst: Path) -> None:
        real_rename(src, dst)
        if Path(src) == mac.app:
            (mac.app_dir / "CloudAlbumSync.app").mkdir()
            (mac.app_dir / "CloudAlbumSync.app" / "other").write_text("busy")

    def fail_rescue(*args: Any, **kwargs: Any) -> str:
        prefix = kwargs.get("prefix", "")
        if "kept-" in prefix:
            raise OSError("permission denied")
        return str(real_mkdtemp(*args, **kwargs))

    monkeypatch.setattr(menubar_app, "_build_bundle", build_and_swap_foreign)
    monkeypatch.setattr(os, "rename", rename_with_collision)
    monkeypatch.setattr(tempfile, "mkdtemp", fail_rescue)
    assert main(["menubar", "install"]) == 1
    err = capsys.readouterr().err
    assert "preserved at" in err
    staged = list(mac.app_dir.glob(".cas-menubar-*/previous.app"))
    assert len(staged) == 1
    plist_data = (staged[0] / "Contents/Info.plist").read_bytes()
    assert plistlib.loads(plist_data)["CFBundleIdentifier"] == "org.example.other"


def test_install_needs_macos(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert main(["menubar", "install"]) == 1
    assert "needs macOS" in capsys.readouterr().err
    assert not mac.app_dir.exists()


@pytest.mark.parametrize("prefix", [["/usr/bin/python3", "-m", "cloudalbumsync"], ["/a\nb/cas"]])
def test_install_needs_a_usable_cas_program(
    mac: Mac, prefix: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(menubar_app, "cas_command_prefix", lambda: prefix)
    assert main(["menubar", "install"]) == 1
    assert "`cas` program" in capsys.readouterr().err
    assert mac.calls == []


def test_install_explains_missing_command_line_tools(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The real lookup asks `xcode-select` first, so Apple's install dialog never opens.
    monkeypatch.setattr(menubar_app, "_find_swiftc", network_cost._find_swiftc)
    monkeypatch.setattr(network_cost, "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    mac.failures["xcode-select"] = subprocess.CalledProcessError(2, "xcode-select")
    assert main(["menubar", "install"]) == 1
    assert "xcode-select --install" in capsys.readouterr().err
    assert mac.commands("swiftc") == []


# ----------------------------------------------------------------------------- uninstall


def test_uninstall_removes_the_agent_and_the_app(
    mac: Mac, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    neighbour = mac.app_dir / "Other.app"
    neighbour.mkdir()
    capsys.readouterr()
    assert main(["menubar", "uninstall"]) == 0
    assert capsys.readouterr().out == f"Removed {LABEL}.plist\nRemoved {mac.app}\n"
    assert not mac.loaded
    assert list(mac.agents_dir.iterdir()) == []
    assert list(mac.app_dir.iterdir()) == [neighbour]


def test_uninstall_when_nothing_is_installed(mac: Mac, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["menubar", "uninstall"]) == 0
    assert "not installed" in capsys.readouterr().out
    assert not mac.app_dir.exists()


def test_uninstall_restores_foreign_app_swapped_in_during_agent_removal(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    original_remove = menubar_app._remove_login_agent
    foreign_snapshot: dict[str, bytes | None] = {}

    def remove_and_swap_foreign() -> list[str]:
        removed = original_remove()
        shutil.rmtree(mac.app)
        _foreign_app(mac)
        foreign_snapshot.update(_tree(mac.app))
        return removed

    monkeypatch.setattr(menubar_app, "_remove_login_agent", remove_and_swap_foreign)
    assert main(["menubar", "uninstall"]) == 1
    assert "changed during uninstall" in capsys.readouterr().err
    assert _tree(mac.app) == foreign_snapshot
    assert os.listdir(mac.app_dir) == ["CloudAlbumSync.app"]


def test_uninstall_handles_app_removed_during_agent_removal(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    original_remove = menubar_app._remove_login_agent

    def remove_both() -> list[str]:
        removed = original_remove()
        shutil.rmtree(mac.app)
        return removed

    monkeypatch.setattr(menubar_app, "_remove_login_agent", remove_both)
    assert main(["menubar", "uninstall"]) == 0
    out = capsys.readouterr().out
    assert f"Removed {LABEL}.plist" in out
    assert f"Removed {mac.app}" not in out


def _other_identifier(mac: Mac) -> None:
    _foreign_app(mac)


def _damaged_plist(mac: Mac) -> None:
    _foreign_app(mac)
    (mac.app / "Contents/Info.plist").write_text("not a plist")


def _no_plist(mac: Mac) -> None:
    mac.app.mkdir(parents=True)


def _huge_plist(mac: Mac) -> None:
    _foreign_app(mac, LABEL)
    with (mac.app / "Contents/Info.plist").open("ab") as handle:
        handle.write(b"\n" * 2_000_000)


def _symlinked_app(mac: Mac) -> None:
    _foreign_app(mac, LABEL)
    mac.app.rename(mac.app_dir / "real")
    mac.app.symlink_to(mac.app_dir / "real")


def _symlinked_contents(mac: Mac) -> None:
    _foreign_app(mac, LABEL)
    (mac.app / "Contents").rename(mac.app_dir / "real")
    (mac.app / "Contents").symlink_to(mac.app_dir / "real")


def _symlinked_plist(mac: Mac) -> None:
    _foreign_app(mac, LABEL)
    (mac.app / "Contents/Info.plist").rename(mac.app_dir / "real")
    (mac.app / "Contents/Info.plist").symlink_to(mac.app_dir / "real")


UNRECOGNIZED = [
    _other_identifier,
    _damaged_plist,
    _no_plist,
    _huge_plist,
    _symlinked_app,
    _symlinked_contents,
    _symlinked_plist,
]


@pytest.mark.parametrize("damage", UNRECOGNIZED)
def test_uninstall_refuses_an_app_it_cannot_identify(
    mac: Mac, damage: Callable[[Mac], None], capsys: pytest.CaptureFixture[str]
) -> None:
    damage(mac)
    mac.agents_dir.mkdir(parents=True)
    mac.plist.write_text("agent")
    before = _tree(mac.app_dir)
    assert main(["menubar", "uninstall"]) == 1
    assert "not created by `cas menubar install`" in capsys.readouterr().err
    assert _tree(mac.app_dir) == before
    assert mac.plist.is_file()
    assert mac.calls == []


def test_uninstall_keeps_the_app_while_the_agent_stays_loaded(
    mac: Mac, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    mac.stays_loaded = True
    assert main(["menubar", "uninstall"]) == 1
    assert "could not be unloaded" in capsys.readouterr().err
    assert mac.app.is_dir()
    assert mac.plist.is_file()


def test_uninstall_reports_files_it_cannot_delete(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install", "--no-login-agent"]) == 0

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(shutil, "rmtree", refuse)
    assert main(["menubar", "uninstall"]) == 1
    assert "ERROR: " in capsys.readouterr().err


# -------------------------------------------------------------------------------- status


def test_status_json_after_install(mac: Mac, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["menubar", "install"]) == 0
    before = _tree(mac.app_dir.parent)
    assert _status(capsys) == {
        "app_path": str(mac.app),
        "bundle": "installed",
        "codesign": "valid",
        "login_agent_installed": True,
        "login_agent_loaded": True,
    }
    assert mac.commands("codesign")[-1] == ["--verify", "--deep", "--strict", str(mac.app)]
    assert _tree(mac.app_dir.parent) == before


def test_status_when_nothing_is_installed_creates_nothing(
    mac: Mac, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _status(capsys)
    assert payload["bundle"] == "missing"
    assert payload["codesign"] == "not_applicable"
    assert payload["login_agent_installed"] is False
    assert payload["login_agent_loaded"] is False
    assert _tree(mac.app_dir.parent) == {}
    assert {cmd[0] for cmd in mac.commands("launchctl")} == {"print"}


@pytest.mark.parametrize("damage", UNRECOGNIZED)
def test_status_of_an_unrecognized_app(
    mac: Mac, damage: Callable[[Mac], None], capsys: pytest.CaptureFixture[str]
) -> None:
    damage(mac)
    payload = _status(capsys)
    assert payload["bundle"] == "not_recognized"
    assert payload["codesign"] == "not_applicable"


@pytest.mark.parametrize(("failure", "state"), [(1, "invalid"), (OSError("exec"), "unknown")])
def test_status_shows_a_signature_problem(
    mac: Mac, failure: int | Exception, state: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    mac.failures["codesign"] = failure
    assert _status(capsys)["codesign"] == state


def test_status_without_the_apple_tools(
    mac: Mac, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0

    def missing(name: str) -> str:
        raise UnsafePathError(name)

    monkeypatch.setattr(menubar_app, "resolve_trusted_binary", missing)
    payload = _status(capsys)
    assert payload["codesign"] == "unknown"
    assert payload["login_agent_loaded"] is None


def test_status_text_and_app_dir(
    mac: Mac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["menubar", "install"]) == 0
    capsys.readouterr()
    assert main(["menubar", "status"]) == 0
    assert capsys.readouterr().out == (
        f"App: installed ({mac.app})\nCode signature: valid\nLogin agent: installed, loaded\n"
    )
    elsewhere = tmp_path.resolve() / "elsewhere"
    assert _status(capsys, "--app-dir", str(elsewhere))["bundle"] == "missing"


# ----------------------------------------------------------------------------------- cli


@pytest.mark.parametrize("action", ["install", "uninstall", "status"])
def test_named_profiles_are_refused(
    mac: Mac, action: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--profile", "archive", "menubar", action]) == 1
    err = capsys.readouterr().err
    assert "'cas menubar' is not supported for named profiles" in err
    assert "every profile" in err
    assert mac.calls == []


def test_menubar_follows_launchd_in_the_help() -> None:
    names = re.findall(r"^    (\w+) ", _build_parser().format_help(), re.MULTILINE)
    assert names[names.index("launchd") + 1] == "menubar"


# ------------------------------------------------------------------------- Swift template


def test_app_actions_are_accepted_by_the_cli() -> None:
    """Each fixed argument list in the Swift source must be a valid `cas` command."""
    lists = re.findall(r"return (\[\"[^\]]+\])", SOURCE.read_text(encoding="utf-8"))
    commands = [json.loads(text) for text in lists]
    assert commands == [
        ["launchd", "run-flush"],
        ["pause", "--hours", "4"],
        ["pause", "--indefinite"],
        ["resume"],
        ["dashboard"],
    ]
    for argv in [*commands, ["status", "--all", "--json"]]:
        _build_parser().parse_args(argv)


def test_app_never_uses_a_shell() -> None:
    source = SOURCE.read_text(encoding="utf-8")
    assert '["status", "--all", "--json"]' in source
    assert "changesPause" in source
    for shell in ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env", "NSAppleScript"):
        assert shell not in source


def _multi_profile_payload() -> dict[str, Any]:
    report = sandbox_health_report(0.0).to_dict()
    paused = {**report, "checks": {"pause": {"paused_until": "indefinite"}}}
    broken = {"overall": "error", "error": "Configuration is invalid"}
    return {"overall": "warn", "profiles": {"default": paused, "archive": report, "old": broken}}


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS swiftc smoke")
def test_real_build_signs_and_decodes_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(menubar_app, "cas_command_prefix", lambda: [CAS])
    app_dir = tmp_path.resolve() / "Applications"
    code = main(["menubar", "install", "--app-dir", str(app_dir), "--no-login-agent"])
    assert code == 0, capsys.readouterr().err
    app = app_dir / "CloudAlbumSync.app"
    subprocess.run(["/usr/bin/codesign", "--verify", str(app)], check=True, timeout=60)
    assert _status(capsys, "--app-dir", str(app_dir))["codesign"] == "valid"

    def self_test(text: str) -> subprocess.CompletedProcess[str]:
        status = tmp_path / "status.json"
        status.write_text(text, encoding="utf-8")
        program = str(app / "Contents/MacOS/CloudAlbumSync")
        return subprocess.run(
            [program, "--self-test", str(status)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    assert main(["status", "--sandbox", "--json"]) == 0
    single = self_test(capsys.readouterr().out)
    assert single.returncode == 0, single.stderr
    assert json.loads(single.stdout) == {
        "ok": True,
        "overall": "ok",
        "symbol": "checkmark.icloud",
        "layer_count": 4,
        "profile_count": 1,
    }
    several = self_test(json.dumps(_multi_profile_payload()))
    assert several.returncode == 0, several.stderr
    assert json.loads(several.stdout) == {
        "ok": True,
        "overall": "warn",
        "symbol": "exclamationmark.icloud",
        "layer_count": 8,
        "profile_count": 3,
    }
    for invalid in ("not json", "{}", '{"overall": "ok"}'):
        assert self_test(invalid).returncode != 0
