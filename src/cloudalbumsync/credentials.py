"""Hierarchical credential resolution for CloudAlbumSync (no CLI secret flags)."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from ._safe_io import PinnedDir, resolve_trusted_binary, verify_owner_only_file
from .exceptions import CredentialError, UnsafePathError
from .models import AppConfig
from .profiles import validate_profile_name

ENV_API_KEY = "CLOUDALBUMSYNC_IMMICH_API_KEY"
# Administrator key for library scans, kept apart from the everyday bridge key.
ENV_SCAN_API_KEY = "CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY"
SCAN_KEYCHAIN_ACCOUNT = "library-scan"
DEFAULT_KEYCHAIN_SERVICE = "cloudalbumsync"
DEFAULT_SECRETS_HINT = "~/.config/cloudalbumsync/secrets.env"
ERR_SEC_INTERACTION_NOT_ALLOWED = 36

HeartbeatJob = Literal["sync", "flush"]
# Used both as environment variables and as names in the secrets file.
HEARTBEAT_URL_VARS: Mapping[HeartbeatJob, str] = MappingProxyType(
    {
        "sync": "CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL",
        "flush": "CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL",
    }
)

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


_QUOTE_CHARS = "\"'"


def validate_api_key_value(value: str, label: str = "The Immich API key") -> str:
    """Reject API keys that would corrupt the secrets file or not read back exactly.

    Error messages start with `label` and never include the value itself.
    """
    if not value or not value.strip():
        raise CredentialError(f"{label} is empty")
    if "\n" in value or "\r" in value:
        raise CredentialError(f"{label} must be a single line (line break found)")
    if not value.isprintable():
        raise CredentialError(f"{label} contains control characters")
    if value != value.strip() or value[0] in _QUOTE_CHARS or value[-1] in _QUOTE_CHARS:
        raise CredentialError(f"{label} must not start or end with whitespace or quote characters")
    return value


def read_stored_api_key(path: Path | None, key_name: str = ENV_API_KEY) -> str | None:
    """Return the API key stored in the secrets file, or None if absent."""
    if path is None or not os.path.lexists(path):
        return None
    return _read_secrets_file(path, key_name)


def _replace_key_line(text: str, key_name: str, new_line: str) -> str:
    out: list[str] = []
    replaced = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        is_assignment = "=" in stripped and not stripped.startswith("#")
        if is_assignment and stripped.split("=", 1)[0].strip() == key_name:
            if not replaced:
                out.append(new_line)
                replaced = True
            continue  # drop duplicate definitions so the written key always wins
        out.append(raw_line)
    if not replaced:
        out.append(new_line)
    return "\n".join(out) + "\n"


def write_secrets_file(path: Path, api_key: str, key_name: str = ENV_API_KEY) -> Path:
    """Write the API key into an owner-only (0600) secrets file, keeping all other lines."""
    validate_api_key_value(api_key)
    expanded = path.expanduser()
    parent = expanded.parent.resolve()
    with PinnedDir(parent, create=True, mode=0o700) as pinned:
        existing = ""
        if pinned.lstat(expanded.name) is not None:
            existing = pinned.read_text(expanded.name)
        content = _replace_key_line(existing, key_name, f"{key_name}={api_key}")
        return pinned.write_atomic(expanded.name, content, mode=0o600)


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


def _read_macos_keychain(
    service: str,
    account: str,
    timeout: float = 5.0,
    *,
    secrets_hint: str = DEFAULT_SECRETS_HINT,
    secret_label: str = "the API key",
) -> str | None:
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
            f"Store {secret_label} in {secrets_hint} (mode 0600) instead."
        ) from exc
    except (UnsafePathError, OSError):
        return None
    if proc.returncode == ERR_SEC_INTERACTION_NOT_ALLOWED:
        raise CredentialError(
            "macOS Keychain is locked (errSecInteractionNotAllowed, exit 36). "
            f"For unattended launchd runs, store {secret_label} in {secrets_hint} (mode 0600)."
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


def _secrets_hint(secrets_file: Path | None, profile: str | None) -> str:
    """Where to store the key: a named profile's own file, never the default profile's."""
    if profile is None:
        return DEFAULT_SECRETS_HINT
    return str(secrets_file) if secrets_file else "the file set as secrets_file in its config"


def _refuse_environment_key(profile: str, hint: str, account: str) -> None:
    """Fail when the environment holds a key that a named profile must not use."""
    if not os.environ.get(ENV_API_KEY, "").strip():
        return
    raise CredentialError(
        f"Profile {profile!r} has no Immich API key of its own, and {ENV_API_KEY} is not used "
        f"for named profiles. Store this profile's key in {hint} (mode 0600), or in the macOS "
        f"Keychain (service {DEFAULT_KEYCHAIN_SERVICE!r}, account {account!r})."
    )


def _refuse_scan_account(account: str) -> None:
    """Fail when the bridge key would be read from an account that holds a scan key."""
    folded = account.casefold()
    if folded == SCAN_KEYCHAIN_ACCOUNT or folded.startswith(f"{SCAN_KEYCHAIN_ACCOUNT}-"):
        raise CredentialError(
            f"immich.keychain_account must not be {account!r}: that Keychain account is reserved "
            f"for {ENV_SCAN_API_KEY}. Store the everyday Immich API key under another account"
        )


def resolve_immich_api_key(
    *,
    secrets_file: Path | None = None,
    credential_helper: str = "",
    keychain_service: str = DEFAULT_KEYCHAIN_SERVICE,
    keychain_account: str = "immich",
    use_keyring: bool = True,
    profile: str | None = None,
) -> str | None:
    """Resolve Immich API key: env -> 0600 secrets file -> helper -> macOS Keychain -> keyring.

    A named `profile` never uses the environment variable, which may hold another person's key;
    if it has no key of its own while the variable is set, `CredentialError` is raised.
    """
    if profile is None:
        env_val = os.environ.get(ENV_API_KEY, "").strip()
        if env_val:
            return env_val

    hint = _secrets_hint(secrets_file, profile)
    if secrets_file is not None:
        file_val = _read_secrets_file(secrets_file)
        if file_val:
            return file_val

    if credential_helper.strip():
        return _run_credential_helper(credential_helper)

    # A blank account could match another profile's Keychain item.
    if use_keyring and (profile is None or keychain_account):
        _refuse_scan_account(keychain_account)
        stored = _read_macos_keychain(
            keychain_service, keychain_account, secrets_hint=hint
        ) or _read_keyring(keychain_service, keychain_account)
        if stored:
            return stored
    if profile is not None:
        _refuse_environment_key(profile, hint, keychain_account)
    return None


def resolve_config_api_key(config: AppConfig) -> str | None:
    """Resolve the Immich API key of a loaded configuration, following its profile's rules."""
    return resolve_immich_api_key(
        secrets_file=config.secrets_file,
        credential_helper=config.immich.credential_helper,
        keychain_account=config.immich.keychain_account,
        profile=config.profile,
    )


def _is_ping_url(value: str) -> bool:
    """True for one printable http(s) URL with a host and without user info or a fragment."""
    if not value.isprintable() or " " in value or "#" in value:
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        _ = parts.port  # raises ValueError if the port is not a valid number
    except ValueError:
        return False
    # Both http and https are accepted intentionally for self-hosted monitors on home networks
    # (issue #137 AC #5), matching immich.url behavior. The ping URL is a secret; never store it in
    # configs or logs, only in protected files or keychain.
    return parts.scheme in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc


def _check_ping_url(value: str, variable: str) -> str:
    # Raised outside any `except` block: urllib errors can quote the URL, which is a secret.
    if not _is_ping_url(value):
        raise CredentialError(
            f"The ping URL {variable} is not valid. It must be a single line using the http or "
            "https scheme, with a host and without a user name, password, space or "
            "fragment (#)"
        )
    return value


def _find_secret(config: AppConfig, variable: str, account: str, label: str) -> str | None:
    """Return the first stored value of a secret other than the bridge key, unchecked.

    A named profile skips the environment and adds its name to `account`. The credential helper
    is never run, because it returns the bridge key. `label` names the secret in Keychain errors.
    """
    if config.profile is None:
        env_val = os.environ.get(variable, "").strip()
        if env_val:
            return env_val
    else:
        account = f"{account}-{validate_profile_name(config.profile)}"
    if config.secrets_file is not None:
        file_val = _read_secrets_file(config.secrets_file, variable)
        if file_val:
            return file_val
    return _read_macos_keychain(
        DEFAULT_KEYCHAIN_SERVICE,
        account,
        secrets_hint=_secrets_hint(config.secrets_file, config.profile),
        secret_label=f"{label} as {variable}",
    ) or _read_keyring(DEFAULT_KEYCHAIN_SERVICE, account)


def resolve_scan_api_key(config: AppConfig) -> str | None:
    """Resolve the scan key: env -> 0600 secrets file -> macOS Keychain -> keyring, else None.

    It never falls back to the bridge key. A malformed key raises `CredentialError` without
    repeating it. `immich.scan_after_transfer` is not checked here.
    """
    value = _find_secret(config, ENV_SCAN_API_KEY, SCAN_KEYCHAIN_ACCOUNT, "the scan API key")
    if value is None:
        return None
    return validate_api_key_value(value, f"The Immich scan API key {ENV_SCAN_API_KEY}")


def resolve_heartbeat_url(config: AppConfig, job: HeartbeatJob) -> str | None:
    """Resolve a ping URL: env -> 0600 secrets file -> macOS Keychain -> keyring, else None.

    A named profile never uses the environment variable. `immich.credential_helper` is never run,
    because it returns the Immich API key. A malformed URL raises `CredentialError` without
    repeating it. `monitoring.provider` is not checked here.
    """
    variable = HEARTBEAT_URL_VARS[job]
    value = (_find_secret(config, variable, f"heartbeat-{job}", "the ping URL") or "").strip()
    return _check_ping_url(value, variable) if value else None
