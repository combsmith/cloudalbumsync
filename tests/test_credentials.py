from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cloudalbumsync import credentials
from cloudalbumsync.credentials import (
    ENV_API_KEY,
    ENV_SCAN_API_KEY,
    ERR_SEC_INTERACTION_NOT_ALLOWED,
    HEARTBEAT_URL_VARS,
    HeartbeatJob,
    _read_macos_keychain,
    resolve_config_api_key,
    resolve_heartbeat_url,
    resolve_immich_api_key,
    resolve_scan_api_key,
)
from cloudalbumsync.exceptions import CredentialError, UnsafePathError
from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.profiles import profile_keychain_account


def test_resolve_from_env_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_tok = "env_" + "k1" * 6
    monkeypatch.setenv(ENV_API_KEY, env_tok)
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"{ENV_API_KEY}=file_val\n", encoding="utf-8")
    os.chmod(secrets, 0o600)
    assert resolve_immich_api_key(secrets_file=secrets) == env_tok


def test_resolve_from_owner_only_secrets_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    file_tok = "fil_" + "k2" * 6
    secrets = tmp_path.resolve() / "secrets.env"
    secrets.write_text(f"# comment\n{ENV_API_KEY}='{file_tok}'\n", encoding="utf-8")
    os.chmod(secrets, 0o600)
    assert resolve_immich_api_key(secrets_file=secrets, use_keyring=False) == file_tok

    fake_stat = SimpleNamespace(st_mode=stat.S_IFREG | 0o640, st_uid=os.getuid())
    with (
        patch("cloudalbumsync._safe_io.os.lstat", return_value=fake_stat),
        pytest.raises(UnsafePathError),
    ):
        resolve_immich_api_key(secrets_file=secrets, use_keyring=False)


def test_resolve_from_helper_and_reject_writable_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    helper_dir = tmp_path.resolve() / "hbin"
    helper_dir.mkdir(mode=0o700)
    helper = helper_dir / "get-key"
    helper_tok = "hlp_" + "k3" * 6
    helper.write_text(f"#!/bin/sh\necho '{helper_tok}'\n", encoding="utf-8")
    os.chmod(helper, 0o700)
    assert resolve_immich_api_key(credential_helper=str(helper), use_keyring=False) == helper_tok

    os.chmod(helper, int("770", 8))
    with pytest.raises(UnsafePathError, match="writable"):
        resolve_immich_api_key(credential_helper=str(helper), use_keyring=False)
    os.chmod(helper, 0o700)

    # Real group-writable parent directory (mode built at runtime) with a valid helper file.
    os.chmod(helper_dir, int("770", 8))
    with pytest.raises(UnsafePathError, match="helper directory"):
        resolve_immich_api_key(credential_helper=str(helper), use_keyring=False)
    os.chmod(helper_dir, 0o700)

    with pytest.raises(CredentialError, match="not usable"):
        resolve_immich_api_key(credential_helper=str(helper_dir / "missing"), use_keyring=False)


def test_macos_keychain_exit_36_raises_guidance() -> None:
    fake_proc = subprocess.CompletedProcess(
        args=[], returncode=ERR_SEC_INTERACTION_NOT_ALLOWED, stdout="", stderr=""
    )
    with (
        patch("cloudalbumsync.credentials.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.credentials.resolve_trusted_binary", return_value="/usr/bin/security"
        ),
        patch("cloudalbumsync.credentials.subprocess.run", return_value=fake_proc),
        pytest.raises(CredentialError, match="errSecInteractionNotAllowed"),
    ):
        _read_macos_keychain("cloudalbumsync", "immich")


# --------------------------------------------------------------------------- heartbeat ping URLs

JOBS: tuple[HeartbeatJob, ...] = ("sync", "flush")
Stored = dict[tuple[str, str], str]


def _url(name: str) -> str:
    return f"https://ping.example.invalid/{name}"


def _config(root: Path, *, profile: str | None = None, helper: str = "") -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="u", remote_path="/volume1/photos"),
        immich=ImmichConfig(credential_helper=helper),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
        secrets_file=root / f"secrets.{profile or 'default'}.env",
        profile=profile,
    )


def _store_in_file(config: AppConfig, text: str) -> None:
    assert config.secrets_file is not None
    config.secrets_file.write_text(text, encoding="utf-8")
    os.chmod(config.secrets_file, 0o600)


@pytest.fixture
def keychain(monkeypatch: pytest.MonkeyPatch) -> Stored:
    """Replace the macOS Keychain with a dict, and clear the variables and `keyring`."""
    items: Stored = {}
    for variable in (*HEARTBEAT_URL_VARS.values(), ENV_API_KEY, ENV_SCAN_API_KEY):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(
        credentials,
        "_read_macos_keychain",
        lambda service, account, **_k: items.get((service, account)),
    )
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    return items


@pytest.fixture
def keyring_items(keychain: Stored, monkeypatch: pytest.MonkeyPatch) -> Stored:
    items: Stored = {}
    monkeypatch.setattr(
        credentials, "_read_keyring", lambda service, account: items.get((service, account))
    )
    return items


def test_heartbeat_variable_names() -> None:
    assert HEARTBEAT_URL_VARS == {
        "sync": "CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL",
        "flush": "CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL",
    }


@pytest.mark.parametrize("job", JOBS)
def test_heartbeat_url_sources_are_tried_in_order(
    job: HeartbeatJob,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keychain: Stored,
    keyring_items: Stored,
) -> None:
    config = _config(tmp_path.resolve())
    variable, account = HEARTBEAT_URL_VARS[job], ("cloudalbumsync", f"heartbeat-{job}")
    assert resolve_heartbeat_url(config, job) is None
    keyring_items[account] = _url("keyring")
    assert resolve_heartbeat_url(config, job) == _url("keyring")
    keychain[account] = _url("keychain")
    assert resolve_heartbeat_url(config, job) == _url("keychain")
    _store_in_file(config, f"{ENV_API_KEY}=fake-key\n{variable}={_url('file')}\n")
    assert resolve_heartbeat_url(config, job) == _url("file")
    monkeypatch.setenv(variable, _url("env"))
    assert resolve_heartbeat_url(config, job) == _url("env")
    other: HeartbeatJob = "flush" if job == "sync" else "sync"
    assert resolve_heartbeat_url(config, other) is None


@pytest.mark.parametrize("job", JOBS)
def test_named_profile_ignores_the_environment_and_other_accounts(
    job: HeartbeatJob, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keychain: Stored
) -> None:
    root = tmp_path.resolve()
    variable = HEARTBEAT_URL_VARS[job]
    default, archive = _config(root), _config(root, profile="archive")
    monkeypatch.setenv(variable, _url("env"))
    keychain["cloudalbumsync", f"heartbeat-{job}"] = _url("default")
    keychain["cloudalbumsync", f"heartbeat-{job}-family"] = _url("family")
    _store_in_file(default, f"{variable}={_url('default-file')}\n")
    # Unlike the Immich API key, a missing ping URL is no error even if the variable is set.
    assert resolve_heartbeat_url(archive, job) is None
    keychain["cloudalbumsync", f"heartbeat-{job}-archive"] = _url("archive")
    assert resolve_heartbeat_url(archive, job) == _url("archive")
    _store_in_file(archive, f"{variable}={_url('archive-file')}\n")
    assert resolve_heartbeat_url(archive, job) == _url("archive-file")
    monkeypatch.delenv(variable)
    _store_in_file(default, "")
    assert resolve_heartbeat_url(default, job) == _url("default")


@pytest.mark.parametrize("profile", [None, "archive"])
def test_credential_helper_is_never_run_for_a_ping_url(
    profile: str | None, tmp_path: Path, keychain: Stored
) -> None:
    root = tmp_path.resolve()
    helper_dir, ran = root / "hbin", root / "ran"
    helper_dir.mkdir(mode=0o700)
    helper = helper_dir / "get-key"
    helper.write_text(f"#!/bin/sh\ntouch '{ran}'\necho fake-key\n", encoding="utf-8")
    os.chmod(helper, 0o700)
    config = _config(root, profile=profile, helper=str(helper))
    for job in JOBS:
        assert resolve_heartbeat_url(config, job) is None
    assert not ran.exists()
    assert credentials.resolve_config_api_key(config) == "fake-key"  # the helper itself works
    assert ran.exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://ping.example.invalid/fake-token",
        "http://monitor.example.invalid:8000/ping/fake-token?create=1",
        "HTTPS://ping.example.invalid/fake-token",
        "http://[::1]:8000/fake-token",
    ],
)
def test_valid_ping_urls_are_returned_unchanged(
    url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keychain: Stored
) -> None:
    monkeypatch.setenv(HEARTBEAT_URL_VARS["sync"], f" {url}\n")
    assert resolve_heartbeat_url(_config(tmp_path.resolve()), "sync") == url


BAD_URLS = [
    "fake-token",
    "ping.example.invalid/fake-token",
    "ftp://ping.example.invalid/fake-token",
    "https:///fake-token",
    "https://:8443/fake-token",
    "https:ping.example.invalid/fake-token",
    "https://fakeuser@ping.example.invalid/fake-token",
    "https://fakeuser:fakepass@ping.example.invalid/fake-token",
    "https://@ping.example.invalid/fake-token",
    "https://ping.example.invalid/fake-token#part",
    "https://ping.example.invalid/fake-token#",
    "https://ping.example.invalid/one\nhttps://ping.example.invalid/fake-token",
    "https://ping.example.invalid/\tfake-token",
    "https://ping.example.invalid/\x1b[31mfake-token",
    "https://ping.example.invalid/ fake-token",
    "https://ping.example.invalid:fake-token/",
    "https://ping.example.invalid:99999/fake-token",
    "https://[fake-token/",
    "https://ping\u2100.example.invalid/fake-token",
]


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("bad", BAD_URLS)
def test_bad_ping_url_error_names_the_variable_but_not_the_value(
    bad: str, job: HeartbeatJob, tmp_path: Path, keychain: Stored
) -> None:
    keychain["cloudalbumsync", f"heartbeat-{job}"] = bad
    with pytest.raises(CredentialError) as err:
        resolve_heartbeat_url(_config(tmp_path.resolve()), job)
    assert HEARTBEAT_URL_VARS[job] in str(err.value)
    # A traceback also prints chained errors, and those of urllib can quote the URL.
    assert err.value.__cause__ is None
    assert err.value.__context__ is None
    for part in ("fake", "ping.example", "monitor.example", "99999"):
        assert part not in str(err.value)


@pytest.mark.parametrize("source", ["env", "file", "keyring"])
def test_ping_urls_of_every_source_are_checked(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring_items: Stored
) -> None:
    config, variable = _config(tmp_path.resolve()), HEARTBEAT_URL_VARS["flush"]
    if source == "env":
        monkeypatch.setenv(variable, "fake-token")
    elif source == "file":
        _store_in_file(config, f"{variable}=fake-token\n")
    else:
        keyring_items["cloudalbumsync", "heartbeat-flush"] = "fake-token"
    with pytest.raises(CredentialError, match=variable) as err:
        resolve_heartbeat_url(config, "flush")
    assert "fake-token" not in str(err.value)


def test_blank_values_and_a_missing_secrets_file_setting_count_as_no_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring_items: Stored
) -> None:
    config = replace(_config(tmp_path.resolve()), secrets_file=None)
    monkeypatch.setenv(HEARTBEAT_URL_VARS["sync"], "  ")
    keyring_items["cloudalbumsync", "heartbeat-sync"] = " "
    assert resolve_heartbeat_url(config, "sync") is None


@pytest.mark.parametrize("failure", ["locked", "timeout"])
def test_keychain_failure_speaks_of_the_ping_url(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(HEARTBEAT_URL_VARS["sync"], raising=False)
    locked = subprocess.CompletedProcess(
        args=[], returncode=ERR_SEC_INTERACTION_NOT_ALLOWED, stdout="", stderr=""
    )
    outcome = [locked] if failure == "locked" else subprocess.TimeoutExpired("security", 5)
    with (
        patch("cloudalbumsync.credentials.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.credentials.resolve_trusted_binary", return_value="/usr/bin/security"
        ),
        patch("cloudalbumsync.credentials.subprocess.run", side_effect=outcome),
        pytest.raises(CredentialError) as err,
    ):
        resolve_heartbeat_url(_config(tmp_path.resolve(), profile="archive"), "sync")
    message = str(err.value)
    assert HEARTBEAT_URL_VARS["sync"] in message
    assert "secrets.archive.env" in message
    assert "API key" not in message


# --------------------------------------------------------------------------- scan key

SCAN_ACCOUNT = ("cloudalbumsync", "library-scan")
BRIDGE_ACCOUNT = ("cloudalbumsync", "immich")


def _with_account(config: AppConfig, account: str) -> AppConfig:
    return replace(config, immich=replace(config.immich, keychain_account=account))


def test_scan_key_sources_are_tried_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keychain: Stored, keyring_items: Stored
) -> None:
    assert ENV_SCAN_API_KEY == "CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY"
    config = _config(tmp_path.resolve())
    assert resolve_scan_api_key(config) is None
    keyring_items[SCAN_ACCOUNT] = "fake-keyring"
    assert resolve_scan_api_key(config) == "fake-keyring"
    keychain[SCAN_ACCOUNT] = "fake-keychain"
    assert resolve_scan_api_key(config) == "fake-keychain"
    _store_in_file(config, f"{ENV_API_KEY}=fake-bridge\n{ENV_SCAN_API_KEY}=fake-file\n")
    assert resolve_scan_api_key(config) == "fake-file"
    monkeypatch.setenv(ENV_SCAN_API_KEY, " ")
    assert resolve_scan_api_key(config) == "fake-file"
    monkeypatch.setenv(ENV_SCAN_API_KEY, "fake-env\n")
    assert resolve_scan_api_key(config) == "fake-env"


def test_scan_key_of_a_named_profile_is_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keychain: Stored
) -> None:
    root = tmp_path.resolve()
    default, archive = _config(root), _config(root, profile="archive")
    monkeypatch.setenv(ENV_SCAN_API_KEY, "fake-env")
    keychain[SCAN_ACCOUNT] = "fake-default"
    keychain["cloudalbumsync", "library-scan-family"] = "fake-family"
    _store_in_file(default, f"{ENV_SCAN_API_KEY}=fake-default-file\n")
    assert resolve_scan_api_key(archive) is None
    keychain["cloudalbumsync", "library-scan-archive"] = "fake-archive"
    assert resolve_scan_api_key(archive) == "fake-archive"
    _store_in_file(archive, f"{ENV_SCAN_API_KEY}=fake-archive-file\n")
    assert resolve_scan_api_key(archive) == "fake-archive-file"
    monkeypatch.delenv(ENV_SCAN_API_KEY)
    _store_in_file(default, "")
    assert resolve_scan_api_key(default) == "fake-default"


def test_a_profile_named_scan_keeps_both_keys_apart(tmp_path: Path, keychain: Stored) -> None:
    root = tmp_path.resolve()
    account = profile_keychain_account("scan")
    scan = _with_account(_config(root, profile="scan"), account)
    keychain[SCAN_ACCOUNT] = "fake-default-scan"
    assert resolve_config_api_key(scan) is None
    assert resolve_scan_api_key(scan) is None
    keychain["cloudalbumsync", account] = "fake-bridge"
    assert resolve_scan_api_key(scan) is None
    keychain["cloudalbumsync", "library-scan-scan"] = "fake-scan"
    assert resolve_config_api_key(scan) == "fake-bridge"
    assert resolve_scan_api_key(scan) == "fake-scan"
    assert resolve_scan_api_key(_config(root)) == "fake-default-scan"


@pytest.mark.parametrize("profile", [None, "archive"])
def test_scan_key_is_never_replaced_by_the_bridge_key_or_the_helper(
    profile: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keychain: Stored,
    keyring_items: Stored,
) -> None:
    config = _config(tmp_path.resolve(), profile=profile, helper="/fake/helper")
    monkeypatch.setattr(
        credentials, "_run_credential_helper", lambda *_a: pytest.fail("the helper was run")
    )
    for account in ("immich", "immich-archive"):
        keychain["cloudalbumsync", account] = "fake-bridge"
        keyring_items["cloudalbumsync", account] = "fake-bridge"
    _store_in_file(config, f"{ENV_API_KEY}=fake-bridge\n")
    monkeypatch.setenv(ENV_API_KEY, "fake-bridge")
    assert resolve_scan_api_key(config) is None


def test_bridge_key_lookup_never_returns_the_scan_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keychain: Stored, keyring_items: Stored
) -> None:
    config = _config(tmp_path.resolve())
    monkeypatch.setenv(ENV_SCAN_API_KEY, "fake-scan")
    _store_in_file(config, f"{ENV_SCAN_API_KEY}=fake-scan\n")
    keychain[SCAN_ACCOUNT] = keyring_items[SCAN_ACCOUNT] = "fake-scan"
    assert resolve_config_api_key(config) is None
    keychain[BRIDGE_ACCOUNT] = "fake-bridge"
    assert resolve_config_api_key(config) == "fake-bridge"


@pytest.mark.parametrize("account", ["library-scan", "library-scan-archive", "Library-Scan"])
@pytest.mark.parametrize("profile", [None, "archive"])
def test_bridge_key_lookup_refuses_a_scan_key_account(
    profile: str | None, account: str, tmp_path: Path, keychain: Stored
) -> None:
    keychain["cloudalbumsync", account] = "fake-scan"
    config = _with_account(_config(tmp_path.resolve(), profile=profile), account)
    with pytest.raises(CredentialError, match=r"immich\.keychain_account") as err:
        resolve_config_api_key(config)
    assert "fake-scan" not in str(err.value)
    _store_in_file(config, f"{ENV_API_KEY}=fake-bridge\n")
    assert resolve_config_api_key(config) == "fake-bridge"  # the account is not used then


@pytest.mark.parametrize(
    ("source", "bad"),
    [
        ("env", "fake\nsecret"),
        ("env", "'fakesecret'"),
        ("file", "fake\x1bsecret"),
        ("file", '" fakesecret"'),
        ("keychain", '"fakesecret"'),
        ("keychain", "fake\nsecret"),
        ("keyring", "fakesecret "),
        ("keyring", "fake\tsecret"),
        ("keyring", " "),
    ],
)
def test_bad_scan_key_error_names_the_variable_but_not_the_key(
    source: str,
    bad: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keychain: Stored,
    keyring_items: Stored,
) -> None:
    config = _config(tmp_path.resolve())
    if source == "env":
        monkeypatch.setenv(ENV_SCAN_API_KEY, bad)
    elif source == "file":
        _store_in_file(config, f"{ENV_SCAN_API_KEY}={bad}\n")
    else:
        (keychain if source == "keychain" else keyring_items)[SCAN_ACCOUNT] = bad
    with pytest.raises(CredentialError, match=ENV_SCAN_API_KEY) as err:
        resolve_scan_api_key(config)
    assert "fake" not in str(err.value)
    assert "secret" not in str(err.value)
    assert "The Immich API key" not in str(err.value)


def test_scan_key_lookup_works_without_a_secrets_file_setting(
    tmp_path: Path, keychain: Stored
) -> None:
    config = replace(_config(tmp_path.resolve()), secrets_file=None)
    assert resolve_scan_api_key(config) is None
    keychain[SCAN_ACCOUNT] = "fake-scan"
    assert resolve_scan_api_key(config) == "fake-scan"


def test_locked_keychain_error_speaks_of_the_scan_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ENV_SCAN_API_KEY, raising=False)
    locked = subprocess.CompletedProcess([], ERR_SEC_INTERACTION_NOT_ALLOWED, "", "")
    with (
        patch("cloudalbumsync.credentials.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.credentials.resolve_trusted_binary", return_value="/usr/bin/security"
        ),
        patch("cloudalbumsync.credentials.subprocess.run", return_value=locked) as run,
        pytest.raises(CredentialError, match=ENV_SCAN_API_KEY) as err,
    ):
        resolve_scan_api_key(_config(tmp_path.resolve(), profile="archive"))
    assert "library-scan-archive" in run.call_args.args[0]
    assert "secrets.archive.env" in str(err.value)
