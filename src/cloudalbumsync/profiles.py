"""Named profiles: validated names, per-profile default paths, listing, and isolation check.

A profile is one config file `profiles/<name>.yaml`. The name always comes from the path of the
config file, so `--profile <name>` and `--config .../profiles/<name>.yaml` behave the same.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ._safe_io import PinnedDir, validate_remote_posix_path
from .exceptions import CloudAlbumSyncError, ConfigError
from .models import AppConfig, NasConfig

CONFIG_DIR = Path.home() / ".config" / "cloudalbumsync"
PROFILES_DIR = CONFIG_DIR / "profiles"
# Siblings of the default profile's folders, never inside them, so profiles cannot overlap it.
PROFILES_STATE_ROOT = Path.home() / "Library" / "Application Support" / "CloudAlbumSync-profiles"
PROFILES_CACHE_ROOT = Path.home() / "Library" / "Caches" / "CloudAlbumSync-profiles"
PROFILE_SUFFIX = ".yaml"
RESERVED_PROFILE_NAME = "default"
CUSTOM_CONFIG_LABEL = "custom config"  # the space keeps it distinct from any profile name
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


def paths_overlap(a: Path, b: Path) -> bool:
    """True if one path equals, contains or is inside the other, ignoring case and Unicode form."""
    fa, fb = fold_path(a), fold_path(b)
    return fa == fb or fa.is_relative_to(fb) or fb.is_relative_to(fa)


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


def config_label(profile: str | None, config_path: Path | None) -> str:
    """Return the name shown for a config: its profile, `default`, or `custom config`."""
    if profile is not None:
        return profile
    default = CONFIG_DIR / "config.yaml"
    if config_path is None or fold_path(config_path.resolve()) == fold_path(default.resolve()):
        return RESERVED_PROFILE_NAME
    return CUSTOM_CONFIG_LABEL


def is_valid_profile_name(name: str) -> bool:
    """True if `--profile` accepts `name`."""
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
    names = sorted(
        f.stem for f in files if f.suffix == PROFILE_SUFFIX and is_valid_profile_name(f.stem)
    )
    return (default, *(ProfileEntry(name, profile_config_path(name)) for name in names))


# --------------------------------------------------------------------------- isolation check


@dataclass(frozen=True)
class ProfileConflict:
    """One setting of the selected profile that overlaps a setting of another profile."""

    profile: str | None
    other: str | None
    setting: str
    other_setting: str

    @property
    def message(self) -> str:
        """Name both profiles and settings, but no paths, so diagnostics can be shared."""
        return (
            f"{self.setting} of {_profile_label(self.profile)} overlaps "
            f"{self.other_setting} of {_profile_label(self.other)}"
        )


@dataclass(frozen=True)
class IsolationReport:
    """Result of comparing one configuration with all others on this Mac.

    `applies` is False when there was nothing to compare. `unchecked` describes the
    configurations that could not be loaded.
    """

    applies: bool
    conflicts: tuple[ProfileConflict, ...] = ()
    unchecked: tuple[str, ...] = ()


def _profile_label(name: str | None) -> str:
    return "the default configuration" if name is None else f"profile {name!r}"


def _is_listed_config(config: AppConfig) -> bool:
    """True for named profiles and the default config, however its path was spelled."""
    if config.profile is not None:
        return True
    if config.config_path is None:
        return False
    try:
        return os.path.samefile(config.config_path, CONFIG_DIR / "config.yaml")
    except OSError:
        return False


def _local_paths(config: AppConfig) -> dict[str, Path]:
    """Paths no two profiles may share; `load_config` has already resolved their symlinks."""
    return {
        "state_dir": config.state_dir,
        "spool.dir": config.spool.dir,
        "photos.library_path": config.photos.library_path,
    }


def _nas_address(nas: NasConfig) -> tuple[str, int]:
    return nas.host.strip("[]").casefold(), nas.port


def _normalized_remote(raw_path: str) -> Path:
    # PurePosixPath keeps a leading `//`, which names the same folder as `/` on the NAS.
    normalized = PurePosixPath(validate_remote_posix_path(raw_path))
    return Path("/", *normalized.parts[1:])


def _remote_paths(config: AppConfig) -> dict[str, Path]:
    paths = {"nas.remote_path": _normalized_remote(config.nas.remote_path)}
    if config.immich.remote_sync_dir:
        paths["immich.remote_sync_dir"] = _normalized_remote(config.immich.remote_sync_dir)
    return paths


def _find_conflicts(config: AppConfig, other: AppConfig) -> list[ProfileConflict]:
    pairs = [
        (setting, other_setting)
        for setting, path in _local_paths(config).items()
        for other_setting, other_path in _local_paths(other).items()
        if paths_overlap(path, other_path)
    ]
    if _nas_address(config.nas) == _nas_address(other.nas):
        pairs.extend(
            (setting, other_setting)
            for setting, path in _remote_paths(config).items()
            for other_setting, other_path in _remote_paths(other).items()
            if paths_overlap(path, other_path)
        )
    return [ProfileConflict(config.profile, other.profile, *pair) for pair in pairs]


def check_isolation(config: AppConfig, load: Callable[[Path], AppConfig]) -> IsolationReport:
    """Compare `config` with every other configuration on this Mac, without network access.

    `load` is `config.load_config`, passed in because that module imports this one. This cannot
    see other Macs or two names for one NAS; the library marker check in `transfer` covers those.
    """
    if not _is_listed_config(config):
        return IsolationReport(applies=False)
    try:
        entries = list_profiles()
    except (CloudAlbumSyncError, OSError, RuntimeError):
        return IsolationReport(applies=True, unchecked=("the profiles folder",))
    others = [
        entry
        for entry in entries
        if entry.name != config.profile
        and (entry.name is not None or os.path.lexists(entry.config_path))
    ]
    conflicts: list[ProfileConflict] = []
    unchecked: list[str] = []
    for entry in others:
        try:
            other = load(entry.config_path)
        except (CloudAlbumSyncError, OSError, ValueError, RuntimeError):
            unchecked.append(_profile_label(entry.name))
            continue
        conflicts.extend(_find_conflicts(config, other))
    return IsolationReport(bool(others), tuple(conflicts), tuple(unchecked))
