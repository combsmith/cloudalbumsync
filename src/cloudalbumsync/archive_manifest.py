"""Records, builder, writer and strict reader of `cas-manifest.json` (ADR-0006).

The manifest lists every archived photo with its files, albums, keywords, favorite flag and
the names of the people in it. This module has no network, SSH or Photos access. Error messages
name the damaged field by position and never contain file content, because the names of albums,
files and people are private.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NoReturn

from ._safe_io import PinnedDir, is_timestamp
from .album_paths import AlbumPath
from .exceptions import ArchiveManifestFormatError, ArchiveManifestVersionError
from .models import PhotoSnapshotItem, SyncedAssetRecord
from .sync_db import is_valid_uuid

MANIFEST_NAME = "cas-manifest.json"
SCHEMA_VERSION = 2  # always written; version 1 can still be read
# A library of 100,000 photos needs roughly 30 to 40 MB.
MAX_MANIFEST_BYTES = 128 * 1024 * 1024
_YEAR_10000 = 253_402_300_800  # first Unix time that `datetime` cannot represent

_MANIFEST_KEYS = frozenset({"schema_version", "library_uuid", "generated_at", "assets"})
_ASSET_KEYS = frozenset(
    {"uuid", "relpaths", "apple_mod_ts", "metadata_sig", "in_library", "metadata"}
)
_METADATA_KEYS_V1 = frozenset({"albums", "keywords", "favorite"})
_METADATA_KEYS = {1: _METADATA_KEYS_V1, 2: _METADATA_KEYS_V1 | {"persons"}}  # by version
_ALBUM_KEYS = frozenset({"folders", "title"})


@dataclass(frozen=True, slots=True)
class AssetMetadata:
    """What Photos last said about a photo, with names in their own spelling.

    `persons` is None when the names are unknown or left out, which is not the same as a photo
    without named people. Version 1 has no field for them.
    """

    albums: tuple[AlbumPath, ...]
    keywords: tuple[str, ...]
    favorite: bool
    persons: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class ManifestAsset:
    """One archived photo.

    `apple_mod_ts` and `metadata_sig` are the signature of its `SyncedAssetRecord`. `metadata` is
    None when it is unknown, which is not the same as a photo without albums and keywords.
    """

    uuid: str
    relpaths: tuple[str, ...]  # exactly as rsync sent them, not normalized
    apple_mod_ts: float
    metadata_sig: str
    metadata: AssetMetadata | None
    in_library: bool = True


@dataclass(frozen=True, slots=True)
class ArchiveManifest:
    """Header fields and assets of `cas-manifest.json`; `generated_at` is Unix time."""

    library_uuid: str
    generated_at: float
    assets: tuple[ManifestAsset, ...]
    schema_version: int = SCHEMA_VERSION


def build_manifest(
    *,
    library_uuid: str,
    generated_at: float,
    synced: Iterable[SyncedAssetRecord],
    snapshot: Mapping[str, PhotoSnapshotItem],
    snapshot_ts: float,
    previous: ArchiveManifest | None,
    person_names: bool,
) -> ArchiveManifest:
    """List every synced photo and every photo of `previous`, whose files stay on the NAS.

    `snapshot_ts` is the time at which `snapshot` was saved. Every snapshot item must have
    `album_paths`. With `person_names` off, no names are kept, not even those of `previous`.
    """
    known = {} if previous is None else {asset.uuid: asset for asset in previous.assets}
    records = {record.uuid.upper(): record for record in synced}
    assets = [
        _with_snapshot(_from_record(record, known.get(uuid), snapshot_ts), snapshot.get(uuid))
        for uuid, record in records.items()
    ]
    assets += [
        _with_snapshot(replace(asset, in_library=False), snapshot.get(uuid))
        for uuid, asset in known.items()
        if uuid not in records
    ]
    if not person_names:
        assets = [_without_persons(asset) for asset in assets]
    return ArchiveManifest(library_uuid, generated_at, tuple(assets))


def merge_manifests(first: ArchiveManifest, second: ArchiveManifest) -> ArchiveManifest:
    """Return `first` plus the photos and metadata that only `second` has."""
    merged = {asset.uuid: asset for asset in second.assets}
    for asset in first.assets:
        other = merged.get(asset.uuid)
        if other is not None:
            asset = replace(asset, metadata=_merge_metadata(asset.metadata, other.metadata))
        merged[asset.uuid] = asset
    # The higher version, because version 1 cannot hold the names of a version 2 manifest.
    version = max(first.schema_version, second.schema_version)
    return replace(first, assets=tuple(merged.values()), schema_version=version)


def _merge_metadata(
    first: AssetMetadata | None, second: AssetMetadata | None
) -> AssetMetadata | None:
    """Return `first`, with what is unknown in it taken from `second`."""
    if first is None or second is None:
        return first or second
    return replace(first, persons=second.persons) if first.persons is None else first


def _without_persons(asset: ManifestAsset) -> ManifestAsset:
    if asset.metadata is None:
        return asset
    return replace(asset, metadata=replace(asset.metadata, persons=None))


def _from_record(
    record: SyncedAssetRecord, known: ManifestAsset | None, snapshot_ts: float
) -> ManifestAsset:
    """Describe a synced photo as if it is not in the snapshot."""
    metadata = None if known is None else known.metadata
    return ManifestAsset(
        uuid=record.uuid.upper(),
        relpaths=record.exported_relpaths,
        apple_mod_ts=record.apple_mod_ts,
        metadata_sig=record.metadata_sig,
        metadata=metadata,
        # A photo no snapshot has shown yet, archived after this one, was added in between.
        in_library=metadata is None and record.synced_at >= snapshot_ts,
    )


def _with_snapshot(asset: ManifestAsset, item: PhotoSnapshotItem | None) -> ManifestAsset:
    if item is None:
        return asset
    metadata = AssetMetadata(
        albums=tuple(AlbumPath(path[:-1], path[-1]) for path in item.album_paths or ()),
        keywords=item.keywords,
        favorite=item.favorite,
        persons=item.persons,
    )
    # A snapshot without names must not erase the names that an earlier manifest has.
    return replace(asset, metadata=_merge_metadata(metadata, asset.metadata), in_library=True)


def encode_manifest(manifest: ArchiveManifest) -> bytes:
    """Return the file content, with every list sorted and without duplicates.

    Equal content therefore gives equal bytes, apart from `generated_at`. Raises
    `ArchiveManifestFormatError` or `ArchiveManifestVersionError` for a manifest that
    `decode_manifest` would reject, so an unreadable file is never written.
    """
    data = _dump(_to_json(manifest)) + b"\n"
    decode_manifest(data)
    return data


def content_digest(manifest: ArchiveManifest) -> str:
    """Return the SHA-256 of everything except `generated_at`."""
    payload = _to_json(manifest)
    del payload["generated_at"]
    return hashlib.sha256(_dump(payload)).hexdigest()


def decode_manifest(data: bytes) -> ArchiveManifest:
    """Parse and check file content.

    Raises `ArchiveManifestVersionError` for an unsupported version, and
    `ArchiveManifestFormatError` for anything else that is wrong.
    """
    if len(data) > MAX_MANIFEST_BYTES:
        raise ArchiveManifestFormatError(
            f"{MANIFEST_NAME} is larger than the limit of {MAX_MANIFEST_BYTES} bytes"
        )
    try:
        raw = json.loads(
            data.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicates,
        )
    except (ValueError, RecursionError):
        # The original error can quote the file, so it is not chained.
        raise ArchiveManifestFormatError(f"{MANIFEST_NAME}: JSON is not valid") from None
    return _parse_manifest(raw)


def write_manifest(directory: PinnedDir, manifest: ArchiveManifest) -> Path:
    """Atomically replace the local manifest in `directory` (mode 0600)."""
    return directory.write_atomic(MANIFEST_NAME, encode_manifest(manifest).decode("ascii"))


def read_manifest(directory: PinnedDir) -> ArchiveManifest:
    """Read the local manifest in `directory`; `FileNotFoundError` means there is none."""
    with directory.open_bytes(MANIFEST_NAME) as handle:
        data = handle.read(MAX_MANIFEST_BYTES + 1)
    return decode_manifest(data)


def _dump(payload: dict[str, Any]) -> bytes:
    # ASCII escapes also keep file names that are not valid UTF-8 (lone surrogates).
    text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return text.encode("ascii")


def _to_json(manifest: ArchiveManifest) -> dict[str, Any]:
    assets = [_asset_to_json(asset, manifest.schema_version) for asset in manifest.assets]
    return {
        "schema_version": manifest.schema_version,
        "library_uuid": manifest.library_uuid,
        "generated_at": manifest.generated_at,
        "assets": sorted(assets, key=lambda asset: str(asset["uuid"])),
    }


def _asset_to_json(asset: ManifestAsset, version: int) -> dict[str, Any]:
    metadata = asset.metadata
    return {
        "uuid": asset.uuid.upper(),
        "relpaths": sorted(set(asset.relpaths)),
        "apple_mod_ts": float(asset.apple_mod_ts),
        "metadata_sig": asset.metadata_sig,
        "in_library": asset.in_library,
        "metadata": None if metadata is None else _metadata_to_json(metadata, version),
    }


def _metadata_to_json(metadata: AssetMetadata, version: int) -> dict[str, Any]:
    albums = sorted({(album.folders, album.title) for album in metadata.albums})
    fields: dict[str, Any] = {
        "albums": [{"folders": list(folders), "title": title} for folders, title in albums],
        "keywords": sorted(set(metadata.keywords)),
        "favorite": metadata.favorite,
    }
    if version > 1:
        fields["persons"] = None if metadata.persons is None else sorted(set(metadata.persons))
    return fields


def _parse_manifest(raw: object) -> ArchiveManifest:
    if not isinstance(raw, dict):
        _fail("manifest", "is not an object")
    # Checked first: a later version may have other fields.
    version = raw.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        _fail("schema_version", "is not a version number")
    if version not in _METADATA_KEYS:
        supported = ", ".join(map(str, _METADATA_KEYS))
        raise ArchiveManifestVersionError(
            f"{MANIFEST_NAME} has a format version that this release of CloudAlbumSync does not "
            f"support (supported: {supported})"
        )
    fields = _object(raw, "manifest", _MANIFEST_KEYS)
    generated_at = _number(fields["generated_at"], "generated_at")
    if not 0 <= generated_at < _YEAR_10000:
        _fail("generated_at", "is out of range")
    return ArchiveManifest(
        library_uuid=_uuid(fields["library_uuid"], "library_uuid"),
        generated_at=generated_at,
        assets=_parse_assets(fields["assets"], version),
        schema_version=version,
    )


def _parse_assets(raw: object, version: int) -> tuple[ManifestAsset, ...]:
    assets: list[ManifestAsset] = []
    seen: set[str] = set()
    for index, item in enumerate(_list(raw, "assets")):
        asset = _parse_asset(item, f"assets[{index}]", version)
        if asset.uuid in seen:
            _fail(f"assets[{index}].uuid", "is listed twice")
        seen.add(asset.uuid)
        assets.append(asset)
    return tuple(assets)


def _parse_asset(raw: object, where: str, version: int) -> ManifestAsset:
    fields = _object(raw, where, _ASSET_KEYS)
    metadata = fields["metadata"]
    known = metadata is not None
    return ManifestAsset(
        uuid=_uuid(fields["uuid"], f"{where}.uuid").upper(),
        relpaths=_relpaths(fields["relpaths"], f"{where}.relpaths"),
        apple_mod_ts=_number(fields["apple_mod_ts"], f"{where}.apple_mod_ts"),
        metadata_sig=_text(fields["metadata_sig"], f"{where}.metadata_sig"),
        metadata=_parse_metadata(metadata, f"{where}.metadata", version) if known else None,
        in_library=_flag(fields["in_library"], f"{where}.in_library"),
    )


def _parse_metadata(raw: object, where: str, version: int) -> AssetMetadata:
    fields = _object(raw, where, _METADATA_KEYS[version])
    albums = _list(fields["albums"], f"{where}.albums")
    persons = fields.get("persons")  # a version 1 file has no names
    return AssetMetadata(
        albums=tuple(_parse_album(a, f"{where}.albums[{i}]") for i, a in enumerate(albums)),
        keywords=_texts(fields["keywords"], f"{where}.keywords"),
        favorite=_flag(fields["favorite"], f"{where}.favorite"),
        persons=None if persons is None else _texts(persons, f"{where}.persons"),
    )


def _parse_album(raw: object, where: str) -> AlbumPath:
    fields = _object(raw, where, _ALBUM_KEYS)
    return AlbumPath(
        folders=_texts(fields["folders"], f"{where}.folders"),
        title=_text(fields["title"], f"{where}.title"),
    )


def _relpaths(raw: object, where: str) -> tuple[str, ...]:
    """Refuse only paths that could leave the archive; odd but valid names must stay readable."""
    relpaths = _texts(raw, where)
    for index, relpath in enumerate(relpaths):
        if not relpath or relpath.startswith("/") or ".." in relpath.split("/"):
            _fail(f"{where}[{index}]", "is empty, absolute or contains '..'")
    return relpaths


def _fail(where: str, problem: str) -> NoReturn:
    raise ArchiveManifestFormatError(f"{MANIFEST_NAME}: {where} {problem}")


def _reject_constant(_name: str) -> NoReturn:
    raise ValueError("NaN and Infinity are not JSON")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _object(raw: object, where: str, keys: frozenset[str]) -> dict[str, object]:
    if not isinstance(raw, dict):
        _fail(where, "is not an object")
    if raw.keys() != keys:
        _fail(where, "has missing or unknown fields")
    return raw


def _list(raw: object, where: str) -> list[object]:
    if not isinstance(raw, list):
        _fail(where, "is not a list")
    return raw


def _text(raw: object, where: str) -> str:
    if not isinstance(raw, str):
        _fail(where, "is not text")
    return raw


def _texts(raw: object, where: str) -> tuple[str, ...]:
    return tuple(_text(item, f"{where}[{i}]") for i, item in enumerate(_list(raw, where)))


def _flag(raw: object, where: str) -> bool:
    if not isinstance(raw, bool):
        _fail(where, "is not true or false")
    return raw


def _number(raw: object, where: str) -> float:
    if not isinstance(raw, (int, float)) or not is_timestamp(raw):
        _fail(where, "is not a finite number")
    return float(raw)


def _uuid(raw: object, where: str) -> str:
    text = _text(raw, where)
    # `is_valid_uuid` ignores surrounding whitespace.
    if text != text.strip() or not is_valid_uuid(text):
        _fail(where, "is not a UUID")
    return text
