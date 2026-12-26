"""SwiftBar menu actions and the commands behind them (`cas launchd run-flush`, `cas dashboard`)."""

from __future__ import annotations

import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import UnsafePathError
from cloudalbumsync.health import DASHBOARD_FILE, render_swiftbar
from cloudalbumsync.launchd import FLUSH_LABEL, cas_command_prefix, start_flush_agent
from cloudalbumsync.models import AppConfig, HealthLayerStatus, HealthReport
from cloudalbumsync.pause import PAUSE_STATE_FILE, save_pause

CAS = "/opt/homebrew/bin/cas"
HOSTILE = "x | bash=/bin/sh param1=-c param2=id\n---\nFlush Now | bash=/bin/sh\r\x1b[0m"
TAIL = "terminal=false refresh=true"
FLUSH = f"Flush Now | bash={CAS} param1=launchd param2=run-flush {TAIL}"
PAUSE = f"Pause 4 Hours | bash={CAS} param1=pause param2=--hours param3=4 {TAIL}"
RESUME = f"Resume | bash={CAS} param1=resume {TAIL}"
DASHBOARD = f"Open Dashboard | bash={CAS} param1=dashboard {TAIL}"
ACTIVE_PAUSE = {"paused_until": "indefinite", "paused_at": "2027-01-15T08:00:00Z"}


def _report(
    summary: str = "all good", *, layer: str = "spool", pause: dict[str, str] | None = None
) -> HealthReport:
    return HealthReport(
        overall="ok",
        generated_at=1.0,
        layers=(HealthLayerStatus(layer=layer, status="ok", summary=summary),),
        checks={} if pause is None else {"pause": pause},
    )


@pytest.fixture
def default_config(tmp_path: Path) -> Iterator[Path]:
    """A valid config in the default place, so that no `--config` option is needed."""
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary"))
        .replace("free_min_gb: 15", "free_min_gb: 0"),
        encoding="utf-8",
    )
    path.chmod(0o600)
    with patch("cloudalbumsync.config.DEFAULT_CONFIG_PATH", path):
        yield path


@pytest.fixture
def cfg(default_config: Path) -> AppConfig:
    return load_config(default_config)


@pytest.fixture
def agents_dir(tmp_path: Path) -> Iterator[Path]:
    """An empty LaunchAgents folder, so the developer's installed plists are never read."""
    path = tmp_path / "isolated-agents"
    path.mkdir()
    with patch("cloudalbumsync.launchd.LAUNCH_AGENTS_DIR", path):
        yield path


@pytest.fixture
def menu(capsys: pytest.CaptureFixture[str]) -> Callable[..., list[str]]:
    """Run `cas <argv> --swiftbar` with a trusted `cas` program and return the menu lines."""

    def _run(*argv: str) -> list[str]:
        capsys.readouterr()
        with patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value=CAS):
            assert main([*argv, "--swiftbar"]) == 0
        return capsys.readouterr().out.splitlines()

    return _run


# ------------------------------------------------------------------------------- menu rendering


def test_complete_menu_when_not_paused() -> None:
    assert render_swiftbar(_report(), action_prefix=[CAS]) == (
        f"CAS OK\n---\n[OK] Spool: all good\n---\n{FLUSH}\n{PAUSE}\n{DASHBOARD}\n"
    )


def test_complete_menu_when_paused() -> None:
    assert render_swiftbar(_report(pause=ACTIVE_PAUSE), action_prefix=[CAS]) == (
        f"CAS OK\n---\n[OK] Spool: all good\n---\n{RESUME}\n{DASHBOARD}\n"
    )


def test_invalid_pause_file_is_not_an_active_pause() -> None:
    menu_text = render_swiftbar(_report(pause={"error": "corrupt"}), action_prefix=[CAS])
    assert menu_text.splitlines()[-3:] == [FLUSH, PAUSE, DASHBOARD]


def test_python_fallback_keeps_parameters_in_order() -> None:
    python = "/opt/homebrew/Cellar/python@3.12/3.12.8/bin/python3.12"
    menu_text = render_swiftbar(_report(), action_prefix=[python, "-m", "cloudalbumsync"])
    module = f"bash={python} param1=-m param2=cloudalbumsync"
    assert menu_text.splitlines()[-3:] == [
        f"Flush Now | {module} param3=launchd param4=run-flush {TAIL}",
        f"Pause 4 Hours | {module} param3=pause param4=--hours param5=4 {TAIL}",
        f"Open Dashboard | {module} param3=dashboard {TAIL}",
    ]


def test_no_actions_without_a_prefix() -> None:
    assert render_swiftbar(_report()) == "CAS OK\n---\n[OK] Spool: all good\n"


@pytest.mark.parametrize("paused", [False, True])
def test_hostile_text_never_reaches_an_action_line(paused: bool) -> None:
    pause = {**ACTIVE_PAUSE, "paused_until": HOSTILE, "reason": HOSTILE} if paused else None
    report = _report(HOSTILE, layer=HOSTILE, pause=pause)
    lines = render_swiftbar(report, action_prefix=[CAS]).splitlines()
    expected = [RESUME, DASHBOARD] if paused else [FLUSH, PAUSE, DASHBOARD]
    assert [line for line in lines if "|" in line] == expected
    assert lines[-len(expected) - 1 :] == ["---", *expected]


@pytest.mark.parametrize(
    "program",
    [
        "/opt/my tools/cas",
        "/opt/$HOME/cas",
        "/opt/a;id/cas",
        "/opt/a|b/cas",
        "/opt/`id`/cas",
        "/opt/caf\u00e9/cas",
        "/opt/bin/cas\n",
        '/opt/"/cas',
        "",
    ],
)
def test_unsafe_program_path_shows_one_reason_and_no_actions(program: str) -> None:
    text = render_swiftbar(_report(), action_prefix=[program])
    lines = text.splitlines()
    assert lines[:4] == ["CAS OK", "---", "[OK] Spool: all good", "---"]
    assert len(lines) == 5
    assert "path" in lines[4]
    assert "|" not in text


# ------------------------------------------------------------------------------- command prefix


def test_command_prefix_for_program_and_python_fallback() -> None:
    with patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value=CAS):
        assert cas_command_prefix() == [CAS]
    python = str(Path(sys.executable).resolve())
    with patch(
        "cloudalbumsync.launchd.resolve_trusted_binary", side_effect=UnsafePathError("none")
    ):
        assert cas_command_prefix() == [python, "-m", "cloudalbumsync"]
    assert cas_command_prefix("/usr/local/bin/cas") == ["/usr/local/bin/cas"]


# ------------------------------------------------------------------------------- cas status


def test_status_menu_follows_the_saved_pause(
    cfg: AppConfig, menu: Callable[..., list[str]]
) -> None:
    assert menu("status")[-4:] == ["---", FLUSH, PAUSE, DASHBOARD]
    save_pause(cfg.state_dir, now_ts=1_800_000_000.0, hours=None, reason=HOSTILE)
    lines = menu("status")
    assert lines[-3:] == ["---", RESUME, DASHBOARD]
    assert [line for line in lines if "|" in line] == [RESUME, DASHBOARD]


def test_sandbox_and_explicit_config_menus_have_no_actions(
    default_config: Path, menu: Callable[..., list[str]]
) -> None:
    # The actions control the default config, so another config's menu must not offer them.
    for argv in (["status", "--sandbox"], ["--config", str(default_config), "status"]):
        lines = menu(*argv)
        assert lines.count("---") == 1
        assert not any("bash=" in line for line in lines)


@pytest.mark.usefixtures("default_config")
def test_menu_pause_and_resume_parameters_are_valid_commands(cfg: AppConfig) -> None:
    for line in (PAUSE, RESUME):
        argv = [word.split("=", 1)[1] for word in line.split() if word.startswith("param")]
        assert main(argv) == 0
        assert (cfg.state_dir / PAUSE_STATE_FILE).exists() is (line == PAUSE)


# ------------------------------------------------------------------------------- run-flush


def _completed(returncode: int) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr="")


@pytest.mark.usefixtures("agents_dir")
def test_run_flush_starts_the_installed_agent(capsys: pytest.CaptureFixture[str]) -> None:
    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.os.getuid", return_value=501),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", return_value=_completed(0)) as run,
        patch("cloudalbumsync.cli.run_transfer") as transfer,
    ):
        assert main(["launchd", "run-flush"]) == 0
    assert run.call_args.args[0] == ["/bin/launchctl", "kickstart", f"gui/501/{FLUSH_LABEL}"]
    assert run.call_count == 1
    transfer.assert_not_called()
    assert "Started" in capsys.readouterr().out


@pytest.mark.usefixtures("agents_dir")
def test_flush_agent_is_not_started_when_unavailable() -> None:
    with patch("cloudalbumsync.launchd.sys.platform", "linux"):
        assert start_flush_agent() is False
    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", side_effect=UnsafePathError("no")),
    ):
        assert start_flush_agent() is False
    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", return_value=_completed(113)),
    ):
        assert start_flush_agent() is False


@pytest.mark.parametrize("explicit", [False, True])
def test_run_flush_falls_back_to_a_normal_flush(default_config: Path, explicit: bool) -> None:
    selector = ["--config", str(default_config)] if explicit else []
    transfer = MagicMock()
    transfer.return_value.to_dict.return_value = {"status": "ok"}
    bridge = MagicMock()
    bridge.return_value.to_dict.return_value = {"status": "ok"}
    with (
        patch("cloudalbumsync.cli.start_flush_agent", return_value=False),
        patch(
            "cloudalbumsync.cli.verify_photos_library_schema", return_value={"library_uuid": "LIB"}
        ),
        patch("cloudalbumsync.cli.run_transfer", transfer),
        patch("cloudalbumsync.cli._run_bridge_phase", bridge),
        patch("cloudalbumsync.cli.run_spool_export") as export,
    ):
        assert main([*selector, "launchd", "run-flush"]) == 0
    assert transfer.call_args.kwargs == {"library_uuid": "LIB", "dry_run": False}
    assert transfer.call_args.args[0].config_path == default_config
    bridge.assert_called_once()
    export.assert_not_called()


def test_direct_flush_honors_a_pause(cfg: AppConfig, capsys: pytest.CaptureFixture[str]) -> None:
    save_pause(cfg.state_dir, now_ts=1_800_000_000.0, hours=None)
    with (
        patch("cloudalbumsync.cli.start_flush_agent", return_value=False),
        patch("cloudalbumsync.cli.run_transfer") as transfer,
    ):
        assert main(["launchd", "run-flush"]) == 0
    transfer.assert_not_called()
    assert "paused_user" in capsys.readouterr().out


# ------------------------------------------------------------------------------- dashboard


def _dashboard(platform: str, **run: Any) -> tuple[int, MagicMock]:
    with (
        patch("cloudalbumsync.health.evaluate_health", return_value=_report()),
        patch("cloudalbumsync.health.sys.platform", platform),
        patch("cloudalbumsync.health.resolve_trusted_binary", return_value="/usr/bin/open"),
        patch("cloudalbumsync.health.subprocess.run", **run) as run_mock,
    ):
        return main(["dashboard"]), run_mock


def test_dashboard_opens_a_private_file_on_macos(cfg: AppConfig) -> None:
    code, run = _dashboard("darwin", return_value=_completed(0))
    target = cfg.state_dir / DASHBOARD_FILE
    assert code == 0
    assert run.call_args.args[0] == ["/usr/bin/open", str(target)]
    assert not run.call_args.kwargs.get("shell", False)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    page = target.read_text(encoding="utf-8")
    assert "default-src 'none'" in page
    assert "LIVE STATUS" in page


def test_dashboard_prints_the_path_off_macos(
    cfg: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    code, run = _dashboard("linux")
    assert code == 0
    run.assert_not_called()
    target = cfg.state_dir / DASHBOARD_FILE
    assert target.is_file()
    assert str(target) in capsys.readouterr().out


@pytest.mark.parametrize(
    "run",
    [
        {"return_value": _completed(1)},
        {"side_effect": OSError("no exec")},
        {"side_effect": subprocess.TimeoutExpired("open", 15)},
    ],
)
def test_dashboard_reports_when_it_cannot_be_opened(
    run: dict[str, Any], cfg: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _dashboard("darwin", **run)
    assert code == 1
    target = cfg.state_dir / DASHBOARD_FILE
    assert target.is_file()
    assert str(target) in capsys.readouterr().err


@pytest.mark.usefixtures("cfg")
def test_dashboard_reports_a_write_failure(capsys: pytest.CaptureFixture[str]) -> None:
    with patch("cloudalbumsync.health.PinnedDir", side_effect=PermissionError("denied")):
        code, run = _dashboard("darwin", return_value=_completed(0))
    assert code == 1
    run.assert_not_called()
    assert DASHBOARD_FILE in capsys.readouterr().err


def test_flush_agent_requires_matching_config(tmp_path: Path) -> None:
    import plistlib

    agents = tmp_path / "agents"
    agents.mkdir()
    other = tmp_path / "other.yaml"
    mine = tmp_path / "mine.yaml"
    (agents / f"{FLUSH_LABEL}.plist").write_bytes(
        plistlib.dumps({"ProgramArguments": ["cas", "--config", str(other.resolve()), "flush"]})
    )
    with (
        patch("cloudalbumsync.launchd.LAUNCH_AGENTS_DIR", agents),
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.os.getuid", return_value=501),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", return_value=_completed(0)) as run,
    ):
        assert start_flush_agent(mine) is False
        run.assert_not_called()
        assert start_flush_agent(other) is True


def test_flush_agent_config_ignores_malformed_xml(tmp_path: Path) -> None:
    from cloudalbumsync.launchd import _agent_config

    plist = tmp_path / "a.plist"
    plist.write_bytes(b'<?xml version="1.0"?><plist><dict>')
    assert _agent_config(plist) is None


def test_menu_has_no_actions_with_the_interpreter_fallback(
    default_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch(
        "cloudalbumsync.launchd.resolve_trusted_binary", side_effect=UnsafePathError("none")
    ):
        assert main(["status", "--swiftbar"]) == 0
    assert "bash=" not in capsys.readouterr().out


@pytest.mark.parametrize("root", [["cas", "--config", "x"], {"ProgramArguments": "oops"}])
def test_flush_agent_config_ignores_non_dict_plist(tmp_path: Path, root: Any) -> None:
    import plistlib

    from cloudalbumsync.launchd import _agent_config

    plist = tmp_path / "a.plist"
    plist.write_bytes(plistlib.dumps(root))
    assert _agent_config(plist) is None
