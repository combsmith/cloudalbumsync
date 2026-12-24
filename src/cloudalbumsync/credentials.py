"""Hierarchical credential resolution for CloudAlbumSync (no CLI secret flags)."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

from ._safe_io import PinnedDir, resolve_trusted_binary, verify_owner_only_file
from .exceptions import CredentialError, UnsafePathError

ENV_API_KEY = "CLOUDALBUMSYNC_IMMICH_API_KEY"
DEFAULT_KEYCHAIN_SERVICE = "cloudalbumsync"
ERR_SEC_INTERACTION_NOT_ALLOWED = 36

try:
    import keyring as _keyring
except ImportError:  # pragma: no cover - optional extra
    _keyring = None  # type: ignore[assignment]


def _read_secrets_file(path: Path, key_name: str = ENV_API_KEY) -> str | None:
    if not path.exists():
        return None
    verify_owner_only_file(path, allow_root=False, require_private=True)
    parent = path.parent.resolve()
    with PinnedDir(parent) as pinned:
        text = pinned.read_text(path.name)
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key_name:
            value = v.strip().strip('"').strip("'")
            return value or None
    return None


def _run_credential_helper(command: str, timeout: float = 10.0) -> str:
    try:
        tokens = shlex.split(command.strip())
    except ValueError as exc:
        raise CredentialError(f"Invalid credential_helper syntax: {exc}") from exc
    if not tokens:
        raise CredentialError("credential_helper command is empty")
    binary = Path(tokens[0])
    if not binary.is_absolute():
        binary = Path(resolve_trusted_binary(tokens[0]))
    try:
        # A trusted-dir symlink (e.g. /usr/local/bin/helper) is validated at its real target.
        binary = binary.resolve(strict=True)
        verify_owner_only_file(binary)
        verify_owner_only_file_parent(binary.parent)
    except (OSError, RuntimeError) as exc:
        raise CredentialError(f"credential_helper is not usable: {exc}") from exc
    try:
        proc = subprocess.run(
            [str(binary), *tokens[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CredentialError(f"credential_helper timed out after {timeout}s") from exc
    except OSError as exc:
        raise CredentialError(f"Failed to execute credential_helper: {exc}") from exc
    if proc.returncode != 0:
        raise CredentialError(f"credential_helper exited {proc.returncode}")
    lines = proc.stdout.splitlines()
    if not lines or not lines[0].strip():
        raise CredentialError("credential_helper returned an empty secret")
    return lines[0].strip()


def verify_owner_only_file_parent(directory: Path) -> None:
    """Reject helper parent directories that are group- or world-writable."""
    st = os.lstat(directory)
    if st.st_uid not in (0, os.getuid()):
        raise UnsafePathError(f"Refusing helper directory owned by uid {st.st_uid}: {directory}")
    if st.st_mode & 0o022:
        raise UnsafePathError(f"Refusing group/world-writable helper directory: {directory}")


def _read_macos_keychain(service: str, account: str, timeout: float = 5.0) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        security_bin = resolve_trusted_binary("security")
        proc = subprocess.run(
            [security_bin, "find-generic-password", "-s", service, "-a", account, "-w"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CredentialError(
            "macOS Keychain lookup timed out (keychain may be locked under launchd). "
            "Store the API key in ~/.config/cloudalbumsync/secrets.env (mode 0600) instead."
        ) from exc
    except (UnsafePathError, OSError):
        return None
    if proc.returncode == ERR_SEC_INTERACTION_NOT_ALLOWED:
        raise CredentialError(
            "macOS Keychain is locked (errSecInteractionNotAllowed, exit 36). "
            "For unattended launchd runs, use a mode 0600 secrets file at "
            "~/.config/cloudalbumsync/secrets.env."
        )
    if proc.returncode != 0:
        return None
    value = proc.stdout.strip()
    return value or None


def _read_keyring(service: str, account: str) -> str | None:
    if _keyring is None or not account:
        return None
    try:
        val = _keyring.get_password(service, account)
        return val or None
    except Exception:
        return None


def resolve_immich_api_key(
    *,
    secrets_file: Path | None = None,
    credential_helper: str = "",
    keychain_service: str = DEFAULT_KEYCHAIN_SERVICE,
    keychain_account: str = "immich",
    use_keyring: bool = True,
) -> str | None:
    """Resolve Immich API key: env -> 0600 secrets file -> helper -> macOS Keychain -> keyring."""
    env_val = os.environ.get(ENV_API_KEY, "").strip()
    if env_val:
        return env_val

    if secrets_file is not None:
        file_val = _read_secrets_file(secrets_file)
        if file_val:
            return file_val

    if credential_helper.strip():
        return _run_credential_helper(credential_helper)

    if use_keyring:
        kc_val = _read_macos_keychain(keychain_service, keychain_account)
        if kc_val:
            return kc_val
        return _read_keyring(keychain_service, keychain_account)
    return None
