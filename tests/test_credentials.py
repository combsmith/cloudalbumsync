from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cloudalbumsync.credentials import (
    ENV_API_KEY,
    ERR_SEC_INTERACTION_NOT_ALLOWED,
    _read_macos_keychain,
    resolve_immich_api_key,
)
from cloudalbumsync.exceptions import CredentialError, UnsafePathError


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
