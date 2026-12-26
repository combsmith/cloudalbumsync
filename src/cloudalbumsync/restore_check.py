"""Pure comparison of the archive with the live Photos library for `cas restore --verify`.

ADR-0006 section 5 defines what counts as one item and how percentages are calculated. The caller
passes in everything that was read, so this module has no network, file or Photos access.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from .album_paths import AlbumPath, normalize_album_name
from .archive_manifest import MANIFEST_NAME, ArchiveManifest, ManifestAsset
from .models import PhotoSnapshotItem
from .remote_sample import is_sidecar
from .sanitizers import display_text

MAX_TEXT_ITEMS = 5


@dataclass(frozen=True, slots=True)
class FileCheck:
    """Definite answers about files on the NAS, by manifest path; other paths are not verified.

    An empty file belongs in `missing`.
    """

    present: frozenset[str]
    missing: frozenset[str]


@dataclass(frozen=True, slots=True)
class MissingItem:
    """One item that the archive cannot recover, with names as recorded (not cleaned).

    `names` holds the missing paths for files (empty if none were recorded), the keyword, the
    folder names and title of an album, and nothing for a favorite.
    """

    uuid: str
    filename: str
    names: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return the item with names that are safe to print."""
        return {
            "uuid": display_text(self.uuid),
            "filename": display_text(self.filename),
            "names": [display_text(name) for name in self.names],
        }


@dataclass(frozen=True, slots=True)
class FieldResult:
    """How much of one field can be recovered."""

    recovered: int
    missing: tuple[MissingItem, ...]
    not_verified: int
    manifest_only: int | None = None
    """Keywords only: recovered ones found in the manifest, but in no sidecar of the photo.

    Leaves out photos with a sidecar that is not verified. Supplementary; already part of
    `recovered`. None for fields without this count."""
    checked: bool = True
    """False if the field was left out of the check; every count is then 0."""

    @property
    def expected(self) -> int:
        return self.recovered + len(self.missing) + self.not_verified

    @property
    def percent(self) -> int | None:
        """Recovered share, rounded down; None when there is nothing to recover."""
        return self.recovered * 100 // self.expected if self.expected else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "expected": self.expected,
            "recovered": self.recovered,
            "missing": len(self.missing),
            "not_verified": self.not_verified,
            "percent": self.percent,
            **({} if self.manifest_only is None else {"manifest_only": self.manifest_only}),
            "missing_items": [item.to_dict() for item in self.missing],
        }


NOT_CHECKED = FieldResult(0, (), 0, checked=False)


@dataclass(frozen=True, slots=True)
class SidecarCounts:
    """Sidecars listed in the manifest, including those of photos that left the library.

    `unreadable` ones are missing, damaged or refused. The NAS gave no clear answer about those
    that are `not_verified`. `photos_without` counts photos that were archived without a sidecar.
    """

    read: int
    unreadable: int
    not_verified: int
    photos_without: int

    def to_dict(self) -> dict[str, int]:
        return {
            "read": self.read,
            "unreadable": self.unreadable,
            "not_verified": self.not_verified,
            "photos_without_sidecar": self.photos_without,
        }


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """Result per field for archived photos, and the number of live photos not archived yet.

    `archive_only` and `sidecars` are the results of `check_archive_only` and `count_sidecars`, or
    None if that was not run.
    """

    files: FieldResult
    keywords: FieldResult
    favorites: FieldResult
    albums: FieldResult
    not_archived: int
    manifest_changed_at: float
    archive_only: FieldResult | None = None
    sidecars: SidecarCounts | None = None
    sandbox: bool = False

    @property
    def complete(self) -> bool:
        """True if every checked field was fully recovered and verified."""
        return all(result.recovered == result.expected for result in self.fields.values())

    @property
    def fields(self) -> dict[str, FieldResult]:
        return {
            "files": self.files,
            "keywords": self.keywords,
            "favorites": self.favorites,
            "albums": self.albums,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "sandbox": self.sandbox,
            "manifest_changed_at": self.manifest_changed_at,
            "fields": {name: result.to_dict() for name, result in self.fields.items()},
            "archive_only": self.archive_only.to_dict() if self.archive_only else None,
            "sidecars": self.sidecars.to_dict() if self.sidecars else None,
            "not_archived": self.not_archived,
        }


@dataclass(slots=True)
class _Tally:
    """Collects the items of one field."""

    recovered: int = 0
    missing: list[MissingItem] = field(default_factory=list)
    not_verified: int = 0
    manifest_only: int | None = None

    def add_missing(self, photo: PhotoSnapshotItem, names: tuple[str, ...] = ()) -> None:
        self.missing.append(MissingItem(photo.uuid, photo.original_filename, names))

    def result(self) -> FieldResult:
        return FieldResult(
            self.recovered, tuple(self.missing), self.not_verified, self.manifest_only
        )


def compare_archive(
    manifest: ArchiveManifest,
    files: FileCheck,
    sidecar_keywords: Mapping[str, Collection[str]] | None,
    live: Mapping[str, PhotoSnapshotItem],
    *,
    unreadable: Collection[str] = (),
) -> RestoreReport:
    """Compare the archive with the live library.

    `sidecar_keywords` holds the keywords of each sidecar that was read, by manifest path. Leave
    out a sidecar that could not be read; an empty collection means that it has no keywords. Pass
    None to leave keywords out of the check. `unreadable` names the sidecars that exist but are
    damaged or refused, as opposed to those without a clear answer.
    """
    assets = {asset.uuid.upper(): asset for asset in manifest.assets}
    photos = {photo.uuid.upper(): photo for photo in live.values()}
    by_file, by_keyword = _Tally(), _Tally(manifest_only=0)
    by_favorite, by_album = _Tally(), _Tally()
    for uuid in sorted(photos.keys() & assets.keys()):
        photo, asset = photos[uuid], assets[uuid]
        _check_files(by_file, photo, asset, files)
        if sidecar_keywords is not None:
            _check_keywords(by_keyword, photo, asset, files, sidecar_keywords, unreadable)
        _check_favorite(by_favorite, photo, asset)
        _check_albums(by_album, photo, asset)
    return RestoreReport(
        files=by_file.result(),
        keywords=NOT_CHECKED if sidecar_keywords is None else by_keyword.result(),
        favorites=by_favorite.result(),
        albums=by_album.result(),
        not_archived=len(photos.keys() - assets.keys()),
        manifest_changed_at=manifest.generated_at,
    )


def count_sidecars(
    manifest: ArchiveManifest,
    files: FileCheck,
    sidecar_keywords: Mapping[str, Collection[str]],
    unreadable: Collection[str] = (),
) -> SidecarCounts:
    """Count every listed sidecar, also those of photos that are no longer in the library.

    The arguments are the same as for `compare_archive`.
    """
    listed = {rel for asset in manifest.assets for rel in asset.relpaths if is_sidecar(rel)}
    read = listed & sidecar_keywords.keys()
    failed = (listed - read) & files.missing.union(unreadable)
    return SidecarCounts(
        read=len(read),
        unreadable=len(failed),
        not_verified=len(listed) - len(read) - len(failed),
        # A photo without any recorded file is already reported as missing.
        photos_without=sum(
            bool(asset.relpaths) and not any(map(is_sidecar, asset.relpaths))
            for asset in manifest.assets
        ),
    )


def check_archive_only(
    manifest: ArchiveManifest, files: FileCheck, live: Collection[str]
) -> FieldResult:
    """Check the files of archived photos that are no longer in the library.

    No percentage includes them (ADR-0006 section 5). `live` holds the UUIDs of the library.
    """
    in_library = {uuid.upper() for uuid in live}
    tally = _Tally()
    for asset in sorted(manifest.assets, key=lambda asset: asset.uuid):
        if asset.uuid.upper() not in in_library:
            # Photos no longer knows the original name, so use the one in the archive.
            name = PurePosixPath(next(iter(asset.relpaths), "")).name
            _check_files(tally, PhotoSnapshotItem(asset.uuid, name, ""), asset, files)
    return tally.result()


def _check_files(
    tally: _Tally, photo: PhotoSnapshotItem, asset: ManifestAsset, files: FileCheck
) -> None:
    """Count the photo once: one absent file is enough to make it missing."""
    absent = tuple(sorted(files.missing.intersection(asset.relpaths)))
    if absent or not asset.relpaths:
        tally.add_missing(photo, absent)
    elif files.present.issuperset(asset.relpaths):
        tally.recovered += 1
    else:
        tally.not_verified += 1


def _check_keywords(
    tally: _Tally,
    photo: PhotoSnapshotItem,
    asset: ManifestAsset,
    files: FileCheck,
    sidecar_keywords: Mapping[str, Collection[str]],
    unreadable: Collection[str],
) -> None:
    from_manifest = _nfc_set(asset.metadata.keywords if asset.metadata else ())
    from_sidecar: set[str] = set()
    unread = unanswered = False
    for relpath in filter(is_sidecar, asset.relpaths):
        if relpath in sidecar_keywords:
            from_sidecar |= _nfc_set(sidecar_keywords[relpath])
        elif relpath not in files.missing:
            unread = True
            unanswered |= relpath not in unreadable
    for keyword in sorted(_nfc_set(photo.keywords)):
        if keyword in from_sidecar:
            tally.recovered += 1
        elif keyword in from_manifest:
            tally.recovered += 1
            if tally.manifest_only is not None and not unanswered:
                tally.manifest_only += 1
        elif unread:
            tally.not_verified += 1
        else:
            tally.add_missing(photo, (keyword,))


def _check_favorite(tally: _Tally, photo: PhotoSnapshotItem, asset: ManifestAsset) -> None:
    if not photo.favorite:
        return
    if asset.metadata is not None and asset.metadata.favorite:
        tally.recovered += 1
    else:
        tally.add_missing(photo)


def _check_albums(tally: _Tally, photo: PhotoSnapshotItem, asset: ManifestAsset) -> None:
    # Without folder details, only the titles are known, and those cannot prove a match.
    titles_only = photo.album_paths is None
    paths = photo.album_paths or tuple((name,) for name in photo.albums if titles_only)
    archived = {_album_key(album) for album in asset.metadata.albums} if asset.metadata else set()
    for path in sorted({tuple(map(normalize_album_name, path)) for path in paths}):
        if titles_only and asset.metadata is not None:
            tally.not_verified += 1
        elif path in archived:
            tally.recovered += 1
        else:
            tally.add_missing(photo, path)


def _album_key(album: AlbumPath) -> tuple[str, ...]:
    return tuple(map(normalize_album_name, (*album.folders, album.title)))


def _nfc_set(names: Iterable[str]) -> set[str]:
    return {unicodedata.normalize("NFC", name) for name in names}


def render_report(report: RestoreReport) -> str:
    """Return the text report, with up to `MAX_TEXT_ITEMS` missing items per field."""
    marker = " (SANDBOX: made-up data, not your library)" if report.sandbox else ""
    changed = datetime.fromtimestamp(report.manifest_changed_at, UTC)
    lines = [
        f"Restore check{marker}",
        f"{MANIFEST_NAME} last changed: {changed:%Y-%m-%d %H:%M} UTC "
        "(an old date is normal if nothing changed since)",
    ]
    for name, result in report.fields.items():
        lines += _render_field(name, result)
    if report.sidecars is not None:
        lines += _render_sidecars(report.sidecars)
    lines.append(
        f"Not archived yet: {report.not_archived} photo(s), not included in the percentages"
    )
    if report.archive_only is not None:
        lines += _render_archive_only(report.archive_only)
    unanswered = (report.files, report.archive_only, report.sidecars)
    if any(result and result.not_verified for result in unanswered):
        lines.append(
            "Files are not verified if the NAS gave no clear answer or the time limit was reached."
        )
    lines.append(
        "Album, keyword and favorite changes made in Photos since the last sync show as missing; "
        "run 'cas sync' first to include them."
    )
    return "\n".join(lines) + "\n"


def _render_sidecars(sidecars: SidecarCounts) -> list[str]:
    lines = [
        f"Sidecars (.xmp): {sidecars.read} read, {sidecars.unreadable} unreadable (missing, "
        f"damaged or refused), {sidecars.not_verified} not verified"
    ]
    if sidecars.photos_without:
        lines.append(
            f"Archived without a sidecar: {sidecars.photos_without} photo(s); their keywords are "
            "only in the manifest"
        )
    return lines


def _render_archive_only(result: FieldResult) -> list[str]:
    if not result.expected:
        return []
    summary = (
        f"No longer in the library: {result.expected} photo(s), {len(result.missing)} with "
        f"missing files, {result.not_verified} not verified, not included in the percentages"
    )
    return [summary, *_render_missing("files", result)]


def _render_field(name: str, result: FieldResult) -> list[str]:
    if not result.checked:
        return [f"  {name}: not checked"]
    if result.percent is None:
        return [f"  {name}: nothing to recover"]
    lines = [
        f"  {name}: {result.percent}% ({result.recovered} of {result.expected} recovered, "
        f"{len(result.missing)} missing, {result.not_verified} not verified)"
    ]
    if result.manifest_only is not None:
        lines.append(f"    of the recovered, {result.manifest_only} found only in the manifest")
    return lines + _render_missing(name, result)


def _render_missing(name: str, result: FieldResult) -> list[str]:
    lines = []
    for item in result.missing[:MAX_TEXT_ITEMS]:
        lines.append(f"    missing: {_describe(name, item)}")
    hidden = len(result.missing) - MAX_TEXT_ITEMS
    if hidden > 0:
        lines.append(f"    ... and {hidden} more (--json lists all)")
    return lines


def _describe(field_name: str, item: MissingItem) -> str:
    photo = f"{display_text(item.filename)} [{display_text(item.uuid)}]"
    names = [display_text(name) for name in item.names]
    if field_name == "files":
        return f"{photo}: {', '.join(names) or 'no files recorded'}"
    if field_name == "albums":
        return f"{photo}: {' > '.join(names)}"
    return ": ".join([photo, *names])
