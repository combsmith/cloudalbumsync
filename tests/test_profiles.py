"""Named profiles: `cas --profile <name>` with separate config, state, spool and API key."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from cloudalbumsync import cli, config, credentials, profiles
from cloudalbumsync.cli import main
from cloudalbumsync.config import (
    load_config,
    render_default_config,
    render_profile_config,
    validate_settings,
)
from cloudalbumsync.credentials import ENV_API_KEY, resolve_immich_api_key
from cloudalbumsync.exceptions import (
    CanaryFailedError,
    CloudAlbumSyncError,
    ConfigError,
    CredentialError,
)
from cloudalbumsync.health import run_doctor
from cloudalbumsync.lock import RunLock
from cloudalbumsync.models import AppConfig
from cloudalbumsync.profiles import (
    IsolationReport,
    ProfileEntry,
    check_isolation,
    list_profiles,
    profile_config_path,
    profile_from_config_path,
    validate_profile_name,
)

INVALID_NAMES = ["", "../x", "a b", "A", "x;y", "-a", "a_b", "a/b", "a.b", "a\n", "é", "a" * 33]


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every home-directory constant at a temporary folder."""
    root = tmp_path.resolve() / "home"
    root.mkdir()
    conf = root / ".config" / "cloudalbumsync"
    library = root / "Library"
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setattr(profiles, "CONFIG_DIR", conf)
    monkeypatch.setattr(profiles, "PROFILES_DIR", conf / "profiles")
    monkeypatch.setattr(
        profiles,
        "PROFILES_STATE_ROOT",
        library / "Application Support" / "CloudAlbumSync-profiles",
    )
    monkeypatch.setattr(
        profiles, "PROFILES_CACHE_ROOT", library / "Caches" / "CloudAlbumSync-profiles"
    )
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", conf / "config.yaml")
    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", conf / "config.yaml")
    monkeypatch.setattr(config, "DEFAULT_SECRETS_PATH", conf / "secrets.env")
    monkeypatch.setattr(
        config, "DEFAULT_STATE_DIR", library / "Application Support" / "CloudAlbumSync"
    )
    monkeypatch.setattr(
        config, "DEFAULT_SPOOL_DIR", library / "Caches" / "CloudAlbumSync" / "spool"
    )
    return root


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _profile(name: str) -> AppConfig:
    _write(profile_config_path(name), render_profile_config(name))
    return load_config(profile=name)


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


# --------------------------------------------------------------------------- names (AC 2)


@pytest.mark.parametrize("name", ["archive", "a", "0", "a-b-2", "a" * 32])
def test_valid_profile_names(name: str) -> None:
    assert validate_profile_name(name) == name


@pytest.mark.parametrize("name", [*INVALID_NAMES, "default"])
@pytest.mark.parametrize("command", [["status"], ["init"], ["setup"], ["launchd", "install"]])
def test_invalid_name_fails_before_any_file_access(
    name: str, command: list[str], home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with patch("cloudalbumsync.cli.load_config") as load:
        assert main([f"--profile={name}", *command]) == 1
    load.assert_not_called()
    assert "profile name" in capsys.readouterr().err
    assert _tree(home) == []


# --------------------------------------------------------------------------- loading (AC 1, 3, 6)


def test_defaults_of_a_named_profile(home: Path) -> None:
    cfg = _profile("archive")
    library = home / "Library"
    assert cfg.profile == "archive"
    assert cfg.config_path == home / ".config/cloudalbumsync/profiles/archive.yaml"
    assert cfg.state_dir == library / "Application Support/CloudAlbumSync-profiles/archive"
    assert cfg.spool.dir == library / "Caches/CloudAlbumSync-profiles/archive/spool"
    assert cfg.secrets_file == home / ".config/cloudalbumsync/secrets.archive.env"
    assert cfg.immich.keychain_account == "immich-archive"


def test_values_in_the_profile_file_are_used_as_written(home: Path) -> None:
    raw = yaml.safe_load(render_profile_config("archive"))
    raw["state_dir"] = str(home / "s")
    raw["secrets_file"] = str(home / "shared.env")
    raw["spool"]["dir"] = str(home / "sp")
    raw["immich"]["keychain_account"] = "immich"
    _write(profile_config_path("archive"), yaml.safe_dump(raw))
    cfg = load_config(profile="archive")
    assert (cfg.state_dir, cfg.spool.dir) == (home / "s", home / "sp")
    assert cfg.secrets_file == home / "shared.env"
    assert cfg.immich.keychain_account == "immich"


def test_config_path_in_profiles_folder_equals_profile() -> None:
    cfg = _profile("archive")
    assert load_config(profile_config_path("archive")) == cfg
    settings = yaml.safe_load(render_profile_config("archive"))
    settings["nas"]["host"] = "nas.test"
    settings["immich"]["url"] = "https://immich.test"
    checked = validate_settings(settings, profile_config_path("archive"))
    assert (checked.profile, checked.state_dir) == ("archive", cfg.state_dir)


def test_config_path_through_a_symlinked_folder_equals_profile(home: Path) -> None:
    cfg = _profile("archive")
    link = home / "link"
    link.symlink_to(profiles.PROFILES_DIR, target_is_directory=True)
    assert load_config(link / "archive.yaml") == cfg


def test_differently_cased_folder_is_still_the_profiles_folder() -> None:
    """On case-insensitive APFS another spelling must not fall back to the default's files."""
    alias = profiles.PROFILES_DIR.parent / "Profiles" / "archive.yaml"
    assert profile_from_config_path(alias) == "archive"


@pytest.mark.parametrize(
    "filename", ["Archive.yaml", "archive.yml", "archive.YAML", "default.yaml"]
)
def test_badly_named_file_in_profiles_folder_is_refused(filename: str) -> None:
    path = _write(profiles.PROFILES_DIR / filename, render_default_config())
    with pytest.raises(ConfigError, match="profile"):
        load_config(path)


def test_profile_file_needs_private_mode_and_no_symlink(home: Path) -> None:
    path = _write(profile_config_path("archive"), render_profile_config("archive"), mode=0o640)
    with pytest.raises(CloudAlbumSyncError, match="non-private"):
        load_config(profile="archive")
    path.unlink()
    path.symlink_to(_write(home / "real.yaml", render_profile_config("archive")))
    with pytest.raises(CloudAlbumSyncError, match="symlink"):
        load_config(profile="archive")


def test_missing_profile_points_to_profile_init() -> None:
    with pytest.raises(ConfigError, match="cas --profile archive init"):
        load_config(profile="archive")
    with pytest.raises(ConfigError, match="'cas init'"):
        load_config()


def test_profile_and_config_cannot_be_combined(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--profile", "archive", "--config", "x.yaml", "status"])
    assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err
    with pytest.raises(ConfigError, match="cannot be combined"):
        load_config(Path("x.yaml"), profile="archive")


def test_cli_command_uses_the_profile_state_dir(home: Path) -> None:
    cfg = _profile("archive")
    assert main(["--profile", "archive", "pause"]) == 0
    assert (cfg.state_dir / "pause_state.json").exists()
    assert not config.DEFAULT_STATE_DIR.exists()


# --------------------------------------------------------------------------- API key (AC 4, 8)


def test_named_profile_never_uses_the_environment_key(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_API_KEY, "env-value")
    secrets = home / "secrets.archive.env"
    with pytest.raises(CredentialError) as exc:
        resolve_immich_api_key(secrets_file=secrets, use_keyring=False, profile="archive")
    assert str(secrets) in str(exc.value)
    assert "env-value" not in str(exc.value)
    with pytest.raises(CredentialError, match="secrets_file"):
        resolve_immich_api_key(use_keyring=False, profile="archive")

    _write(secrets, f"{ENV_API_KEY}=own-value\n")
    assert resolve_immich_api_key(secrets_file=secrets, profile="archive") == "own-value"
    assert resolve_immich_api_key(secrets_file=secrets) == "env-value"


def test_named_profile_without_any_key_returns_none(home: Path) -> None:
    assert (
        resolve_immich_api_key(secrets_file=home / "none.env", use_keyring=False, profile="archive")
        is None
    )


def test_named_profile_lookup_order(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Secrets file, then helper, then Keychain, then keyring."""
    monkeypatch.setenv(ENV_API_KEY, "env-value")
    secrets = _write(home / "s.env", f"{ENV_API_KEY}=from-file\n")
    calls: list[str] = []

    def keychain(service: str, account: str, **_: object) -> str | None:
        calls.append(account)
        return "from-keychain" if len(calls) == 1 else None

    monkeypatch.setattr(credentials, "_run_credential_helper", lambda _cmd: "from-helper")
    monkeypatch.setattr(credentials, "_read_macos_keychain", keychain)
    monkeypatch.setattr(credentials, "_read_keyring", lambda _svc, account: f"ring-{account}")

    def resolve(secrets_file: Path | None, helper: str) -> str | None:
        return resolve_immich_api_key(
            secrets_file=secrets_file,
            credential_helper=helper,
            keychain_account="immich-archive",
            profile="archive",
        )

    assert resolve(secrets, "helper") == "from-file"
    assert resolve(None, "helper") == "from-helper"
    assert calls == []
    assert resolve(None, "") == "from-keychain"
    assert resolve(None, "") == "ring-immich-archive"
    assert calls == ["immich-archive"] * 2


def test_named_profile_with_blank_account_skips_the_keychain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`security -a ""` could match another profile's item."""
    monkeypatch.setattr(
        credentials, "_read_macos_keychain", lambda *_a, **_k: pytest.fail("Keychain was read")
    )
    assert resolve_immich_api_key(keychain_account="", profile="archive") is None


@pytest.mark.parametrize("profile", [None, "archive"])
def test_locked_keychain_error_names_the_right_secrets_file(
    profile: str | None, home: Path
) -> None:
    secrets = home / "secrets.archive.env"
    expected = "~/.config/cloudalbumsync/secrets.env" if profile is None else str(secrets)
    locked = subprocess.CompletedProcess([], credentials.ERR_SEC_INTERACTION_NOT_ALLOWED, "", "")
    for outcome in ({"return_value": locked}, {"side_effect": subprocess.TimeoutExpired("s", 5)}):
        with (
            patch("cloudalbumsync.credentials.sys.platform", "darwin"),
            patch(
                "cloudalbumsync.credentials.resolve_trusted_binary",
                return_value="/usr/bin/security",
            ),
            patch("cloudalbumsync.credentials.subprocess.run", **outcome),
            pytest.raises(CredentialError) as exc,
        ):
            resolve_immich_api_key(secrets_file=secrets, profile=profile)
        assert expected in str(exc.value)


def test_bridge_refuses_the_environment_key_for_a_named_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_API_KEY, "env-value")
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    cfg = _profile("archive")
    with pytest.raises(CredentialError, match=r"secrets\.archive\.env.*immich-archive"):
        cli._fetch_bridge_records(cfg)


# --------------------------------------------------------------------------- init (AC 5)


def test_init_writes_a_private_profile_starter(home: Path) -> None:
    assert main(["--profile", "archive", "init"]) == 0
    path = profile_config_path("archive")
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700
    text = path.read_text(encoding="utf-8")
    raw, default = yaml.safe_load(text), yaml.safe_load(render_default_config())
    del default["state_dir"], default["secrets_file"]
    del default["spool"]["dir"], default["immich"]["keychain_account"]
    default["nas"]["remote_path"] = "/volume1/photos/archive"
    assert raw == default
    assert "secrets.archive.env" in text
    assert load_config(profile="archive").state_dir.name == "archive"
    assert not config.DEFAULT_CONFIG_PATH.exists()


def test_init_rejects_output_with_profile(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--profile", "archive", "init", "--output", str(home / "x.yaml")]) == 1
    assert "--output" in capsys.readouterr().err
    assert _tree(home) == []


@pytest.mark.parametrize("flag", ["--config", "--output"])
def test_init_for_a_profiles_folder_path_writes_the_profile_starter(flag: str) -> None:
    path = str(profile_config_path("archive"))
    argv = ["--config", path, "init"] if flag == "--config" else ["init", "--output", path]
    assert main(argv) == 0
    assert Path(path).read_text(encoding="utf-8") == render_profile_config("archive")
    assert not config.DEFAULT_CONFIG_PATH.exists()


def test_init_without_profile_is_unchanged() -> None:
    assert main(["init"]) == 0
    assert config.DEFAULT_CONFIG_PATH.read_text(encoding="utf-8") == render_default_config()
    assert not profiles.PROFILES_DIR.exists()


# --------------------------------------------------------------------------- refusals (AC 5, 7)


def _selectors() -> list[list[str]]:
    return [["--profile", "archive"], ["--config", str(profile_config_path("archive"))]]


@pytest.mark.parametrize("extra", [[], ["--answers", "answers.yaml"]])
def test_setup_refuses_a_named_profile(
    extra: list[str], home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for selector in _selectors():
        with patch("cloudalbumsync.cli.run_setup") as run:
            assert main([*selector, "setup", *extra]) == 1
        run.assert_not_called()
        assert "cas --profile archive init" in capsys.readouterr().err
    assert _tree(home) == []


@pytest.mark.parametrize("action", ["render", "install", "uninstall", "status"])
def test_launchd_refuses_a_named_profile(
    action: str, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _profile("archive")
    before = _tree(home)
    for selector in _selectors():
        with (
            patch("cloudalbumsync.cli.render_launchd_plists") as render,
            patch("cloudalbumsync.cli.install_and_record_identity") as install,
            patch("cloudalbumsync.cli.uninstall_launchd_agents") as uninstall,
            patch("cloudalbumsync.cli.launchd_status") as status,
        ):
            assert main([*selector, "launchd", action]) == 1
        for mock in (render, install, uninstall, status):
            mock.assert_not_called()
        assert "not supported for named profiles" in capsys.readouterr().err
    assert _tree(home) == before


# --------------------------------------------------------------------------- default (AC 8), AC 9


def test_default_config_keeps_its_paths(home: Path) -> None:
    raw = yaml.safe_load(render_default_config())
    del raw["state_dir"], raw["secrets_file"], raw["spool"]["dir"]
    del raw["immich"]["keychain_account"]
    _write(config.DEFAULT_CONFIG_PATH, yaml.safe_dump(raw))
    _write(home / "elsewhere" / "archive.yaml", yaml.safe_dump(raw))
    for cfg in (load_config(), load_config(home / "elsewhere" / "archive.yaml")):
        assert cfg.profile is None
        assert cfg.state_dir == config.DEFAULT_STATE_DIR
        assert cfg.spool.dir == config.DEFAULT_SPOOL_DIR
        assert cfg.secrets_file == config.DEFAULT_SECRETS_PATH
        assert cfg.immich.keychain_account == "immich"


def test_two_default_profiles_are_disjoint_and_lock_independently() -> None:
    _write(config.DEFAULT_CONFIG_PATH, render_default_config())
    first, second = _profile("archive"), _profile("archive-2")
    configs = [load_config(), first, second]
    paths = [p for cfg in configs for p in (cfg.state_dir, cfg.spool.dir)]
    for i, a in enumerate(paths):
        for b in paths[i + 1 :]:
            assert not config._paths_overlap(a, b), (a, b)
    with RunLock(first.state_dir) as one, RunLock(second.state_dir) as two:
        assert one.lock_path != two.lock_path
        assert one.lock_path.is_dir()
        assert two.lock_path.is_dir()


# --------------------------------------------------------------------------- listing


def test_list_profiles_returns_default_then_sorted_valid_names() -> None:
    default = ProfileEntry(name=None, config_path=profiles.CONFIG_DIR / "config.yaml")
    assert list_profiles() == (default,)
    for filename in ("b.yaml", "a.yaml", "Bad.yaml", "default.yaml", "a.yaml.bak", ".hidden"):
        _write(profiles.PROFILES_DIR / filename, "")
    assert list_profiles() == (
        default,
        ProfileEntry(name="a", config_path=profile_config_path("a")),
        ProfileEntry(name="b", config_path=profile_config_path("b")),
    )


def test_symlinked_profiles_dir_and_symlink_loop_are_handled_safely(home: Path) -> None:
    elsewhere = home / "elsewhere"
    elsewhere.mkdir()
    profiles.PROFILES_DIR.parent.mkdir(parents=True, exist_ok=True)
    profiles.PROFILES_DIR.symlink_to(elsewhere, target_is_directory=True)
    assert main(["--profile", "archive", "init"]) == 1
    assert list(elsewhere.iterdir()) == []
    with pytest.raises(CloudAlbumSyncError, match="symlink"):
        list_profiles()

    loop = home / "loop"
    loop.symlink_to(loop)
    assert profile_from_config_path(loop / "archive.yaml") is None


# --------------------------------------------------------------------------- isolation (#65)

LOCAL_SETTINGS = ("state_dir", "spool.dir", "photos.library_path")
WRITING_COMMANDS = [
    ["sync"],
    ["sync", "--dry-run"],
    ["export"],
    ["transfer"],
    ["flush"],
    ["bridge"],
    ["launchd", "install"],
]


def _isolated(name: str | None, home: Path, **changes: Any) -> Path:
    """Write a config that shares nothing with the others, apart from `changes`."""
    label = name or "main"
    raw = yaml.safe_load(render_profile_config("archive"))
    values: dict[str, Any] = {
        "state_dir": str(home / label / "state"),
        "spool.dir": str(home / label / "spool"),
        "photos.library_path": str(home / label / "lib.photoslibrary"),
        "nas.host": "nas.example.invalid",
        "nas.remote_path": f"/volume1/{label}",
        **changes,
    }
    for key, value in values.items():
        section, _, field = key.rpartition(".")
        (raw[section] if section else raw)[field] = value
    path = config.DEFAULT_CONFIG_PATH if name is None else profile_config_path(name)
    return _write(path, yaml.safe_dump(raw))


def _check(profile: str | None = "archive") -> IsolationReport:
    return check_isolation(load_config(profile=profile), load_config)


def _pairs(report: IsolationReport) -> list[tuple[str, str]]:
    return [(c.setting, c.other_setting) for c in report.conflicts]


def test_disjoint_profiles_have_no_conflicts(home: Path) -> None:
    _isolated(None, home)
    _isolated("archive", home)
    _isolated("archive-2", home)
    for name in (None, "archive", "archive-2"):
        assert _check(name) == IsolationReport(applies=True)


@pytest.mark.parametrize("other_setting", LOCAL_SETTINGS)
@pytest.mark.parametrize("setting", LOCAL_SETTINGS)
@pytest.mark.parametrize(
    ("mine", "theirs"),
    [
        ("shared", "shared"),
        ("shared/inner", "shared"),
        ("shared", "shared/inner"),
        ("shared/", "shared"),
        ("SHARED/Inner", "shared"),
        ("caf\u00e9", "cafe\u0301"),
    ],
    ids=["equal", "inside", "contains", "trailing-slash", "letter-case", "unicode-form"],
)
def test_every_pair_of_local_settings_is_compared(
    setting: str, other_setting: str, mine: str, theirs: str, home: Path
) -> None:
    _isolated("archive", home, **{setting: f"{home}/{mine}"})
    _isolated("archive-2", home, **{other_setting: f"{home}/{theirs}"})
    report = _check()
    assert _pairs(report) == [(setting, other_setting)]
    message = report.conflicts[0].message
    for part in ("'archive'", "'archive-2'", setting, other_setting):
        assert part in message
    assert str(home) not in message


def test_similar_folder_names_do_not_overlap(home: Path) -> None:
    _isolated("archive", home, **{"state_dir": str(home / "shared"), "nas.remote_path": "/v/a"})
    _isolated("archive-2", home, **{"state_dir": str(home / "shared2"), "nas.remote_path": "/v/ab"})
    assert _check().conflicts == ()


def test_symlinked_folder_overlaps_its_target(home: Path) -> None:
    (home / "real").mkdir()
    (home / "link").symlink_to(home / "real", target_is_directory=True)
    _isolated("archive", home, **{"spool.dir": str(home / "link" / "spool")})
    _isolated("archive-2", home, **{"state_dir": str(home / "real")})
    assert _pairs(_check()) == [("spool.dir", "state_dir")]


def test_default_config_counts_as_a_profile(home: Path) -> None:
    shared = {"photos.library_path": str(home / "lib")}
    path = _isolated(None, home, **shared)
    _isolated("archive", home, **shared)
    pair = [("photos.library_path", "photos.library_path")]
    assert _pairs(_check()) == pair
    assert _pairs(_check(None)) == pair
    assert _pairs(check_isolation(load_config(path), load_config)) == pair
    assert "default configuration" in _check().conflicts[0].message


@pytest.mark.parametrize(
    ("mine", "theirs"),
    [
        ("/v/a", "/v/a"),
        ("/v/a/b", "/v/a"),
        ("/v/a", "/v/a/b"),
        ("/v/a/", "/v/a"),
        ("//v/a", "/v/a"),
        ("/V/A", "/v/a"),
    ],
)
def test_nas_paths_overlap_on_the_same_host(mine: str, theirs: str, home: Path) -> None:
    _isolated("archive", home, **{"nas.remote_path": mine, "nas.host": "NAS.example.invalid"})
    _isolated("archive-2", home, **{"nas.remote_path": theirs, "nas.user": "someone-else"})
    assert _pairs(_check()) == [("nas.remote_path", "nas.remote_path")]


@pytest.mark.parametrize("change", [{"nas.host": "other.example.invalid"}, {"nas.port": 2222}])
def test_same_nas_path_on_another_host_or_port_is_allowed(
    change: dict[str, Any], home: Path
) -> None:
    _isolated("archive", home, **{"nas.remote_path": "/v/a"})
    _isolated("archive-2", home, **{"nas.remote_path": "/v/a", **change})
    assert _check() == IsolationReport(applies=True)


def test_all_conflicts_are_listed(home: Path) -> None:
    shared = {"state_dir": str(home / "s"), "nas.remote_path": "/v/a"}
    for name in (None, "archive", "archive-2"):
        _isolated(name, home, **shared)
    found = [(c.other, c.setting) for c in _check().conflicts]
    assert found == [
        (None, "state_dir"),
        (None, "nas.remote_path"),
        ("archive-2", "state_dir"),
        ("archive-2", "nas.remote_path"),
    ]


def test_nothing_is_checked_without_named_profiles_or_outside_the_folder(home: Path) -> None:
    default = _isolated(None, home)
    assert _check(None) == IsolationReport(applies=False)
    _isolated("archive", home, **{"state_dir": str(home / "main" / "state")})
    outside = _write(home / "elsewhere" / "config.yaml", default.read_text(encoding="utf-8"))
    assert check_isolation(load_config(outside), load_config) == IsolationReport(applies=False)
    assert _check(None).conflicts != ()


def test_named_profile_without_a_default_config_has_nothing_to_compare(home: Path) -> None:
    _isolated("archive", home)
    assert _check() == IsolationReport(applies=False)


@pytest.mark.parametrize("problem", ["yaml", "encoding", "mode", "value"])
def test_unloadable_profile_is_reported_and_the_rest_is_checked(problem: str, home: Path) -> None:
    _isolated("archive", home, **{"state_dir": str(home / "s")})
    _isolated("broken", home, **({"nas.port": "x"} if problem == "value" else {}))
    _isolated("other", home, **{"state_dir": str(home / "s")})
    broken = profile_config_path("broken")
    if problem == "yaml":
        broken.write_text("a: [", encoding="utf-8")
    elif problem == "encoding":
        broken.write_bytes(b"\xff\xfe\xff")
    elif problem == "mode":
        broken.chmod(0o640)
    report = _check()
    assert report.unchecked == ("profile 'broken'",)
    assert [c.other for c in report.conflicts] == ["other"]


def test_unreadable_profiles_folder_is_reported(home: Path) -> None:
    _isolated(None, home)
    (home / "elsewhere").mkdir()
    profiles.PROFILES_DIR.symlink_to(home / "elsewhere", target_is_directory=True)
    report = _check(None)
    assert report.conflicts == ()
    assert report.unchecked == ("the profiles folder",)
    with patch("cloudalbumsync.profiles.list_profiles", side_effect=RuntimeError("symlink loop")):
        assert _check(None).unchecked == ("the profiles folder",)


@pytest.mark.parametrize("command", WRITING_COMMANDS)
def test_writing_commands_stop_before_any_work(
    command: list[str], home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _isolated(None, home, **{"spool.dir": str(home / "shared")})
    _isolated("archive", home, **{"state_dir": str(home / "shared" / "state")})
    before = _tree(home)
    selectors = [[]] if command[0] == "launchd" else [[], *_selectors()]
    for selector in selectors:
        with (
            patch("cloudalbumsync.cli.evaluate_run_gate") as gate,
            patch("cloudalbumsync.cli.SyncStateStore") as store,
            patch("cloudalbumsync.cli.RunLock") as lock,
            patch("cloudalbumsync.cli.install_and_record_identity") as install,
            patch("cloudalbumsync.cli.send_notification"),
        ):
            assert main([*selector, *command]) == 1
        for mock in (gate, store, lock, install):
            mock.assert_not_called()
        err = capsys.readouterr().err
        for part in ("'archive'", "default configuration", "spool.dir", "state_dir"):
            assert part in err
    assert _tree(home) == before


def test_read_only_and_repair_commands_work_while_profiles_overlap(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    shared = {"state_dir": str(home / "s")}
    _isolated(None, home, **shared)
    _isolated("archive", home, **shared)
    with (
        patch("cloudalbumsync.cli.launchd_status", return_value={}),
        patch("cloudalbumsync.cli.uninstall_launchd_agents", return_value=[]),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0"),
    ):
        for command in (
            ["status"],
            ["doctor"],
            ["problems", "list"],
            ["launchd", "status"],
            ["launchd", "uninstall"],
        ):
            assert main(command) == 0, command
            assert "overlap" not in capsys.readouterr().err


def test_command_runs_with_a_warning_when_another_profile_cannot_be_loaded(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _isolated("archive", home, **{"photos.writeback_enabled": False})
    _write(profile_config_path("broken"), "a: [")
    assert main(["--profile", "archive", "bridge"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["bridge"]["status"] == "disabled"
    assert "WARN" in err
    assert "'broken'" in err


def _isolation_check(profile: str | None = "archive") -> dict[str, Any]:
    with (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            side_effect=CanaryFailedError("no library"),
        ),
    ):
        report = run_doctor(load_config(profile=profile), redact=True)
    check = report["checks"]["profile_isolation"]
    assert isinstance(check, dict)
    return check


def test_doctor_reports_profile_isolation(home: Path) -> None:
    _isolated("archive", home)
    assert _isolation_check() == {"status": "not_available"}
    _isolated("archive-2", home)
    assert _isolation_check() == {"status": "ok"}

    _write(profile_config_path("broken"), "a: [")
    check = _isolation_check()
    assert check == {"status": "WARN", "not_checked": ["profile 'broken'"]}

    _isolated("archive-2", home, **{"spool.dir": str(home / "archive" / "spool")})
    check = _isolation_check()
    assert check["status"] == "ERROR"
    assert check["not_checked"] == ["profile 'broken'"]
    assert check["conflicts"] == [
        "spool.dir of profile 'archive' overlaps spool.dir of profile 'archive-2'"
    ]
