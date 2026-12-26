"""Link the packaged SwiftBar plugin into a plugin folder."""

from __future__ import annotations

import os
from importlib.resources import files
from pathlib import Path

from ._safe_io import PinnedDir
from .exceptions import UnsafePathError

PLUGIN_NAME = "swiftbar.15m.sh"
_FORMULA = "cloudalbumsync"


def stable_path(path: Path) -> Path:
    """Swap a versioned Homebrew `Cellar` path for its `opt` path, which survives upgrades."""
    parts = path.parts
    for index in range(len(parts) - 3):
        if parts[index : index + 2] == ("Cellar", _FORMULA):
            stable = Path(*parts[:index], "opt", _FORMULA, *parts[index + 3 :])
            return stable if stable.is_file() else path
    return path


def plugin_source() -> Path:
    """Return the packaged plugin's path; raises `UnsafePathError` when it is missing."""
    path = Path(str(files("cloudalbumsync.templates").joinpath(PLUGIN_NAME)))
    if not path.is_file():
        raise UnsafePathError(f"The SwiftBar plugin is missing from this installation: {path}")
    return stable_path(path)


def is_executable(source: Path) -> bool:
    return os.access(source, os.X_OK)


def is_linked(source: Path, folder: Path) -> bool:
    """True when `folder` already holds a link to `source`."""
    link = folder / PLUGIN_NAME
    return link.is_symlink() and os.readlink(link) == str(source)


def link_plugin(source: Path, folder: Path, *, replace: bool = False) -> Path:
    """Create the link; an existing entry raises `FileExistsError` unless `replace` is set."""
    with PinnedDir(folder) as pinned:
        return pinned.symlink(source, PLUGIN_NAME, replace=replace)
