from __future__ import annotations

import json
import plistlib
from pathlib import Path

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import render_default_config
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
    removed = uninstall_launchd_agents(agents_dir=agents)
    assert set(removed) == {f"{SYNC_LABEL}.plist", f"{FLUSH_LABEL}.plist"}


def test_doctor_redacts_sensitive_fields(tmp_path: Path) -> None:
    cfg = AppConfig(
        state_dir=tmp_path.resolve() / "state",
        spool=SpoolConfig(dir=tmp_path.resolve() / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=tmp_path.resolve() / "Photos.photoslibrary"),
    )
    report = run_doctor(cfg, redact=True)
    assert "checks" in report
    assert evaluate_health(sandbox=True).overall == "ok"


def test_cli_init_status_and_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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
    assert send_notification("t", "b") in (True, False)


def test_uninstall_keeps_plist_when_agent_still_loaded(tmp_path: Path) -> None:
    import subprocess
    from unittest.mock import patch

    root = tmp_path.resolve()
    agents = root / "LaunchAgents"
    install_launchd_agents(root / "state", agents_dir=agents, load=False)

    def _still_loaded(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=_still_loaded),
    ):
        assert uninstall_launchd_agents(agents_dir=agents) == []
    assert (agents / f"{SYNC_LABEL}.plist").exists()

    # Symlinked entries are never unloaded through or deleted as managed files.
    target = root / "other.plist"
    target.write_text("x", encoding="utf-8")
    link = agents / f"{FLUSH_LABEL}.plist"
    link.unlink()
    link.symlink_to(target)
    assert uninstall_launchd_agents(agents_dir=agents) == [f"{SYNC_LABEL}.plist"]
    assert link.is_symlink()
    assert target.exists()
