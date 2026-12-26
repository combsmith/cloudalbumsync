from __future__ import annotations

import json
import plistlib
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import render_default_config
from cloudalbumsync.exceptions import CanaryFailedError, UnsafePathError
from cloudalbumsync.health import (
    evaluate_health,
    render_dashboard_html,
    render_swiftbar,
    run_doctor,
)
from cloudalbumsync.launchd import (
    FLUSH_LABEL,
    SYNC_LABEL,
    install_launchd_agents,
    launchd_status,
    render_launchd_plists,
    uninstall_launchd_agents,
)
from cloudalbumsync.models import (
    AppConfig,
    HealthLayerStatus,
    HealthReport,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
)
from cloudalbumsync.notify import send_notification
from cloudalbumsync.sanitizers import swiftbar_safe_text
from cloudalbumsync.tcc_identity import (
    BASELINE_FILE,
    STATUS_TIMEOUT_SECONDS,
    CaptureStatus,
    IdentityCapture,
    InterpreterIdentity,
    load_baseline,
    save_baseline,
)


def test_swiftbar_and_html_escape_untrusted_text() -> None:
    report = HealthReport(
        overall="warn",
        generated_at=1.0,
        layers=(
            HealthLayerStatus(
                layer="bridge",
                status="warn",
                summary="<script>alert(1)</script> | bash=/bin/sh",
            ),
        ),
    )
    sb = render_swiftbar(report)
    assert "CAS !" in sb
    assert "| bash=" not in sb
    assert "\u00a6 bash=" in sb

    html_out = render_dashboard_html(report)
    assert "default-src 'none'" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out


def test_launchd_plist_aqua_and_lifecycle(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    plists = render_launchd_plists(root / "state", cas_binary="/opt/homebrew/bin/cas")
    sync_data = plistlib.loads(plists[f"{SYNC_LABEL}.plist"])
    assert sync_data["LimitLoadToSessionType"] == "Aqua"
    assert sync_data["ProcessType"] == "Background"
    assert "/opt/homebrew/bin" in sync_data["EnvironmentVariables"]["PATH"]

    agents = root / "LaunchAgents"
    written = install_launchd_agents(root / "state", agents_dir=agents, load=False)
    assert len(written) == 2
    assert launchd_status(agents_dir=agents) == {SYNC_LABEL: True, FLUSH_LABEL: True}
    with patch("cloudalbumsync.launchd.sys.platform", "linux"):
        removed = uninstall_launchd_agents(agents_dir=agents)
    assert set(removed) == {f"{SYNC_LABEL}.plist", f"{FLUSH_LABEL}.plist"}


def _homebrew_install(prefix: Path, *, version: str = "0.2.0") -> Path:
    """Create the files `brew install` leaves behind and return the formula's virtualenv."""
    keg = prefix / "Cellar" / "cloudalbumsync" / version
    venv = keg / "libexec"
    for directory in (venv / "bin", keg / "bin", prefix / "bin", prefix / "opt"):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    script = venv / "bin" / "cas"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o700)
    (keg / "bin" / "cas").symlink_to(script)
    for link, target in (
        (prefix / "bin" / "cas", keg / "bin" / "cas"),
        (prefix / "opt" / "cloudalbumsync", keg),
    ):
        link.unlink(missing_ok=True)
        link.symlink_to(target)
    return venv


@pytest.mark.parametrize("via_opt_link", [False, True])
def test_launchd_uses_stable_path_for_homebrew_install(tmp_path: Path, via_opt_link: bool) -> None:
    prefix = tmp_path.resolve() / "homebrew"
    venv = _homebrew_install(prefix)
    active = prefix / "opt" / "cloudalbumsync" / "libexec" if via_opt_link else venv
    with patch("cloudalbumsync.launchd.sys.prefix", str(active)):
        plists = render_launchd_plists(tmp_path / "state")
    assert len(plists) == 2
    for data in plists.values():
        assert plistlib.loads(data)["ProgramArguments"][0] == str(prefix / "bin" / "cas")
        assert b"Cellar" not in data


def test_launchd_homebrew_path_ignores_group_writable_bin_dir(tmp_path: Path) -> None:
    # Homebrew makes <prefix>/bin group-writable, so the trusted-directory lookup skips it.
    prefix = tmp_path.resolve() / "homebrew"
    venv = _homebrew_install(prefix)
    with (
        patch("cloudalbumsync.launchd.sys.prefix", str(venv)),
        patch(
            "cloudalbumsync.launchd.resolve_trusted_binary",
            side_effect=UnsafePathError("untrusted"),
        ),
    ):
        plists = render_launchd_plists(tmp_path / "state")
    args = plistlib.loads(plists[f"{SYNC_LABEL}.plist"])["ProgramArguments"]
    assert args == [str(prefix / "bin" / "cas"), "sync"]


def test_launchd_refuses_homebrew_cas_writable_by_others(tmp_path: Path) -> None:
    prefix = tmp_path.resolve() / "homebrew"
    venv = _homebrew_install(prefix)
    (venv / "bin" / "cas").chmod(0o775)
    with (
        patch("cloudalbumsync.launchd.sys.prefix", str(venv)),
        pytest.raises(UnsafePathError, match="brew link cloudalbumsync"),
    ):
        render_launchd_plists(tmp_path / "state")


@pytest.mark.parametrize("foreign", ["missing", "script", "loop", "directory"])
def test_launchd_refuses_homebrew_install_without_its_own_link(
    tmp_path: Path, foreign: str
) -> None:
    prefix = tmp_path.resolve() / "homebrew"
    venv = _homebrew_install(prefix)
    link = prefix / "bin" / "cas"
    link.unlink()
    if foreign == "script":
        link.write_text("#!/bin/sh\n", encoding="utf-8")
    elif foreign == "loop":
        link.symlink_to(link)
    elif foreign == "directory":
        link.symlink_to(venv / "bin")
    with (
        patch("cloudalbumsync.launchd.sys.prefix", str(venv)),
        pytest.raises(UnsafePathError, match="brew link cloudalbumsync"),
    ):
        render_launchd_plists(tmp_path / "state")


def test_launchd_refuses_link_into_another_keg_version(tmp_path: Path) -> None:
    prefix = tmp_path.resolve() / "homebrew"
    old = _homebrew_install(prefix, version="0.1.0")
    venv = _homebrew_install(prefix, version="0.2.0")
    link = prefix / "bin" / "cas"
    link.unlink()
    link.symlink_to(old / "bin" / "cas")
    with (
        patch("cloudalbumsync.launchd.sys.prefix", str(venv)),
        pytest.raises(UnsafePathError, match="brew link cloudalbumsync"),
    ):
        render_launchd_plists(tmp_path / "state")


def test_launchd_refuses_link_to_other_executable_in_same_keg(tmp_path: Path) -> None:
    prefix = tmp_path.resolve() / "homebrew"
    venv = _homebrew_install(prefix)
    python = venv / "bin" / "python"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o700)
    link = prefix / "bin" / "cas"
    link.unlink()
    link.symlink_to(python)
    with (
        patch("cloudalbumsync.launchd.sys.prefix", str(venv)),
        pytest.raises(UnsafePathError, match="brew link cloudalbumsync"),
    ):
        render_launchd_plists(tmp_path / "state")


def test_launchd_keeps_environment_bin_first_for_venv_and_pipx(tmp_path: Path) -> None:
    venv = tmp_path.resolve() / "venvs" / "cloudalbumsync"
    (venv / "bin").mkdir(parents=True, mode=0o700)
    script = venv / "bin" / "cas"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o700)
    with patch("cloudalbumsync.launchd.sys.prefix", str(venv)):
        plists = render_launchd_plists(tmp_path / "state")
    args = plistlib.loads(plists[f"{SYNC_LABEL}.plist"])["ProgramArguments"]
    assert args == [str(script), "sync"]


def test_doctor_redacts_sensitive_fields(tmp_path: Path) -> None:
    from unittest.mock import patch

    cfg = AppConfig(
        state_dir=tmp_path.resolve() / "state",
        spool=SpoolConfig(dir=tmp_path.resolve() / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=tmp_path.resolve() / "Photos.photoslibrary"),
    )
    fake_health = HealthReport(
        overall="warn",
        generated_at=1.0,
        layers=(
            HealthLayerStatus(
                layer="spool",
                status="warn",
                summary="failed for " + "/Users/" + "alice/Pictures at 192.0.2.5",
            ),
        ),
    )
    with patch("cloudalbumsync.health.evaluate_health", return_value=fake_health):
        report = run_doctor(cfg, redact=True)
    serialized = json.dumps(report)
    assert "alice" not in serialized
    assert "192.0.2.5" not in serialized
    assert "/Users/<USER>" in serialized
    assert "<IP>" in serialized
    assert evaluate_health(sandbox=True).overall == "ok"


def test_cli_init_status_and_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess
    from unittest.mock import patch

    root = tmp_path.resolve()
    cfg_path = root / "config.yaml"
    assert main(["init", "--output", str(cfg_path)]) == 0
    capsys.readouterr()
    assert cfg_path.exists()
    cfg_path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool")),
        encoding="utf-8",
    )

    assert main(["status", "--sandbox", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sandbox"] is True

    assert main(["status", "--sandbox", "--swiftbar"]) == 0
    assert "CAS OK" in capsys.readouterr().out

    dash = root / "dashboard.html"
    assert main(["status", "--sandbox", "--html", str(dash)]) == 0
    assert dash.is_file()

    assert main(["--config", str(cfg_path), "problems", "list"]) == 0
    assert main(["--config", str(cfg_path), "launchd", "render"]) == 0
    ok_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with (
        patch("cloudalbumsync.notify.sys.platform", "darwin"),
        patch("cloudalbumsync.notify.resolve_trusted_binary", return_value="/usr/bin/osascript"),
        patch("cloudalbumsync.notify.subprocess.run", return_value=ok_proc) as run_mock,
    ):
        assert send_notification("t", "b") is True
    assert run_mock.call_args.args[0][0] == "/usr/bin/osascript"


def test_uninstall_keeps_plist_when_agent_still_loaded(tmp_path: Path) -> None:
    import subprocess
    from unittest.mock import patch

    root = tmp_path.resolve()
    agents = root / "LaunchAgents"
    install_launchd_agents(root / "state", agents_dir=agents, load=False)

    def _still_loaded(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    def _unloaded(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd, returncode=1 if cmd[1] == "print" else 0, stdout="", stderr=""
        )

    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=_still_loaded),
        patch("cloudalbumsync.launchd.sleep"),
    ):
        assert uninstall_launchd_agents(agents_dir=agents) == []
    assert (agents / f"{SYNC_LABEL}.plist").exists()

    # Symlinked entries are never unloaded through or deleted as managed files.
    target = root / "other.plist"
    target.write_text("x", encoding="utf-8")
    link = agents / f"{FLUSH_LABEL}.plist"
    link.unlink()
    link.symlink_to(target)
    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=_unloaded),
    ):
        assert uninstall_launchd_agents(agents_dir=agents) == [f"{SYNC_LABEL}.plist"]
    assert link.is_symlink()
    assert target.exists()


# --- TCC identity drift -------------------------------------------------------------------

CELLAR = "/opt/homebrew/Cellar/python@3.12"
OLD_IDENTITY = InterpreterIdentity(
    executable=f"{CELLAR}/3.12.8/bin/python3.12",
    python_version="3.12.8",
    app_executable=f"{CELLAR}/3.12.8/Resources/Python.app/Contents/MacOS/Python",
    cdhash="0a" * 20,
    designated_requirement='identifier "org.python.python" and anchor apple generic',
    team_id="ABCDE12345",
)
NEW_IDENTITY = replace(
    OLD_IDENTITY,
    executable=f"{CELLAR}/3.12.9/bin/python3.12",
    app_executable=f"{CELLAR}/3.12.9/Resources/Python.app/Contents/MacOS/Python",
    cdhash="0b" * 20,
)
ADHOC_IDENTITY = replace(
    OLD_IDENTITY, designated_requirement=f'cdhash H"{"0a" * 20}"', team_id="", app_executable=""
)


def _tcc_cfg(root: Path) -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool", free_min_gb=0.0),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


@contextmanager
def _running(identity: InterpreterIdentity | None, reason: str = "") -> Iterator[None]:
    """Pretend the current interpreter has `identity` (None: capture is unavailable)."""
    status = CaptureStatus.UNAVAILABLE if identity is None else CaptureStatus.AVAILABLE
    capture = IdentityCapture(status=status, identity=identity, reason=reason)
    with patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture):
        yield


@contextmanager
def _canaries(error: str | None = None) -> Iterator[None]:
    outcome: dict[str, Any] = (
        {"side_effect": CanaryFailedError(error)}
        if error
        else {"return_value": {"asset_count": 3, "library_uuid": "LIB"}}
    )
    with (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch("cloudalbumsync.health.verify_photos_library_schema", **outcome),
    ):
        yield


def _doctor(cfg: AppConfig, capsys: pytest.CaptureFixture[str], *flags: str) -> dict[str, Any]:
    with patch("cloudalbumsync.cli.load_config", return_value=cfg):
        assert main(["doctor", *flags]) == 0
    report = json.loads(capsys.readouterr().out)
    assert isinstance(report, dict)
    return report


def _install(cfg: AppConfig, agents: Path, capsys: pytest.CaptureFixture[str]) -> str:
    with (
        patch("cloudalbumsync.cli.load_config", return_value=cfg),
        patch("cloudalbumsync.launchd.LAUNCH_AGENTS_DIR", agents),
        patch("cloudalbumsync.launchd.sys.platform", "linux"),
    ):
        assert main(["launchd", "install"]) == 0
    assert launchd_status(agents_dir=agents) == {SYNC_LABEL: True, FLUSH_LABEL: True}
    return capsys.readouterr().out


def test_doctor_drift_warning_survives_consecutive_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    saved = save_baseline(cfg.state_dir, OLD_IDENTITY)
    before = saved.read_bytes()
    with _running(NEW_IDENTITY), _canaries():
        reports = [_doctor(cfg, capsys), _doctor(cfg, capsys)]
    for report in reports:
        check = report["checks"]["tcc_identity"]
        assert check["status"] == "WARN"
        assert check["old_path"] == OLD_IDENTITY.executable
        assert check["new_path"] == NEW_IDENTITY.executable
        assert check["binaries"] == [NEW_IDENTITY.executable, NEW_IDENTITY.app_executable]
        steps = "\n".join(check["steps"])
        assert "Privacy & Security > Full Disk Access" in steps
        assert "Privacy & Security > Automation" in steps
        assert "cas launchd install" in check["steps"][-1]
        assert report["overall"] == "warn"
    assert saved.read_bytes() == before


def test_doctor_drift_on_requirement_change_with_same_path(tmp_path: Path) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    save_baseline(cfg.state_dir, OLD_IDENTITY)
    with _running(ADHOC_IDENTITY), _canaries():
        check = run_doctor(cfg)["checks"]["tcc_identity"]
    assert check["status"] == "WARN"
    assert check["changed"] == ["designated_requirement"]
    assert check["binaries"] == [ADHOC_IDENTITY.executable]


def test_doctor_saves_first_baseline_only_without_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    baseline = cfg.state_dir / BASELINE_FILE
    with _running(OLD_IDENTITY):
        with _canaries("Full Disk Access denied"):
            report = _doctor(cfg, capsys)
        assert report["checks"]["photos_sqlite"].startswith("ERROR")
        assert report["checks"]["tcc_identity"]["binaries"][0] == OLD_IDENTITY.executable
        assert not baseline.exists()
        with _canaries():
            _doctor(cfg, capsys, "--redact")
    assert load_baseline(cfg.state_dir).identity == OLD_IDENTITY


def test_doctor_keeps_unreadable_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    cfg.state_dir.mkdir()
    baseline = cfg.state_dir / BASELINE_FILE
    baseline.write_text("not json", encoding="utf-8")
    with _running(OLD_IDENTITY), _canaries():
        report = _doctor(cfg, capsys)
    check = report["checks"]["tcc_identity"]
    assert check["status"] == "WARN"
    assert "cas launchd install" in check["steps"][-1]
    assert report["overall"] == "ok"
    assert baseline.read_text(encoding="utf-8") == "not json"


def test_doctor_save_failure_is_a_note(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    with (
        _running(OLD_IDENTITY),
        _canaries(),
        patch("cloudalbumsync.tcc_identity.save_baseline", side_effect=OSError("disk full")),
        patch("cloudalbumsync.cli.load_config", return_value=cfg),
    ):
        assert main(["doctor"]) == 0
    captured = capsys.readouterr()
    json.loads(captured.out)
    assert "disk full" in captured.err


@pytest.mark.parametrize("with_baseline", [True, False])
def test_doctor_adhoc_warning_keeps_overall_and_badge(tmp_path: Path, with_baseline: bool) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    if with_baseline:
        save_baseline(cfg.state_dir, ADHOC_IDENTITY)
    with _running(ADHOC_IDENTITY), _canaries():
        report = run_doctor(cfg)
        badge = render_swiftbar(evaluate_health(cfg)).splitlines()[0]
    check = report["checks"]["tcc_identity"]
    assert check["status"] == "WARN"
    assert "will not survive" in check["summary"]
    assert check["binaries"] == [ADHOC_IDENTITY.executable]
    assert report["overall"] == "ok"
    assert badge == "CAS OK"


def test_doctor_unchanged_and_unavailable_identity(tmp_path: Path) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    save_baseline(cfg.state_dir, OLD_IDENTITY)
    with _canaries():
        with _running(OLD_IDENTITY):
            unchanged = run_doctor(cfg)
        with _running(None, "codesign timed out after 3s"):
            unavailable = run_doctor(cfg)
    assert unchanged["checks"]["tcc_identity"]["status"] == "ok"
    assert unavailable["checks"]["tcc_identity"] == {
        "status": "unavailable",
        "reason": "codesign timed out after 3s",
    }
    assert unchanged["overall"] == unavailable["overall"] == "ok"


def test_status_and_swiftbar_report_drift_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    with patch("cloudalbumsync.cli.load_config", return_value=cfg):
        with _running(OLD_IDENTITY):
            assert main(["status", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["overall"] == "ok"
        assert not (cfg.state_dir / BASELINE_FILE).exists()

        saved = save_baseline(cfg.state_dir, OLD_IDENTITY)
        before = saved.read_bytes()
        with _running(NEW_IDENTITY):
            assert main(["status", "--json"]) == 0
            report = json.loads(capsys.readouterr().out)
            assert main(["status", "--swiftbar"]) == 0
            menu = capsys.readouterr().out.splitlines()
    assert report["overall"] == "warn"
    assert [layer["layer"] for layer in report["layers"]] == [
        "spool",
        "transfer",
        "bridge",
        "freshness",
    ]
    freshness = report["layers"][-1]
    assert freshness["status"] == "warn"
    assert swiftbar_safe_text(freshness["summary"]) == freshness["summary"]
    assert menu[0] == "CAS !"
    assert any("[WARN] Freshness" in line and "TCC drift" in line for line in menu)
    assert saved.read_bytes() == before


def test_status_uses_short_codesign_timeout_and_ignores_unavailable(tmp_path: Path) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    save_baseline(cfg.state_dir, OLD_IDENTITY)
    expired = subprocess.TimeoutExpired("codesign", STATUS_TIMEOUT_SECONDS)
    with (
        patch("cloudalbumsync.tcc_identity.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.tcc_identity.resolve_trusted_binary", return_value="/usr/bin/codesign"
        ),
        patch("cloudalbumsync.tcc_identity.subprocess.run", side_effect=expired) as run_mock,
    ):
        report = evaluate_health(cfg)
    codesign_calls = [c for c in run_mock.call_args_list if c.args[0][0] == "/usr/bin/codesign"]
    assert [c.kwargs["timeout"] for c in codesign_calls] == [STATUS_TIMEOUT_SECONDS]
    assert report.overall == "ok"


def test_launchd_install_records_baseline_and_prints_steps_on_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    cfg = _tcc_cfg(root)
    agents = root / "LaunchAgents"
    with _running(OLD_IDENTITY):
        first = _install(cfg, agents, capsys)
    assert "Full Disk Access" not in first
    assert load_baseline(cfg.state_dir).identity == OLD_IDENTITY

    with _running(NEW_IDENTITY):
        drifted = _install(cfg, agents, capsys)
        again = _install(cfg, agents, capsys)
        assert evaluate_health(cfg).overall == "ok"
    assert "Privacy & Security > Full Disk Access" in drifted
    assert "Privacy & Security > Automation" in drifted
    for path in (OLD_IDENTITY.executable, NEW_IDENTITY.executable, NEW_IDENTITY.app_executable):
        assert path in drifted
    assert "Full Disk Access" not in again
    assert load_baseline(cfg.state_dir).identity == NEW_IDENTITY


def test_launchd_install_survives_capture_and_save_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    cfg = _tcc_cfg(root)
    save_baseline(cfg.state_dir, OLD_IDENTITY)
    with _running(None, "interpreter is not code-signed"):
        out = _install(cfg, root / "LaunchAgents", capsys)
    assert "Note:" in out
    assert "interpreter is not code-signed" in out
    with (
        _running(NEW_IDENTITY),
        patch("cloudalbumsync.tcc_identity.save_baseline", side_effect=OSError("disk full")),
    ):
        out = _install(cfg, root / "LaunchAgents", capsys)
    assert "Note:" in out
    assert "disk full" in out
    assert "Privacy & Security > Full Disk Access" in out
    assert load_baseline(cfg.state_dir).identity == OLD_IDENTITY


def test_doctor_does_not_baseline_with_structured_check_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _tcc_cfg(tmp_path.resolve())
    with _running(ADHOC_IDENTITY), _canaries():
        _doctor(cfg, capsys)
    assert not (cfg.state_dir / BASELINE_FILE).exists()


def test_check_failed_flags_structured_failures() -> None:
    from cloudalbumsync.cli import _has_error_check

    assert _has_error_check({"nas_probe": {"state": "unreachable"}})
    assert _has_error_check({"pause": {"error": "corrupt"}})
    assert not _has_error_check({"nas_probe": {"state": "ok"}, "lock": {"held": False}})
    assert not _has_error_check({"immich_canary": {"state": "not_available"}})
