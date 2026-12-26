"""Split managed album names into Photos folder names and a leaf album title.

The full album name (for example `Immich/Travel/2026-Alps`) stays the only key in the ledger,
tombstones, `op_hash` and reconciler. Folder names and leaf titles exist only at the edges
(snapshot reading, JXA, Swift), so these helpers never rewrite stored names.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

FOLDER_SEPARATOR = "/"


@dataclass(frozen=True, slots=True)
class AlbumPath:
    """A managed album name split into Photos folder names (top-level first) and a leaf title."""

    folders: tuple[str, ...]
    title: str

    @property
    def is_foldered(self) -> bool:
        return bool(self.folders)

    @property
    def full_path(self) -> str:
        return FOLDER_SEPARATOR.join((*self.folders, self.title))

    @property
    def parent_paths(self) -> tuple[str, ...]:
        """Every joined folder path above the leaf, shortest first."""
        return tuple(FOLDER_SEPARATOR.join(self.folders[: i + 1]) for i in range(len(self.folders)))


def normalize_album_name(name: str) -> str:
    """Return the NFC spelling used whenever album names are compared or split."""
    return unicodedata.normalize("NFC", name)


def _prefix_key(name: str) -> str:
    return normalize_album_name(name).casefold()


def has_album_prefix(name: str, prefix: str) -> bool:
    """True when `name` starts with `prefix`, ignoring case and NFC/NFD spelling."""
    return _prefix_key(name).startswith(_prefix_key(prefix))


def split_album_path(name: str) -> AlbumPath:
    """Split `name` at each slash into folders and a leaf title, after NFC normalization.

    A name without a slash, or with any empty segment (leading, trailing or doubled slash),
    is not split and stays a flat title.
    """
    normalized = normalize_album_name(name)
    segments = normalized.split(FOLDER_SEPARATOR)
    if len(segments) < 2 or not all(segments):
        return AlbumPath(folders=(), title=normalized)
    return AlbumPath(folders=tuple(segments[:-1]), title=segments[-1])


def parent_paths(name: str) -> tuple[str, ...]:
    """Return every joined folder path above the leaf: `Immich`, then `Immich/Travel`."""
    return split_album_path(name).parent_paths
