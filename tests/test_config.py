from __future__ import annotations

import json
import os
import stat
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml

from cloudalbumsync.cli import _run_bridge_phase, main
from cloudalbumsync.config import (
    load_config,
    render_config,
    render_default_config,
    render_profile_config,
    starter_settings,
)
from cloudalbumsync.exceptions import ConfigError, SystemLibraryMismatchError, UnsafePathError
from cloudalbumsync.models import (
    ForwardMirrorConfig,
    ImmichConfig,
    MonitoringConfig,
    NetworkConfig,
    PowerConfig,
    SpoolRunResult,
    TransferRunResult,
)

DETECT = "cloudalbumsync.config.detect_system_photo_library"


@pytest.fixture(autouse=True)
def _no_system_library() -> Iterator[None]:
    """Keep results independent of the host's real System Photo Library."""
    with patch(DETECT, return_value=None):
        yield


def _write_cfg(path: Path, body: str, mode: int = 0o600) -> Path:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_load_valid_config_and_default_template(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg_file = _write_cfg(root / "config.yaml", render_default_config())
    cfg = load_config(cfg_file)
    assert cfg.spool.filename_template == "{original_name}_{uuid|slice(0:8)}"
    assert cfg.photos.conflict_policy == "fill_empty_only"
    assert cfg.photos.managed_album_prefixes == ("Immich/",)
    assert cfg.immich.mode == "immich_api"
    as_dict = cfg.to_dict()
    assert isinstance(as_dict["state_dir"], str)


def _load_directory_template(root: Path, value: object) -> str:
    settings = yaml.safe_load(render_default_config())
    settings["spool"]["directory_template"] = value
    cfg_file = _write_cfg(root / "config.yaml", yaml.safe_dump(settings))
    return load_config(cfg_file).spool.directory_template


def test_directory_template_defaults_to_empty(tmp_path: Path) -> None:
    cfg_file = _write_cfg(tmp_path.resolve() / "config.yaml", render_default_config())
    assert load_config(cfg_file).spool.directory_template == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("{created.year}/{created.mm}", "{created.year}/{created.mm}"),
        ("  {created.year}  ", "{created.year}"),
        ("   ", ""),
        ("Été/{created.year}..{created.mm}", "Été/{created.year}..{created.mm}"),
    ],
)
def test_directory_template_accepts_relative_templates(
    tmp_path: Path, value: str, expected: str
) -> None:
    assert _load_directory_template(tmp_path.resolve(), value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "--library",
        " -x",
        "/volume1/{created.year}",
        "{created.year}\\{created.mm}",
        "..",
        "../{created.year}",
        "{created.year}/../{created.mm}",
        "{created.year}/..",
        "{created.year}/ .. /x",
        "{created.year}\n{created.mm}",
        "{created.year}\x00",
        "{created.year}\x1b[31m",
        "{created.year}\x7f",
        2026,
        None,
        True,
        ["{created.year}"],
    ],
)
def test_directory_template_rejects_unsafe_values(tmp_path: Path, value: object) -> None:
    with pytest.raises(ConfigError, match=r"spool\.directory_template"):
        _load_directory_template(tmp_path.resolve(), value)


def test_disjoint_spool_and_state_dir_enforced(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    nested_spool = state_dir / "spool"
    lib_dir = root / "Photos.photoslibrary"
    nested = f"""
state_dir: "{state_dir}"
spool:
  dir: "{nested_spool}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "disabled"
photos:
  library_path: "{lib_dir}"
"""
    cfg_file = _write_cfg(root / "bad.yaml", nested)
    with pytest.raises(ConfigError, match="strictly disjoint"):
        load_config(cfg_file)

    archive_state = root / "Archive" / "state"
    archive_spool = root / "archive"
    folded = f"""
state_dir: "{archive_state}"
spool:
  dir: "{archive_spool}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "disabled"
photos:
  library_path: "{lib_dir}"
"""
    with pytest.raises(ConfigError, match="strictly disjoint"):
        load_config(_write_cfg(root / "folded.yaml", folded))


def test_rejects_world_writable_config_and_invalid_modes(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    spool_dir = root / "spool"
    lib_dir = root / "Photos.photoslibrary"
    cfg_file = _write_cfg(root / "open.yaml", render_default_config())
    fake_stat = SimpleNamespace(st_mode=stat.S_IFREG | 0o660, st_uid=os.getuid())
    with (
        patch("cloudalbumsync._safe_io.os.lstat", return_value=fake_stat),
        pytest.raises(UnsafePathError),
    ):
        load_config(cfg_file)

    link_cfg = root / "link.yaml"
    link_cfg.symlink_to(cfg_file)
    with pytest.raises(UnsafePathError):
        load_config(link_cfg)

    bad_mode = f"""
state_dir: "{state_dir}"
spool:
  dir: "{spool_dir}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "magic"
photos:
  library_path: "{lib_dir}"
"""
    with pytest.raises(ConfigError, match=r"immich\.mode"):
        load_config(_write_cfg(root / "bad_mode.yaml", bad_mode))

    with pytest.raises(ConfigError, match="not found"):
        load_config(root / "missing.yaml")


def test_nested_album_folders_is_a_strict_boolean_defaulting_to_false(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    starter = render_default_config()
    assert "nested_album_folders: false" in starter
    assert load_config(_write_cfg(root / "a.yaml", starter)).photos.nested_album_folders is False

    line = "  nested_album_folders: false\n"
    omitted = starter.replace(line, "")
    assert load_config(_write_cfg(root / "b.yaml", omitted)).photos.nested_album_folders is False
    enabled = starter.replace(line, "  nested_album_folders: true\n")
    assert load_config(_write_cfg(root / "c.yaml", enabled)).photos.nested_album_folders is True
    for bad in ('"true"', "1", "null"):
        body = starter.replace(line, f"  nested_album_folders: {bad}\n")
        with pytest.raises(ConfigError, match=r"photos\.nested_album_folders must be a YAML bool"):
            load_config(_write_cfg(root / "bad.yaml", body))


# --------------------------------------------------------------------------- power policy


def _without_power() -> str:
    body, found, _section = render_default_config().partition("\npower:\n")
    assert found
    return body + "\n"


def _power_cfg(root: Path, lines: str) -> Path:
    return _write_cfg(root / "power.yaml", f"{_without_power()}power:\n{lines}")


def test_power_section_is_optional_and_defaults_to_flush_only(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    assert PowerConfig() == PowerConfig(on_battery="flush_only", respect_low_power_mode=True)
    assert "power" not in yaml.safe_load(_without_power())
    assert load_config(_write_cfg(root / "none.yaml", _without_power())).power == PowerConfig()
    with pytest.raises(ConfigError, match="'power' must be a mapping"):
        load_config(_write_cfg(root / "list.yaml", _without_power() + "power: [full]\n"))


def test_init_writes_the_power_section_with_comments(tmp_path: Path) -> None:
    target = tmp_path.resolve() / "config.yaml"
    assert main(["init", "--output", str(target)]) == 0
    section = target.read_text(encoding="utf-8").partition("\npower:\n")[2]
    assert yaml.safe_load(section) == {"on_battery": "flush_only", "respect_low_power_mode": True}
    comments = "\n".join(ln for ln in section.splitlines() if ln.lstrip().startswith("#"))
    assert all(word in comments for word in ("flush_only", "pause", "full", "Low Power Mode"))
    assert load_config(target).power == PowerConfig()


@pytest.mark.parametrize("on_battery", ["pause", "flush_only", "full"])
def test_power_settings_are_read(tmp_path: Path, on_battery: str) -> None:
    lines = f"  on_battery: {on_battery}\n  respect_low_power_mode: false\n"
    power = load_config(_power_cfg(tmp_path.resolve(), lines)).power
    assert (power.on_battery, power.respect_low_power_mode) == (on_battery, False)


@pytest.mark.parametrize("bad", ["on", "off", "null", "1", "[full]", "Full", '"full "', "stop"])
def test_invalid_on_battery_is_rejected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ConfigError, match=r"power\.on_battery must be one of"):
        load_config(_power_cfg(tmp_path.resolve(), f"  on_battery: {bad}\n"))


@pytest.mark.parametrize("bad", ['"true"', "1", "null"])
def test_invalid_respect_low_power_mode_is_rejected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ConfigError, match=r"power\.respect_low_power_mode must be a YAML bool"):
        load_config(_power_cfg(tmp_path.resolve(), f"  respect_low_power_mode: {bad}\n"))


# --------------------------------------------------------------------------- network policy


def _network_cfg(root: Path, on_expensive: str) -> Path:
    line = "  on_expensive: flush_only\n"
    starter = render_default_config()
    assert starter.count(line) == 1
    return _write_cfg(
        root / "network.yaml", starter.replace(line, f"  on_expensive: {on_expensive}\n")
    )


def test_network_section_is_optional_and_defaults_to_flush_only(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    settings = starter_settings()
    assert settings.pop("network") == {"on_expensive": "flush_only"}
    assert NetworkConfig() == NetworkConfig(on_expensive="flush_only")
    assert load_config(_write_cfg(root / "n.yaml", yaml.safe_dump(settings))).network == (
        NetworkConfig()
    )
    settings["network"] = ["full"]
    with pytest.raises(ConfigError, match="'network' must be a mapping"):
        load_config(_write_cfg(root / "list.yaml", yaml.safe_dump(settings)))


@pytest.mark.parametrize("on_expensive", ["pause", "flush_only", "full"])
def test_network_setting_is_read(tmp_path: Path, on_expensive: str) -> None:
    config = load_config(_network_cfg(tmp_path.resolve(), on_expensive))
    assert config.network.on_expensive == on_expensive


@pytest.mark.parametrize("bad", ["on", "off", "null", "1", "[full]", "Full", '"full "', "stop"])
def test_invalid_on_expensive_is_rejected(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ConfigError, match=r"network\.on_expensive must be one of"):
        load_config(_network_cfg(tmp_path.resolve(), bad))


# --------------------------------------------------------------------------- monitoring


def _monitoring_cfg(root: Path, section: object) -> Path:
    settings = {**starter_settings(), "monitoring": section}
    return _write_cfg(root / "monitoring.yaml", yaml.safe_dump(settings))


def test_monitoring_section_is_optional_and_disabled_by_default(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    settings = starter_settings()
    assert settings.pop("monitoring") == {"provider": "disabled"}
    assert MonitoringConfig() == MonitoringConfig(provider="disabled")
    omitted = load_config(_write_cfg(root / "none.yaml", yaml.safe_dump(settings)))
    assert omitted.monitoring == MonitoringConfig()
    assert load_config(_monitoring_cfg(root, {})).monitoring == MonitoringConfig()
    with pytest.raises(ConfigError, match="'monitoring' must be a mapping"):
        load_config(_monitoring_cfg(root, ["healthchecks"]))


@pytest.mark.parametrize("provider", ["disabled", "healthchecks", "uptime_kuma", "ntfy"])
def test_monitoring_provider_is_read(tmp_path: Path, provider: str) -> None:
    config = load_config(_monitoring_cfg(tmp_path.resolve(), {"provider": provider}))
    assert config.monitoring.provider == provider


@pytest.mark.parametrize(
    "bad", [False, True, None, 1, ["disabled"], "Disabled", "healthchecks ", "off", ""]
)
def test_invalid_monitoring_provider_lists_the_valid_values(tmp_path: Path, bad: object) -> None:
    with pytest.raises(
        ConfigError, match=r"monitoring\.provider .*'healthchecks', 'ntfy', 'uptime"
    ):
        load_config(_monitoring_cfg(tmp_path.resolve(), {"provider": bad}))


@pytest.mark.parametrize("key", ["url", "sync_url", "flush_url", "provider"])
def test_ping_url_in_the_config_is_refused_without_repeating_it(tmp_path: Path, key: str) -> None:
    section = {"provider": "healthchecks", key: "https://ping.example.invalid/fake-token"}
    with pytest.raises(ConfigError) as err:
        load_config(_monitoring_cfg(tmp_path.resolve(), section))
    assert "ping.example" not in str(err.value)
    assert "fake-token" not in str(err.value)
    if key != "provider":
        assert f"monitoring.{key}" in str(err.value)
        assert "secrets file" in str(err.value)
        assert "CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL" in str(err.value)
        assert "CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL" in str(err.value)


def test_other_unknown_monitoring_keys_are_ignored(tmp_path: Path) -> None:
    config = load_config(_monitoring_cfg(tmp_path.resolve(), {"interval": 5}))
    assert config.monitoring == MonitoringConfig()


@pytest.mark.parametrize(
    "text",
    [render_default_config(), render_profile_config("archive"), render_config(starter_settings())],
    ids=["init", "profile-init", "setup"],
)
def test_written_configs_document_the_disabled_monitoring_section(text: str) -> None:
    assert yaml.safe_load(text)["monitoring"] == {"provider": "disabled"}
    comments = "\n".join(ln for ln in text.splitlines() if ln.lstrip().startswith("#"))
    for word in (
        "healthchecks",
        "uptime_kuma",
        "ntfy",
        "secrets file",
        "CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL",
        "CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL",
    ):
        assert word in comments


# --------------------------------------------------------------------------- scan after transfer


def _scan_cfg(root: Path, **immich: object) -> Path:
    settings = starter_settings()
    settings["immich"].update(immich)
    return _write_cfg(root / "scan.yaml", yaml.safe_dump(settings))


def test_scan_after_transfer_is_off_by_default_and_can_be_turned_on(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    settings = starter_settings()
    assert settings["immich"].pop("scan_after_transfer") is False
    assert ImmichConfig().scan_after_transfer is False
    omitted = load_config(_write_cfg(root / "none.yaml", yaml.safe_dump(settings)))
    assert omitted.immich.scan_after_transfer is False
    assert load_config(_scan_cfg(root)).immich == omitted.immich
    assert load_config(_scan_cfg(root, scan_after_transfer=True)).immich.scan_after_transfer is True


@pytest.mark.parametrize("bad", [None, 0, 1, "true", "", [True], {"enabled": True}])
def test_scan_after_transfer_must_be_a_boolean(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ConfigError, match=r"immich\.scan_after_transfer must be a YAML boolean"):
        load_config(_scan_cfg(tmp_path.resolve(), scan_after_transfer=bad))


@pytest.mark.parametrize("mode", ["jsonl_queue", "disabled"])
def test_scan_after_transfer_needs_the_immich_api_mode(tmp_path: Path, mode: str) -> None:
    root = tmp_path.resolve()
    other = {"mode": mode, "queue_path": str(root / "queue.jsonl")}
    config = load_config(_scan_cfg(root, **other, scan_after_transfer=False))
    assert config.immich.scan_after_transfer is False
    with pytest.raises(ConfigError, match=r"immich\.scan_after_transfer.*immich_api"):
        load_config(_scan_cfg(root, **other, scan_after_transfer=True))


@pytest.mark.parametrize(
    "text",
    [render_default_config(), render_profile_config("archive"), render_config(starter_settings())],
    ids=["init", "profile-init", "setup"],
)
def test_written_configs_turn_scanning_off_and_say_where_the_key_belongs(text: str) -> None:
    assert yaml.safe_load(text)["immich"]["scan_after_transfer"] is False
    comments = "\n".join(ln for ln in text.splitlines() if ln.lstrip().startswith("#"))
    for words in ("CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY", "secrets file"):
        assert words in comments
    assert "no effect yet" not in comments


# --------------------------------------------------------------------------- write-back default


def _library_cfg(root: Path, library: Path, writeback: str | None = None) -> Path:
    line = "" if writeback is None else f"  writeback_enabled: {writeback}\n"
    return _write_cfg(
        root / "archive.yaml",
        f'state_dir: "{root / "state"}"\n'
        f'spool:\n  dir: "{root / "spool"}"\n'
        'nas:\n  host: "nas.example.invalid"\n  user: "photos-sync"\n'
        '  remote_path: "/volume1/photos"\n'
        f'immich:\n  mode: "jsonl_queue"\n  queue_path: "{root / "queue.jsonl"}"\n'
        f'photos:\n  library_path: "{library}"\n{line}',
    )


def _libraries(root: Path) -> tuple[Path, Path]:
    archive, system = root / "Archive.photoslibrary", root / "System.photoslibrary"
    archive.mkdir()
    system.mkdir()
    return archive, system


def test_writeback_defaults_off_for_confirmed_secondary_library(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    with patch(DETECT, return_value=system):
        photos = load_config(_library_cfg(root, archive)).photos
    assert photos.writeback_enabled is False
    assert "not the System Photo Library" in photos.writeback_disabled_reason


def test_writeback_stays_on_for_system_library_even_through_symlink(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _, system = _libraries(root)
    alias = root / "Alias.photoslibrary"
    alias.symlink_to(system, target_is_directory=True)
    with patch(DETECT, return_value=alias):
        photos = load_config(_library_cfg(root, system)).photos
    assert photos.writeback_enabled is True
    assert photos.writeback_disabled_reason == ""


@pytest.mark.parametrize("case", ["undetected", "system_missing", "configured_missing", "denied"])
def test_writeback_stays_on_when_system_library_is_undetermined(tmp_path: Path, case: str) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    if case == "system_missing":
        system.rmdir()
    if case == "configured_missing":
        archive.rmdir()
    detected = None if case == "undetected" else system
    error = PermissionError("preferences not readable") if case == "denied" else None
    with patch(DETECT, return_value=detected, side_effect=error):
        photos = load_config(_library_cfg(root, archive)).photos
    assert photos.writeback_enabled is True
    assert photos.writeback_disabled_reason == ""


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False)])
def test_explicit_writeback_value_is_kept_without_detection(
    tmp_path: Path, raw: str, expected: bool
) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    with patch(DETECT, return_value=system) as detect:
        photos = load_config(_library_cfg(root, archive, raw)).photos
    assert photos.writeback_enabled is expected
    assert photos.writeback_disabled_reason == ""
    detect.assert_not_called()


def test_null_writeback_is_treated_as_unset(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    with patch(DETECT, return_value=system):
        photos = load_config(_library_cfg(root, archive, "null")).photos
    assert photos.writeback_enabled is False
    assert "not the System Photo Library" in photos.writeback_disabled_reason


def test_starter_config_explains_writeback_default_in_a_comment() -> None:
    assert "writeback_enabled" not in starter_settings()["photos"]
    comments = [ln for ln in render_default_config().splitlines() if ln.lstrip().startswith("#")]
    assert any("writeback_enabled" in ln for ln in comments)


def _run_sync(cfg_file: Path, system: Path) -> tuple[int, MagicMock, list[str]]:
    """Run `cas sync` with export and transfer mocked; return rc, transfer mock, osascript calls."""
    with (
        patch(DETECT, return_value=system),
        patch("cloudalbumsync.canary.detect_system_photo_library", return_value=system),
        patch("cloudalbumsync.cli.check_osxphotos_cli"),
        patch(
            "cloudalbumsync.cli.verify_photos_library_schema",
            return_value={"library_uuid": "LIB", "asset_count": 1},
        ),
        patch("cloudalbumsync.cli.refresh_photos_snapshot", return_value=({}, False, False)),
        patch("cloudalbumsync.cli.run_spool_export", return_value=SpoolRunResult(status="ok")),
        patch(
            "cloudalbumsync.cli.run_transfer", return_value=TransferRunResult(status="ok")
        ) as transfer,
        patch("cloudalbumsync.cli.send_notification"),
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.resolve_trusted_binary", return_value="/usr/bin/osascript"),
        patch("cloudalbumsync.canary.subprocess.run") as run,
    ):
        rc = main(["--config", str(cfg_file), "sync"])
    # The run lock also starts `sysctl` and `ps` on macOS, so look only for osascript.
    return rc, transfer, [str(c) for c in run.call_args_list if "osascript" in str(c)]


def test_sync_of_secondary_library_reports_bridge_disabled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    rc, transfer, osascript_calls = _run_sync(_library_cfg(root, archive), system)
    out = capsys.readouterr().out
    assert rc == 0
    assert '"spool"' in out
    transfer.assert_called_once()
    bridge = json.loads(out[out.index('{\n  "bridge"') :])["bridge"]
    assert bridge["status"] == "disabled"
    assert osascript_calls == []


def test_sync_with_explicit_writeback_still_refuses_secondary_library(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    cfg_file = _library_cfg(root, archive, "true")
    rc, transfer, osascript_calls = _run_sync(cfg_file, system)
    assert rc == 1
    transfer.assert_called_once()
    assert "refusing write-back" in capsys.readouterr().err
    assert osascript_calls == []

    cfg = load_config(cfg_file)
    with (
        patch("cloudalbumsync.canary.detect_system_photo_library", return_value=system),
        pytest.raises(SystemLibraryMismatchError),
    ):
        _run_bridge_phase(cfg)


def test_status_and_doctor_explain_why_writeback_is_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    archive, system = _libraries(root)
    cfg_file = _library_cfg(root, archive)
    reason = "write-back off: library is not the System Photo Library"
    with (
        patch(DETECT, return_value=system),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.68.0"),
    ):
        assert main(["--config", str(cfg_file), "status"]) == 0
        status_lines = capsys.readouterr().out.splitlines()
        assert main(["--config", str(cfg_file), "doctor", "--redact"]) == 0
        report = json.loads(capsys.readouterr().out)
    bridge_line = next(ln for ln in status_lines if "bridge:" in ln)
    assert bridge_line.startswith("  [OK]")
    assert reason in bridge_line
    assert [layer["layer"] for layer in report["layers"]] == [
        "spool",
        "transfer",
        "bridge",
        "freshness",
    ]
    bridge = report["layers"][2]
    assert bridge["status"] == "ok"
    assert reason in bridge["summary"]


@pytest.mark.parametrize("explicit", [None, "true", "false"])
def test_status_gives_no_library_reason_without_automatic_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], explicit: str | None
) -> None:
    root = tmp_path.resolve()
    archive, _ = _libraries(root)
    with patch(DETECT, return_value=None):
        assert main(["--config", str(_library_cfg(root, archive, explicit)), "status"]) == 0
    assert "write-back off" not in capsys.readouterr().out


def test_non_dict_plist_and_detect_runtime_error_keep_writeback_enabled(tmp_path: Path) -> None:
    import plistlib

    from cloudalbumsync.canary import detect_system_photo_library

    root = tmp_path.resolve()
    archive, _ = _libraries(root)
    prefs = root / "Library" / "Preferences" / "com.apple.photolibraryd.plist"
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps(["not", "a", "dict"]))
    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.Path.home", return_value=root),
    ):
        assert detect_system_photo_library() is None
    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.Path.home", side_effect=RuntimeError("no home")),
    ):
        assert detect_system_photo_library() is None
    with patch(DETECT, side_effect=RuntimeError("boom")):
        photos = load_config(_library_cfg(root, archive)).photos
    assert photos.writeback_enabled is True
    assert photos.writeback_disabled_reason == ""


def test_immich_page_size_is_an_integer_from_1_to_1000(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    starter = render_default_config()
    line = "  page_size: 1000\n"
    assert starter.count(line) == 1
    assert load_config(_write_cfg(root / "a.yaml", starter)).immich.page_size == 1000
    omitted = starter.replace(line, "")
    assert load_config(_write_cfg(root / "b.yaml", omitted)).immich.page_size == 1000
    for good in (1, 250):
        body = starter.replace(line, f"  page_size: {good}\n")
        assert load_config(_write_cfg(root / "c.yaml", body)).immich.page_size == good
    for bad in ("0", "-1", "1001", "true", "null", "10.5", '"500"', "[]"):
        body = starter.replace(line, f"  page_size: {bad}\n")
        with pytest.raises(ConfigError, match=r"immich\.page_size"):
            load_config(_write_cfg(root / "d.yaml", body))


# --------------------------------------------------------------------------- forward mirror


def _mirror_cfg(root: Path, section: object, managed: list[str] | None = None) -> Path:
    settings: dict[str, Any] = starter_settings() | {"forward_mirror": section}
    if managed is not None:
        settings["photos"]["managed_album_prefixes"] = managed
    return _write_cfg(root / "mirror.yaml", yaml.safe_dump(settings, allow_unicode=True))


def test_absent_forward_mirror_is_none_even_with_a_managed_photos_prefix(tmp_path: Path) -> None:
    settings = starter_settings()
    settings["photos"]["managed_album_prefixes"] = ["Photos/", "Immich/"]
    cfg = load_config(_write_cfg(tmp_path.resolve() / "c.yaml", yaml.safe_dump(settings)))
    assert cfg.forward_mirror is None
    assert cfg.photos.managed_album_prefixes == ("Photos/", "Immich/")


def test_forward_mirror_prefix_defaults_to_photos_and_can_be_set(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    assert load_config(_mirror_cfg(root, {})).forward_mirror == ForwardMirrorConfig("Photos/")
    custom = load_config(_mirror_cfg(root, {"album_prefix": "Mac/Albums/"}))
    assert custom.forward_mirror == ForwardMirrorConfig("Mac/Albums/")


@pytest.mark.parametrize("bad", ["", "Photos", "Photos/ ", None, 5, True, ["Photos/"]])
def test_invalid_forward_prefix_is_rejected(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ConfigError, match=r"forward_mirror\.album_prefix must be"):
        load_config(_mirror_cfg(tmp_path.resolve(), {"album_prefix": bad}))


@pytest.mark.parametrize("section", [None, "Photos/", ["Photos/"]])
def test_forward_mirror_must_be_a_mapping(tmp_path: Path, section: object) -> None:
    with pytest.raises(ConfigError, match="'forward_mirror' must be a mapping"):
        load_config(_mirror_cfg(tmp_path.resolve(), section))


@pytest.mark.parametrize("key", ["album_prefixes", "Album_Prefix", 7])
def test_unknown_forward_mirror_key_is_rejected(tmp_path: Path, key: object) -> None:
    section = {"album_prefix": "Photos/", key: "x"}
    with pytest.raises(ConfigError, match=f"Unknown .*forward_mirror.*{key}"):
        load_config(_mirror_cfg(tmp_path.resolve(), section))


NFC_PREFIX = unicodedata.normalize("NFC", "Fotoalbén/")
NFD_PREFIX = unicodedata.normalize("NFD", NFC_PREFIX)


@pytest.mark.parametrize(
    ("forward", "managed"),
    [
        ("Photos/", "Photos/"),
        ("Photos/", "Photos/Immich/"),
        ("Photos/Mac/", "Photos/"),
        ("Photos/", "Pho"),
        ("Photos/", "PHOTOS/"),
        ("photos/mac/", "Photos/"),
        ("Straße/", "STRASSE/"),
        (NFC_PREFIX, NFD_PREFIX),
        (NFD_PREFIX, NFC_PREFIX.upper() + "Immich/"),
    ],
)
def test_overlapping_prefixes_are_rejected(tmp_path: Path, forward: str, managed: str) -> None:
    path = _mirror_cfg(tmp_path.resolve(), {"album_prefix": forward}, ["Immich/", managed])
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "forward_mirror.album_prefix" in str(excinfo.value)
    assert "photos.managed_album_prefixes" in str(excinfo.value)


def test_default_forward_prefix_is_checked_for_overlap_too(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"photos\.managed_album_prefixes"):
        load_config(_mirror_cfg(tmp_path.resolve(), {}, ["Photos/"]))


@pytest.mark.parametrize("managed", [[], ["Immich/"], ["Photos-Immich/", "Photo/"]])
def test_separate_prefixes_are_accepted(tmp_path: Path, managed: list[str]) -> None:
    cfg = load_config(_mirror_cfg(tmp_path.resolve(), {}, managed))
    assert cfg.forward_mirror == ForwardMirrorConfig()
    assert cfg.photos.managed_album_prefixes == tuple(managed)


@pytest.mark.parametrize("starter", [render_default_config(), render_profile_config("archive")])
def test_starter_config_shows_forward_mirror_only_as_a_comment(
    tmp_path: Path, starter: str
) -> None:
    assert "forward_mirror" not in yaml.safe_load(starter)
    commented = '# forward_mirror:\n#   album_prefix: "Photos/"\n'
    assert starter.count(commented) == 1
    enabled = starter.replace(commented, 'forward_mirror:\n  album_prefix: "Photos/"\n')
    cfg = load_config(_write_cfg(tmp_path.resolve() / "on.yaml", enabled))
    assert cfg.forward_mirror == ForwardMirrorConfig()
