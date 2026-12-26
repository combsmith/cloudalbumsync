"""One pair of LaunchAgents per profile: labels, schedule, scope, and `--all` discovery."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from cloudalbumsync import config, launchd, profiles
from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.cli import main
from cloudalbumsync.config import render_default_config, render_profile_config
from cloudalbumsync.exceptions import UnsafePathError
from cloudalbumsync.launchd import (
    daily_sync_time,
    install_and_record_identity,
    install_launchd_agents,
    launchd_status,
    render_launchd_plists,
    uninstall_all_launchd_agents,
    uninstall_launchd_agents,
)
from cloudalbumsync.profiles import profile_config_path

PREFIX = "com.combsmith.cloudalbumsync"
DEFAULT_LABELS = [f"{PREFIX}.flush", f"{PREFIX}.sync"]
CAS = "/opt/homebrew/bin/cas"
DOMAIN = f"gui/{os.getuid()}"


def _labels(name: str) -> list[str]:
    return [f"{PREFIX}.{name}.flush", f"{PREFIX}.{name}.sync"]


def _files(labels: list[str]) -> list[str]:
    return [f"{label}.plist" for label in labels]


class FakeLaunchctl:
    """Keeps the loaded labels and records every call."""

    def __init__(self) -> None:
        self.loaded: set[str] = set()
        self.calls: list[list[str]] = []
        self.broken: set[str] = set()  # subcommands that fail without any effect

    def __call__(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "/bin/launchctl"
        assert not kwargs.get("shell")
        self.calls.append(cmd[1:])
        return subprocess.CompletedProcess(cmd, 0 if self._run(*cmd[1:]) else 1, "", "")

    def _run(self, action: str, *args: str) -> bool:
        if action in self.broken:
            return False
        if action == "bootstrap":
            domain, path = args
            label = Path(path).name.removesuffix(".plist")
            if domain != DOMAIN or label in self.loaded:
                return False
            self.loaded.add(label)
            return True
        domain, _, label = args[0].rpartition("/")
        assert domain == DOMAIN
        if action == "enable":
            return True
        known = label in self.loaded
        if action == "bootout":
            self.loaded.discard(label)
        return known

    def labels_called(self) -> set[str]:
        return {
            Path(call[-1]).name.removesuffix(".plist")
            if call[0] == "bootstrap"
            else call[-1].rpartition("/")[2]
            for call in self.calls
        }


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every home-directory constant at a temporary folder."""
    root = tmp_path.resolve() / "home"
    conf = root / ".config" / "cloudalbumsync"
    conf.mkdir(parents=True)
    support, caches = root / "Library" / "Application Support", root / "Library" / "Caches"
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(profiles, "CONFIG_DIR", conf)
    monkeypatch.setattr(profiles, "PROFILES_DIR", conf / "profiles")
    monkeypatch.setattr(profiles, "PROFILES_STATE_ROOT", support / "CloudAlbumSync-profiles")
    monkeypatch.setattr(profiles, "PROFILES_CACHE_ROOT", caches / "CloudAlbumSync-profiles")
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", conf / "config.yaml")
    monkeypatch.setattr(config, "DEFAULT_SECRETS_PATH", conf / "secrets.env")
    monkeypatch.setattr(config, "DEFAULT_STATE_DIR", support / "CloudAlbumSync")
    monkeypatch.setattr(config, "DEFAULT_SPOOL_DIR", caches / "CloudAlbumSync" / "spool")
    return root


@pytest.fixture(autouse=True)
def agents(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = home / "Library" / "LaunchAgents"
    monkeypatch.setattr(launchd, "LAUNCH_AGENTS_DIR", folder)
    return folder


@pytest.fixture(autouse=True)
def launchctl(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeLaunchctl]:
    """Pretend to be macOS with `cas` installed by Homebrew and a fake `launchctl`."""
    fake = FakeLaunchctl()
    monkeypatch.setattr(launchd, "sleep", lambda _seconds: None)

    def resolve(name: str, **_kwargs: object) -> str:
        return CAS if name == "cas" else f"/bin/{name}"

    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", side_effect=resolve),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=fake),
        patch("cloudalbumsync.launchd.check_identity") as identity,
        patch("cloudalbumsync.launchd.regrant_lines", return_value=[]),
    ):
        identity.return_value.current = None
        identity.return_value.reason = "test"
        yield fake


def _write_config(name: str | None, home: Path) -> Path:
    """Write a valid config that shares nothing with the other profiles."""
    raw = yaml.safe_load(render_default_config() if name is None else render_profile_config(name))
    label = name or "main"
    raw["photos"]["library_path"] = str(home / label / "lib.photoslibrary")
    raw["nas"].update(host="nas.example.invalid", remote_path=f"/volume1/{label}")
    path = config.DEFAULT_CONFIG_PATH if name is None else profile_config_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    path.chmod(0o600)
    return path


def _install(name: str | None, home: Path) -> None:
    _write_config(name, home)
    selector = [] if name is None else ["--profile", name]
    assert main([*selector, "launchd", "install"]) == 0


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _load(path: Path) -> dict[str, Any]:
    data = plistlib.loads(path.read_bytes())
    assert isinstance(data, dict)
    return data


# --------------------------------------------------------------------------- plists (AC 1, 2, 3)


def test_named_profile_gets_its_own_agents(home: Path, agents: Path) -> None:
    _install("archive", home)
    assert _names(agents) == _files(_labels("archive"))
    logs = profiles.PROFILES_STATE_ROOT / "archive" / "logs"
    assert logs.is_dir()
    for command in ("sync", "flush"):
        label = f"{PREFIX}.archive.{command}"
        plist = _load(agents / f"{label}.plist")
        assert plist["Label"] == label
        assert plist["ProgramArguments"] == [CAS, "--profile", "archive", command]
        assert plist["StandardOutPath"] == str(logs / f"{label}.out.log")
        assert plist["StandardErrorPath"] == str(logs / f"{label}.err.log")
    assert _load(agents / f"{PREFIX}.archive.flush.plist")["StartInterval"] == 1800
    sync = _load(agents / f"{PREFIX}.archive.sync.plist")
    assert sync["StartCalendarInterval"] == {"Hour": 5, "Minute": 21}


def test_profile_file_passed_with_config_is_started_with_profile(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_config("archive", home)
    assert main(["--config", str(path), "launchd", "render"]) == 0
    by_config = capsys.readouterr().out
    assert main(["--profile", "archive", "launchd", "render"]) == 0
    assert capsys.readouterr().out == by_config
    assert "<string>--profile</string>" in by_config
    assert "--config" not in by_config


def test_default_plists_match_v0_1_0(tmp_path: Path) -> None:
    """Existing installs upgrade without manual steps, so these values must never change."""
    state = tmp_path.resolve() / "state"
    cfg = tmp_path.resolve() / "config.yaml"
    rendered = render_launchd_plists(state, cas_binary=CAS, config_path=cfg)
    common = {
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONUNBUFFERED": "1",
        },
        "RunAtLoad": False,
    }
    assert {name: plistlib.loads(data) for name, data in rendered.items()} == {
        "com.combsmith.cloudalbumsync.sync.plist": {
            **common,
            "Label": "com.combsmith.cloudalbumsync.sync",
            "ProgramArguments": [CAS, "--config", str(cfg), "sync"],
            "StandardOutPath": f"{state}/logs/com.combsmith.cloudalbumsync.sync.out.log",
            "StandardErrorPath": f"{state}/logs/com.combsmith.cloudalbumsync.sync.err.log",
            "StartCalendarInterval": {"Hour": 2, "Minute": 15},
        },
        "com.combsmith.cloudalbumsync.flush.plist": {
            **common,
            "Label": "com.combsmith.cloudalbumsync.flush",
            "ProgramArguments": [CAS, "--config", str(cfg), "flush"],
            "StandardOutPath": f"{state}/logs/com.combsmith.cloudalbumsync.flush.out.log",
            "StandardErrorPath": f"{state}/logs/com.combsmith.cloudalbumsync.flush.err.log",
            "StartInterval": 1800,
        },
    }


def test_daily_sync_time_is_in_range_and_never_changes() -> None:
    names = [f"p{i}" for i in range(2000)]
    minutes = {t["Hour"] * 60 + t["Minute"] for t in map(daily_sync_time, names)}
    assert min(minutes) == 2 * 60 + 30
    assert max(minutes) == 5 * 60 + 59
    # Fixed values: a change here would silently move the schedule of installed profiles.
    assert daily_sync_time("archive") == {"Hour": 5, "Minute": 21}
    assert daily_sync_time("archive-2") == {"Hour": 3, "Minute": 55}


# --------------------------------------------------------------------------- launchctl


def test_install_loads_agents_and_replaces_a_loaded_one(
    home: Path, launchctl: FakeLaunchctl, capsys: pytest.CaptureFixture[str]
) -> None:
    for _ in range(2):  # the second install replaces agents that are already loaded
        launchctl.calls.clear()
        _install(None, home)
        assert launchctl.loaded == set(DEFAULT_LABELS)
        assert launchctl.labels_called() == set(DEFAULT_LABELS)
        assert "did not load" not in capsys.readouterr().out
        for label in DEFAULT_LABELS:
            actions = [call[0] for call in launchctl.calls if label in call[-1]]
            assert actions[0] == "enable"
            assert actions[1] == "bootout"
            assert actions[-1] == "bootstrap"


@pytest.mark.parametrize("broken", ["bootstrap", "bootout", "missing"])
def test_install_reports_agents_that_were_not_loaded(
    broken: str, tmp_path: Path, launchctl: FakeLaunchctl
) -> None:
    launchctl.broken.add(broken)
    launchctl.loaded = set(_labels("archive")) if broken == "bootout" else set()
    missing = UnsafePathError("no launchctl")
    with patch(
        "cloudalbumsync.launchd.resolve_trusted_binary",
        **({"side_effect": missing} if broken == "missing" else {"return_value": "/bin/launchctl"}),
    ):
        written, messages = install_and_record_identity(
            tmp_path.resolve() / "state", profile="archive"
        )
    assert len(written) == 2
    for label in _labels("archive"):
        assert any(label in message and "did not load" in message for message in messages)


# --------------------------------------------------------------------------- one profile (AC 4, 7)


def test_uninstalling_one_profile_leaves_the_others(
    home: Path, agents: Path, launchctl: FakeLaunchctl, capsys: pytest.CaptureFixture[str]
) -> None:
    _install("archive", home)
    _install("archive-2", home)
    assert _names(agents) == sorted(_files(_labels("archive") + _labels("archive-2")))
    assert len({_load(path)["Label"] for path in agents.iterdir()}) == 4

    launchctl.calls.clear()
    capsys.readouterr()
    assert main(["--profile", "archive", "launchd", "uninstall"]) == 0
    assert launchctl.labels_called() == set(_labels("archive"))
    assert launchctl.loaded == set(_labels("archive-2"))
    assert _names(agents) == _files(_labels("archive-2"))
    out = capsys.readouterr().out
    assert sorted(out.split()[1::2]) == _files(_labels("archive"))


def test_default_and_named_profiles_do_not_affect_each_other(
    home: Path, agents: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install(None, home)
    _install("archive", home)
    assert main(["launchd", "uninstall"]) == 0
    assert _names(agents) == _files(_labels("archive"))
    capsys.readouterr()
    assert main(["launchd", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(DEFAULT_LABELS, False)
    assert main(["--profile", "archive", "launchd", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(_labels("archive"), True)


@pytest.mark.parametrize("problem", ["missing", "invalid"])
def test_status_and_uninstall_need_no_valid_config(
    problem: str, home: Path, agents: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install("archive", home)
    path = profile_config_path("archive")
    if problem == "missing":
        path.unlink()
    else:
        path.write_text("a: [", encoding="utf-8")
    capsys.readouterr()
    assert main(["--profile", "archive", "launchd", "status"]) == 0
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(_labels("archive"), True)
    for action in ("render", "install"):
        assert main(["--profile", "archive", "launchd", action]) == 1
    assert main(["--profile", "archive", "launchd", "uninstall"]) == 0
    assert _names(agents) == []


# --------------------------------------------------------------------------- --all (AC 5, 6)


def test_all_covers_default_named_and_orphaned_profiles(
    home: Path, agents: Path, launchctl: FakeLaunchctl, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (None, "archive", "orphan"):
        _install(name, home)
    profile_config_path("orphan").unlink()
    _write_config("idle", home)
    capsys.readouterr()
    assert main(["launchd", "status", "--all"]) == 0
    installed = DEFAULT_LABELS + _labels("archive") + _labels("orphan")
    assert json.loads(capsys.readouterr().out) == {
        **dict.fromkeys(installed, True),
        **dict.fromkeys(_labels("idle"), False),
    }
    assert main(["launchd", "uninstall", "--all"]) == 0
    assert sorted(capsys.readouterr().out.split()[1::2]) == sorted(_files(installed))
    assert _names(agents) == []
    assert launchctl.loaded == set()


def test_all_works_without_an_agents_folder(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["launchd", "uninstall", "--all"]) == 0
    assert capsys.readouterr().out == ""
    assert main(["launchd", "status", "--all"]) == 0
    assert json.loads(capsys.readouterr().out) == dict.fromkeys(DEFAULT_LABELS, False)


@pytest.mark.parametrize("action", ["uninstall", "status"])
@pytest.mark.parametrize("option", ["--profile", "--config"])
def test_all_cannot_be_combined_with_a_selection(
    option: str, action: str, home: Path, agents: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _install("archive", home)
    value = "archive" if option == "--profile" else str(home / "other.yaml")
    assert main([option, value, "launchd", action, "--all"]) == 1
    assert "--all cannot be combined" in capsys.readouterr().err
    assert _names(agents) == _files(_labels("archive"))


@pytest.mark.parametrize("action", ["render", "install"])
def test_all_is_only_for_uninstall_and_status(action: str) -> None:
    with pytest.raises(SystemExit):
        main(["launchd", action, "--all"])


def _plist(label: str, args: object) -> bytes:
    return plistlib.dumps({"Label": label, "ProgramArguments": args})


@pytest.mark.parametrize(
    "args",
    [
        ["/opt/homebrew/Cellar/removed/bin/cas", "--profile", "archive", "sync"],
        ["/removed/bin/python3.12", "-m", "cloudalbumsync", "--profile", "archive", "sync"],
    ],
    ids=["cas", "python-m"],
)
def test_uninstall_all_accepts_both_start_commands(args: list[str], agents: Path) -> None:
    agents.mkdir(parents=True)
    label = f"{PREFIX}.archive.sync"
    (agents / f"{label}.plist").write_bytes(_plist(label, args))
    assert uninstall_all_launchd_agents() == [f"{label}.plist"]


@pytest.mark.parametrize(
    "stem",
    [
        "com.example.sync",
        f"{PREFIX}.archive.other",
        f"{PREFIX}.album-remove",
        f"{PREFIX}.Archive.sync",
        f"{PREFIX}.default.sync",
        f"{PREFIX}.a.b.sync",
        f"{PREFIX}.-a.sync",
        f"{PREFIX}.{'a' * 33}.sync",
        f"{PREFIX}..sync",
        f"x{PREFIX}.sync",
        f"{PREFIX}.archive.sync.plist",
        f"{PREFIX.replace('.', '-')}.sync",
    ],
)
def test_uninstall_all_ignores_other_file_names(
    stem: str, agents: Path, launchctl: FakeLaunchctl
) -> None:
    agents.mkdir(parents=True)
    (agents / f"{stem}.plist").write_bytes(_plist(stem, [CAS, "sync"]))
    assert uninstall_all_launchd_agents() == []
    assert _names(agents) == [f"{stem}.plist"]
    assert launchctl.calls == []


LABEL = f"{PREFIX}.archive.sync"


@pytest.mark.parametrize(
    "content",
    [
        _plist(f"{PREFIX}.other.sync", [CAS, "sync"]),
        _plist(LABEL, ["/usr/bin/rsync", "cas"]),
        _plist(LABEL, ["/usr/bin/python3", "-m", "other"]),
        _plist(LABEL, ["/opt/bin/cascade", "sync"]),
        _plist(LABEL, []),
        _plist(LABEL, [1, 2, 3]),
        _plist(LABEL, CAS),
        plistlib.dumps({"Label": LABEL}),
        plistlib.dumps([LABEL]),
        b"",
        b"not a plist",
        b"<?xml version='1.0'?><plist><dict><key>Label",
        b"bplist00" + b"\xff" * 40,
        _plist(LABEL, [CAS, "x" * 2_000_000]),
    ],
    ids=[
        "label",
        "program",
        "module",
        "similar-name",
        "no-args",
        "non-text-args",
        "args-not-a-list",
        "args-missing",
        "not-a-dict",
        "empty",
        "garbage",
        "cut-off",
        "bad-binary",
        "too-large",
    ],
)
def test_uninstall_all_leaves_files_it_did_not_write(
    content: bytes, agents: Path, launchctl: FakeLaunchctl
) -> None:
    agents.mkdir(parents=True)
    path = agents / f"{LABEL}.plist"
    path.write_bytes(content)
    assert uninstall_all_launchd_agents() == []
    assert path.read_bytes() == content
    assert launchctl.calls == []


def test_uninstall_all_leaves_symlinks_folders_and_unreadable_files(
    agents: Path, home: Path, launchctl: FakeLaunchctl
) -> None:
    agents.mkdir(parents=True)
    target = home / "target.plist"
    target.write_bytes(_plist(LABEL, [CAS, "sync"]))
    (agents / f"{LABEL}.plist").symlink_to(target)
    (agents / f"{PREFIX}.folder.sync.plist").mkdir()
    denied = f"{PREFIX}.denied.sync"
    (agents / f"{denied}.plist").write_bytes(_plist(denied, [CAS, "sync"]))
    before = _names(agents)
    real_open = PinnedDir.open_bytes

    def open_bytes(self: PinnedDir, name: str) -> Any:
        if name.startswith(denied):
            raise PermissionError(name)
        return real_open(self, name)

    with patch.object(PinnedDir, "open_bytes", open_bytes):
        assert uninstall_all_launchd_agents() == []
    assert _names(agents) == before
    assert target.exists()
    assert launchctl.calls == []


def test_uninstall_all_keeps_an_agent_that_is_still_loaded(
    home: Path, agents: Path, launchctl: FakeLaunchctl
) -> None:
    _install("archive", home)
    launchctl.broken.add("bootout")
    assert uninstall_all_launchd_agents() == []
    assert uninstall_launchd_agents(profile="archive") == []
    assert _names(agents) == _files(_labels("archive"))
    assert launchd_status(profile="archive") == dict.fromkeys(_labels("archive"), True)


def test_uninstall_keeps_plist_when_launchctl_print_errors(home: Path, agents: Path) -> None:
    _install("archive", home)

    def _timeout(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "print":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("cloudalbumsync.launchd.subprocess.run", side_effect=_timeout):
        assert uninstall_launchd_agents(profile="archive") == []
    assert _names(agents) == _files(_labels("archive"))


def test_install_without_loading_calls_no_launchctl(
    tmp_path: Path, launchctl: FakeLaunchctl
) -> None:
    assert len(install_launchd_agents(tmp_path.resolve() / "state", load=False)) == 2
    assert launchctl.calls == []
