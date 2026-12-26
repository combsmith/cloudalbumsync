"""Named profiles: validated names, per-profile default paths, and profile listing.

A profile is one config file `profiles/<name>.yaml`. The name always comes from the path of the
config file, so `--profile <name>` and `--config .../profiles/<name>.yaml` behave the same.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from ._safe_io import PinnedDir
from .exceptions import ConfigError

CONFIG_DIR = Path.home() / ".config" / "cloudalbumsync"
PROFILES_DIR = CONFIG_DIR / "profiles"
# Siblings of the default profile's folders, never inside them, so profiles cannot overlap it.
PROFILES_STATE_ROOT = Path.home() / "Library" / "Application Support" / "CloudAlbumSync-profiles"
PROFILES_CACHE_ROOT = Path.home() / "Library" / "Caches" / "CloudAlbumSync-profiles"
PROFILE_SUFFIX = ".yaml"
RESERVED_PROFILE_NAME = "default"
_PROFILE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


@dataclass(frozen=True)
class ProfileEntry:
    """One configuration: the default one (`name` is None) or a named profile."""

    name: str | None
    config_path: Path


def validate_profile_name(name: str) -> str:
    """Return `name` if it is a valid profile name; raise `ConfigError` otherwise."""
    if name == RESERVED_PROFILE_NAME:
        raise ConfigError(
            f"{name!r} is not allowed as a profile name; leave out --profile to use the "
            "default configuration"
        )
    if not _PROFILE_NAME_RE.fullmatch(name):
        raise ConfigError(
            f"Invalid profile name {name!r}: use 1 to 32 lowercase letters, digits or hyphens, "
            "starting with a letter or digit"
        )
    return name


def profile_config_path(name: str) -> Path:
    return PROFILES_DIR / f"{validate_profile_name(name)}{PROFILE_SUFFIX}"


def profile_state_dir(name: str) -> Path:
    return PROFILES_STATE_ROOT / validate_profile_name(name)


def profile_spool_dir(name: str) -> Path:
    return PROFILES_CACHE_ROOT / validate_profile_name(name) / "spool"


def profile_secrets_path(name: str) -> Path:
    return CONFIG_DIR / f"secrets.{validate_profile_name(name)}.env"


def profile_keychain_account(name: str) -> str:
    return f"immich-{validate_profile_name(name)}"


def fold_path(path: Path) -> Path:
    """Case/Unicode-fold a path so APFS case-insensitive aliases compare equal."""
    return Path(unicodedata.normalize("NFC", str(path)).casefold())


def _is_profiles_dir(directory: Path) -> bool:
    try:
        if fold_path(directory.resolve()) == fold_path(PROFILES_DIR.resolve()):
            return True
    except (OSError, RuntimeError):
        pass
    try:
        return os.path.samefile(directory, PROFILES_DIR)
    except OSError:
        return False


def profile_from_config_path(path: Path) -> str | None:
    """Return the profile a config path belongs to, or None outside the profiles folder.

    A badly named file inside the folder is refused: loading it with the default profile's
    paths and key would mix two libraries.
    """
    expanded = path.expanduser()
    if not _is_profiles_dir(expanded.parent):
        return None
    if expanded.suffix != PROFILE_SUFFIX:
        raise ConfigError(
            f"Files in the profiles folder must be named <name>{PROFILE_SUFFIX}: {expanded}"
        )
    return validate_profile_name(expanded.stem)


def _is_valid_name(name: str) -> bool:
    return name != RESERVED_PROFILE_NAME and _PROFILE_NAME_RE.fullmatch(name) is not None


def list_profiles() -> tuple[ProfileEntry, ...]:
    """Return the default config, whether or not it exists, then all named profiles by name.

    Files that no `--profile` value could select are left out.
    """
    default = ProfileEntry(name=None, config_path=CONFIG_DIR / "config.yaml")
    try:
        with PinnedDir(PROFILES_DIR.parent.resolve() / PROFILES_DIR.name) as pinned:
            files = [Path(entry) for entry in pinned.listdir()]
    except FileNotFoundError:
        return (default,)
    names = sorted(f.stem for f in files if f.suffix == PROFILE_SUFFIX and _is_valid_name(f.stem))
    return (default, *(ProfileEntry(name, profile_config_path(name)) for name in names))
