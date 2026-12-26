"""`cas status --all`: the health of the default config and every named profile in one place."""

from __future__ import annotations

import json
import re
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync import cli, config, health, mcp_server, profiles
from cloudalbumsync.cli import main
from cloudalbumsync.config import render_default_config, render_profile_config
from cloudalbumsync.models import HealthReport
from cloudalbumsync.pause import PAUSE_STATE_FILE
from cloudalbumsync.profiles import profile_config_path
from cloudalbumsync.sync_db import SYNC_STATE_DB_NAME
from cloudalbumsync.tcc_identity import CaptureStatus, IdentityCapture

LAYERS = ["spool", "transfer", "bridge", "freshness"]


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every home-directory constant at a temporary folder; no `codesign`, fixed disk."""
    root = tmp_path.resolve() / "home"
    conf = root / ".config" / "cloudalbumsync"
    support = root / "Library" / "Application Support"
    caches = root / "Library" / "Caches"
    conf.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    monkeypatch.setattr(profiles, "CONFIG_DIR", conf)
    monkeypatch.setattr(profiles, "PROFILES_DIR", conf / "profiles")
    monkeypatch.setattr(profiles, "PROFILES_STATE_ROOT", support / "CloudAlbumSync-profiles")
    monkeypatch.setattr(profiles, "PROFILES_CACHE_ROOT", caches / "CloudAlbumSync-profiles")
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", conf / "config.yaml")
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", conf / "config.yaml")
    monkeypatch.setattr(config, "DEFAULT_SECRETS_PATH", conf / "secrets.env")
    monkeypatch.setattr(config, "DEFAULT_STATE_DIR", support / "CloudAlbumSync")
    monkeypatch.setattr(config, "DEFAULT_SPOOL_DIR", caches / "CloudAlbumSync" / "spool")
    capture = IdentityCapture(status=CaptureStatus.UNAVAILABLE, identity=None, reason="test")
    monkeypatch.setattr("cloudalbumsync.tcc_identity.capture_identity", lambda **_kw: capture)
    usage = SimpleNamespace(free=500 * 1024**3)
    monkeypatch.setattr("cloudalbumsync.health.shutil.disk_usage", lambda _path: usage)
    return root


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _default() -> Path:
    return _write(profiles.CONFIG_DIR / "config.yaml", render_default_config())


def _profile(name: str, text: str | None = None) -> Path:
    return _write(profile_config_path(name), text or render_profile_config(name))


def _corrupt_state(name: str) -> None:
    """Make the config loadable but its health impossible to evaluate."""
    state = profiles.profile_state_dir(name)
    state.mkdir(parents=True)
    (state / SYNC_STATE_DB_NAME).write_bytes(b"not a database" * 100)


def _run(capsys: pytest.CaptureFixture[str], *args: str) -> str:
    assert main(["status", "--all", *args]) == 0
    return capsys.readouterr().out


def _json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    payload = json.loads(_run(capsys, "--json"))
    assert isinstance(payload, dict)
    return payload


# --------------------------------------------------------------------------- AC 1 and 3


def test_text_shows_every_profile_under_its_name(capsys: pytest.CaptureFixture[str]) -> None:
    _default()
    _profile("archive")
    lines = _run(capsys).splitlines()
    assert [line for line in lines if not line.startswith(" ")] == [
        "Overall: OK",
        "default: OK",
        "archive: OK",
    ]
    layers = [m[1] for line in lines if (m := re.match(r"  \[OK\] (\w+): ", line))]
    assert layers == LAYERS * 2


def test_json_has_the_combined_state_and_a_report_per_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _default()
    _profile("archive")
    payload = _json(capsys)
    assert set(payload) == {"overall", "profiles"}
    assert payload["overall"] == "ok"
    assert set(payload["profiles"]) == {"default", "archive"}
    for report in payload["profiles"].values():
        assert report["overall"] == "ok"
        assert report["sandbox"] is False
        assert [layer["layer"] for layer in report["layers"]] == LAYERS


def test_one_profile_with_a_warning_makes_the_combined_state_warn(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _default()
    text = render_profile_config("archive")
    _profile("archive", re.sub(r"free_min_gb: \S+", "free_min_gb: 9999", text))
    payload = _json(capsys)
    states = {name: report["overall"] for name, report in payload["profiles"].items()}
    assert states == {"default": "ok", "archive": "warn"}
    assert payload["overall"] == "warn"


# --------------------------------------------------------------------------- AC 2


@pytest.mark.parametrize("problem", ["bad_yaml", "corrupt_state"])
def test_broken_profile_is_an_error_and_the_others_still_show(
    problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    _profile("archive", "nas: [unclosed" if problem == "bad_yaml" else None)
    if problem == "corrupt_state":
        _corrupt_state("archive")
    _profile("travel")

    payload = _json(capsys)
    assert payload["overall"] == "warn"
    broken = payload["profiles"]["archive"]
    assert set(broken) == {"overall", "error"}
    assert broken["overall"] == "error"
    assert broken["error"]
    assert payload["profiles"]["default"]["overall"] == "ok"
    assert payload["profiles"]["travel"]["overall"] == "ok"

    lines = _run(capsys).splitlines()
    assert lines[0] == "Overall: WARN"
    index = lines.index("archive: ERROR")
    assert lines[index + 1] == f"  [ERROR] {broken['error']}"
    assert "travel: OK" in lines

    menu = _run(capsys, "--swiftbar").splitlines()
    assert menu[0] == "CAS !"
    index = menu.index("archive: ERROR")
    assert menu[index + 1].startswith("[ERROR] ")
    assert menu[index + 2 : index + 4] == ["---", "travel: OK"]


def test_broken_default_does_not_hide_a_profile(capsys: pytest.CaptureFixture[str]) -> None:
    _write(profiles.CONFIG_DIR / "config.yaml", "- not a mapping\n")
    _profile("archive")
    payload = _json(capsys)
    states = {name: report["overall"] for name, report in payload["profiles"].items()}
    assert states == {"default": "error", "archive": "ok"}


@pytest.mark.parametrize(
    ("line", "leak"),
    [
        ("nas: {host: 'private host', user: sync, remote_path: /volume1/x}", "private"),
        ("nas: {host: nas, user: 'private user', remote_path: /volume1/x}", "private"),
        ("nas: {host: nas, user: sync, remote_path: 'volume1/private'}", "private"),
        ("nas: {host: private-host", "private"),
        ("- private", "private"),
    ],
)
def test_error_reasons_carry_no_config_values_or_paths(
    line: str, leak: str, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    _profile("archive", line + "\n")
    for output in ([], ["--json"], ["--swiftbar"]):
        out = _run(capsys, *output)
        assert "archive" in out
        assert leak not in out
        assert str(home) not in out


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (PermissionError(13, "Permission denied", "/data/private dir/x.db"), "Permission denied"),
        (OSError("private detail"), "OSError"),
        (ValueError("/data/private dir/a.jsonl:3 must be a JSON object"), "ValueError: <PATH>"),
        (ValueError(""), "ValueError"),
        (RuntimeError("bad\x1b[31m state\nprivate second line"), "RuntimeError: bad state"),
    ],
)
def test_unexpected_errors_are_caught_per_profile(
    exc: Exception, reason: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    _profile("archive")
    real = health.evaluate_health

    def fail_for_archive(cfg: Any, **kwargs: Any) -> HealthReport:
        assert cfg is not None  # None would return the fake sandbox report
        if cfg.profile == "archive":
            raise exc
        return real(cfg, **kwargs)

    with patch("cloudalbumsync.health.evaluate_health", side_effect=fail_for_archive) as evaluate:
        payload = _json(capsys)
    assert evaluate.call_count == 2
    assert payload["profiles"]["archive"] == {"overall": "error", "error": reason}
    assert payload["profiles"]["default"]["overall"] == "ok"


def test_reports_hide_the_nas_host_user_and_path(capsys: pytest.CaptureFixture[str]) -> None:
    _default()
    _profile("archive")
    real = health.evaluate_health

    def with_identifiers(cfg: Any, **kwargs: Any) -> HealthReport:
        report = real(cfg, **kwargs)
        nas = cfg.nas
        report.checks["note"] = f"{nas.user} on {nas.host} in {nas.remote_path}"
        return report

    with patch("cloudalbumsync.health.evaluate_health", side_effect=with_identifiers):
        payload = _json(capsys)
    for report in payload["profiles"].values():
        assert report["checks"]["note"] == "<USER> on <HOST> in <REMOTE_PATH>"


def test_reports_hide_folders_outside_the_home_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    state = tmp_path.resolve() / "private volume" / "state"
    _profile("archive", f"state_dir: '{state}'\n" + render_profile_config("archive"))
    state.mkdir(parents=True)
    (state / PAUSE_STATE_FILE).symlink_to(tmp_path / "elsewhere")
    report = _json(capsys)["profiles"]["archive"]
    assert report["overall"] == "warn"
    assert "<PATH>" in report["checks"]["pause"]["error"]
    assert "private" not in json.dumps(report)


# --------------------------------------------------------------------------- AC 4 and 5


def test_template_runs_status_all() -> None:
    template = files("cloudalbumsync.templates").joinpath("swiftbar.15m.sh").read_text("utf-8")
    assert [line.strip() for line in template.splitlines() if "cas status" in line] == [
        "exec cas status --all --swiftbar"
    ]


@pytest.mark.parametrize("broken", [False, True])
def test_swiftbar_with_only_the_default_config_is_unchanged(
    broken: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _default()
    if broken:
        _write(path, "- not a mapping\n")
    results = []
    for argv in (["status", "--swiftbar"], ["status", "--all", "--swiftbar"]):
        code = main(argv)
        results.append((code, capsys.readouterr()))
    assert results[0] == results[1]
    assert results[0][0] == int(broken)


def test_swiftbar_has_one_badge_and_a_section_per_profile(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _default()
    _profile("archive")
    badge, *sections = _run(capsys, "--swiftbar").split("---\n")
    assert badge == "CAS OK\n"
    assert [section.splitlines()[0] for section in sections] == ["default: OK", "archive: OK"]
    for section in sections:
        titles = [line.split(":")[0] for line in section.splitlines()[1:]]
        assert titles == [f"[OK] {layer.title()}" for layer in LAYERS]


def test_swiftbar_neutralizes_an_error_reason(capsys: pytest.CaptureFixture[str]) -> None:
    _default()
    _profile("archive")
    hostile = ValueError("x | bash=/bin/sh param1=-c")
    with patch("cloudalbumsync.health.evaluate_health", side_effect=hostile):
        assert "|" not in _run(capsys, "--swiftbar")


# --------------------------------------------------------------------------- AC 6


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (["--profile", "archive"], []),
        (["--config", "other.yaml"], []),
        ([], ["--html", "out.html"]),
        ([], ["--sandbox"]),
        ([], ["--probe-remote"]),
    ],
)
def test_all_refuses_options_for_one_config(
    before: list[str], after: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    _profile("archive")
    with (
        patch("cloudalbumsync.health.evaluate_health") as evaluate,
        patch("cloudalbumsync.cli.probe_remote") as probe,
    ):
        assert main([*before, "status", "--all", *after]) == 1
    evaluate.assert_not_called()
    probe.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--all cannot be combined with" in captured.err


# --------------------------------------------------------------------------- AC 8


@pytest.mark.parametrize("output", [[], ["--json"], ["--swiftbar"]])
def test_without_any_config_the_message_is_that_of_status(
    output: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["status", *output]) == 1
    expected = capsys.readouterr()
    assert "Configuration file not found" in expected.err
    assert main(["status", "--all", *output]) == 1
    assert capsys.readouterr() == expected


def test_missing_default_is_left_out_when_a_profile_exists(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _profile("archive")
    payload = _json(capsys)
    assert payload["overall"] == "ok"
    assert set(payload["profiles"]) == {"archive"}
    assert _run(capsys, "--swiftbar").splitlines()[:3] == ["CAS OK", "---", "archive: OK"]


def test_unreadable_profiles_folder_fails_without_a_path(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _default()
    (home / "elsewhere").mkdir()
    profiles.PROFILES_DIR.symlink_to(home / "elsewhere")
    assert main(["status", "--all"]) == 1
    err = capsys.readouterr().err
    assert "profiles folder" in err
    assert str(home) not in err


# --------------------------------------------------------------------------- AC 7


def test_mcp_lists_names_and_states_only(home: Path) -> None:
    _default()
    _profile("archive", "nas: [unclosed")
    _profile("travel")
    before = sorted(home.rglob("*"))
    with patch("socket.socket", side_effect=AssertionError("no network allowed")):
        assert mcp_server.list_profile_states() == [
            {"name": "default", "overall": "ok"},
            {"name": "archive", "overall": "error"},
            {"name": "travel", "overall": "ok"},
        ]
    assert sorted(home.rglob("*")) == before


def test_mcp_without_any_config_returns_an_empty_list() -> None:
    assert mcp_server.list_profile_states() == []
