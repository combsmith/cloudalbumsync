"""Format, writer, digest and strict reader of `cas-manifest.json` (ADR-0006, #129)."""

from __future__ import annotations

import dataclasses
import json
import stat
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.album_paths import AlbumPath
from cloudalbumsync.archive_manifest import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    SCHEMA_VERSION,
    ArchiveManifest,
    AssetMetadata,
    ManifestAsset,
    build_manifest,
    content_digest,
    decode_manifest,
    encode_manifest,
    merge_manifests,
    read_manifest,
    write_manifest,
)
from cloudalbumsync.exceptions import (
    ArchiveManifestError,
    ArchiveManifestFormatError,
    ArchiveManifestVersionError,
    CloudAlbumSyncError,
)
from cloudalbumsync.models import PhotoSnapshotItem, SyncedAssetRecord

LIBRARY = "AAAAAAAA-0000-4000-8000-000000000000"
U1 = "00000000-0000-4000-8000-000000000001"
U2 = "00000000-0000-4000-8000-000000000002"
NOW = 1_800_000_000.5
SECRET = "Private-Family-Name"

ALPS = AlbumPath(("Immich", "Travel"), "2026-Alps")
PETS = AlbumPath((), "Pets")
PEOPLE = ("Avery Example", "Robin Sample")
V1_FILE = Path(__file__).parent / "fixtures" / "manifests" / "cas-manifest-v1.json"


def asset(uuid: str = U1, **changes: Any) -> ManifestAsset:
    """Build an asset whose lists are already in the order the writer uses."""
    base = ManifestAsset(
        uuid=uuid,
        relpaths=("2026/12/23/IMG_0001_00000000.HEIC", "2026/12/23/IMG_0001_00000000.HEIC.xmp"),
        apple_mod_ts=1_700_000_000.25,
        metadata_sig="0123456789abcdef0123456789abcdef",
        metadata=AssetMetadata((PETS, ALPS), ("dog", "snow"), favorite=True, persons=PEOPLE),
    )
    return dataclasses.replace(base, **changes)


def manifest(*assets: ManifestAsset, generated_at: float = NOW) -> ArchiveManifest:
    return ArchiveManifest(library_uuid=LIBRARY, generated_at=generated_at, assets=assets)


def round_trip(value: ArchiveManifest) -> ArchiveManifest:
    return decode_manifest(encode_manifest(value))


def with_albums(*albums: AlbumPath) -> ManifestAsset:
    return asset(metadata=AssetMetadata(albums=albums, keywords=(), favorite=False))


# --- records and round trips -------------------------------------------------------------------


def test_round_trip_keeps_every_field() -> None:
    original = manifest(asset(U1), asset(U2, in_library=False))
    restored = round_trip(original)
    assert restored == original
    assert restored.schema_version == SCHEMA_VERSION == 2
    assert [a.in_library for a in restored.assets] == [True, False]


def test_empty_manifest_round_trips() -> None:
    assert round_trip(manifest()) == manifest()


def test_records_are_immutable() -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        manifest().library_uuid = "x"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        asset().in_library = False  # type: ignore[misc]


def test_unknown_metadata_differs_from_empty_metadata() -> None:
    unknown = manifest(asset(metadata=None))
    empty = manifest(asset(metadata=AssetMetadata(albums=(), keywords=(), favorite=False)))
    assert round_trip(unknown).assets[0].metadata is None
    assert round_trip(empty).assets[0].metadata == AssetMetadata((), (), False)
    assert content_digest(unknown) != content_digest(empty)


@pytest.mark.parametrize(
    "name",
    [
        "AC/DC",
        "/",
        "\"double\" and 'single'",
        "Family 👨‍👩‍👧 🏔️",
        unicodedata.normalize("NFD", "Zürich é"),
        unicodedata.normalize("NFC", "Zürich é"),
        "back\\slash\ttab\nnewline",
        "",
    ],
)
def test_names_survive_unchanged(name: str) -> None:
    metadata = AssetMetadata(
        albums=(AlbumPath((name, "Sub"), name),), keywords=(name,), favorite=False
    )
    assert round_trip(manifest(asset(metadata=metadata))).assets[0].metadata == metadata


def test_a_slash_in_a_title_is_not_a_folder() -> None:
    in_title = manifest(with_albums(AlbumPath((), "Trips/Alps")))
    in_folder = manifest(with_albums(AlbumPath(("Trips",), "Alps")))
    assert round_trip(in_title) == in_title
    assert round_trip(in_folder) == in_folder
    assert content_digest(in_title) != content_digest(in_folder)


@pytest.mark.parametrize(
    "relpath",
    [
        "2026/a\\..\\b.jpg",
        "2026/line\nbreak\x07.jpg",
        "2026/not-utf8-\udcff.jpg",
        unicodedata.normalize("NFD", "2026/Zürich.jpg"),
        "2026/..hidden/IMG..jpg",
    ],
)
def test_unusual_but_valid_file_names_are_kept(relpath: str) -> None:
    assert round_trip(manifest(asset(relpaths=(relpath,)))).assets[0].relpaths == (relpath,)


def test_unbound_signature_is_valid() -> None:
    # `_resolve_bound_signature` in transfer.py stores this pair when it has no signature.
    unbound = manifest(asset(apple_mod_ts=-1.0, metadata_sig=""))
    assert round_trip(unbound) == unbound


# --- writer and digest -------------------------------------------------------------------------


def test_same_content_gives_same_bytes_in_any_order() -> None:
    first = manifest(asset(U1), asset(U2))
    shuffled_metadata = AssetMetadata(
        (ALPS, PETS, ALPS), ("snow", "dog", "snow"), True, (*PEOPLE[::-1], PEOPLE[0])
    )
    second = manifest(
        *(
            asset(uuid, relpaths=asset().relpaths[::-1], metadata=shuffled_metadata)
            for uuid in (U2, U1)
        )
    )
    assert encode_manifest(first) == encode_manifest(second)
    assert content_digest(first) == content_digest(second)


def test_asset_uuid_case_does_not_change_the_content() -> None:
    mixed = "abcdef00-0000-4000-8000-00000000000a"
    assert encode_manifest(manifest(asset(mixed))) == encode_manifest(
        manifest(asset(mixed.upper()))
    )
    assert round_trip(manifest(asset(mixed))).assets[0].uuid == mixed.upper()


def test_only_generated_at_is_left_out_of_the_digest() -> None:
    early, late = manifest(asset()), manifest(asset(), generated_at=NOW + 60)
    early_json, late_json = (json.loads(encode_manifest(m)) for m in (early, late))
    assert early_json.pop("generated_at") != late_json.pop("generated_at")
    assert early_json == late_json
    assert content_digest(early) == content_digest(late)


@pytest.mark.parametrize(
    "changed",
    [
        dataclasses.replace(manifest(asset()), library_uuid=U2),
        manifest(),
        manifest(asset(U2)),
        manifest(asset(relpaths=("other.jpg",))),
        manifest(asset(apple_mod_ts=1.0)),
        manifest(asset(metadata_sig="other")),
        manifest(asset(in_library=False)),
        manifest(asset(metadata=AssetMetadata((ALPS, PETS), ("dog", "snow"), False, PEOPLE))),
        manifest(asset(metadata=AssetMetadata((ALPS, PETS), ("dog",), True, PEOPLE))),
        manifest(asset(metadata=AssetMetadata((ALPS,), ("dog", "snow"), True, PEOPLE))),
        manifest(asset(metadata=AssetMetadata((ALPS, PETS), ("dog", "snow"), True, PEOPLE[:1]))),
        manifest(asset(metadata=AssetMetadata((ALPS, PETS), ("dog", "snow"), True, ()))),
        manifest(asset(metadata=AssetMetadata((ALPS, PETS), ("dog", "snow"), True, None))),
    ],
)
def test_every_other_field_changes_the_digest(changed: ArchiveManifest) -> None:
    assert content_digest(changed) != content_digest(manifest(asset()))


@pytest.mark.parametrize(
    "invalid",
    [
        manifest(asset(relpaths=("/abs.jpg",))),
        manifest(asset(apple_mod_ts=float("nan"))),
        manifest(asset(), asset()),
        dataclasses.replace(manifest(), library_uuid="nope"),
    ],
)
def test_writer_refuses_what_the_reader_would_reject(invalid: ArchiveManifest) -> None:
    with pytest.raises(ArchiveManifestFormatError):
        encode_manifest(invalid)


# --- strict reader -----------------------------------------------------------------------------


def damaged(change: Callable[[dict[str, Any]], object]) -> bytes:
    """Encode a valid manifest, then apply `change` to its JSON object."""
    raw = json.loads(encode_manifest(manifest(asset())))
    change(raw)
    return json.dumps(raw).encode()


def set_asset(key: str, value: object) -> Callable[[dict[str, Any]], object]:
    return lambda raw: raw["assets"][0].update({key: value})


def set_metadata(key: str, value: object) -> Callable[[dict[str, Any]], object]:
    return lambda raw: raw["assets"][0]["metadata"].update({key: value})


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"{",
        b'{"title": "' + SECRET.encode(),
        SECRET.encode() + b"\xff",
        b"[" * 200_000,
        b'{"schema_version": ' + b"9" * 5000 + b"}",
        b"[]",
        b"null",
        b"{}",
        b'{"schema_version":1,"schema_version":1}',
    ],
)
def test_reader_rejects_what_is_not_a_json_object(data: bytes) -> None:
    with pytest.raises(ArchiveManifestFormatError) as caught:
        decode_manifest(data)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    ("change", "where"),
    [
        (lambda raw: raw.update(schema_version="1"), "schema_version"),
        (lambda raw: raw.update(schema_version=True), "schema_version"),
        (lambda raw: raw.update(schema_version=1.0), "schema_version"),
        (lambda raw: raw.update(schema_version=0), "schema_version"),
        (lambda raw: raw.pop("schema_version"), "schema_version"),
        (lambda raw: raw.pop("library_uuid"), "manifest"),
        (lambda raw: raw.update({SECRET: 1}), "manifest"),
        (lambda raw: raw.update(library_uuid=SECRET), "library_uuid"),
        (lambda raw: raw.update(library_uuid=7), "library_uuid"),
        (lambda raw: raw.update(generated_at="2026-12-26"), "generated_at"),
        (lambda raw: raw.update(generated_at=float("nan")), "JSON"),
        (lambda raw: raw.update(generated_at=float("inf")), "JSON"),
        (lambda raw: raw.update(generated_at=-1), "generated_at"),
        (lambda raw: raw.update(generated_at=1e300), "generated_at"),
        (lambda raw: raw.update(assets={}), "assets"),
        (lambda raw: raw.update(assets=[SECRET]), "assets[0]"),
        (lambda raw: raw["assets"].append(raw["assets"][0]), "assets[1].uuid"),
        (lambda raw: raw["assets"][0].pop("in_library"), "assets[0]"),
        (set_asset(SECRET, 1), "assets[0]"),
        (set_asset("uuid", SECRET), "assets[0].uuid"),
        (set_asset("uuid", U1 + "\n"), "assets[0].uuid"),
        (set_asset("uuid", None), "assets[0].uuid"),
        (set_asset("relpaths", SECRET), "assets[0].relpaths"),
        (set_asset("relpaths", [1]), "assets[0].relpaths[0]"),
        (set_asset("relpaths", [""]), "assets[0].relpaths[0]"),
        (set_asset("relpaths", ["ok.jpg", f"/{SECRET}.jpg"]), "assets[0].relpaths[1]"),
        (set_asset("relpaths", [f"../{SECRET}.jpg"]), "assets[0].relpaths[0]"),
        (set_asset("relpaths", [f"2026/../{SECRET}.jpg"]), "assets[0].relpaths[0]"),
        (set_asset("relpaths", [f"{SECRET}/.."]), "assets[0].relpaths[0]"),
        (set_asset("apple_mod_ts", SECRET), "assets[0].apple_mod_ts"),
        (set_asset("apple_mod_ts", True), "assets[0].apple_mod_ts"),
        (set_asset("metadata_sig", None), "assets[0].metadata_sig"),
        (set_asset("in_library", 1), "assets[0].in_library"),
        (set_asset("metadata", []), "assets[0].metadata"),
        (set_metadata("favorite", None), "assets[0].metadata.favorite"),
        (set_metadata("keywords", SECRET), "assets[0].metadata.keywords"),
        (set_metadata("keywords", [None]), "assets[0].metadata.keywords[0]"),
        (set_metadata("persons", SECRET), "assets[0].metadata.persons"),
        (set_metadata("persons", [SECRET, 1]), "assets[0].metadata.persons[1]"),
        (lambda raw: raw["assets"][0]["metadata"].pop("persons"), "assets[0].metadata"),
        (lambda raw: raw.update(schema_version=1), "assets[0].metadata"),
        (set_metadata("albums", None), "assets[0].metadata.albums"),
        (set_metadata("albums", [f"Trips/{SECRET}"]), "assets[0].metadata.albums[0]"),
        (
            set_metadata("albums", [{"folders": SECRET, "title": "x"}]),
            "assets[0].metadata.albums[0].folders",
        ),
        (
            set_metadata("albums", [{"folders": [], "title": 3}]),
            "assets[0].metadata.albums[0].title",
        ),
    ],
)
def test_reader_names_the_damaged_field_without_its_content(
    change: Callable[[dict[str, Any]], object], where: str
) -> None:
    with pytest.raises(ArchiveManifestFormatError) as caught:
        decode_manifest(damaged(change))
    message = str(caught.value)
    assert f"{where} " in message
    assert SECRET not in message


def test_version_1_file_is_read_with_unknown_names() -> None:
    data = V1_FILE.read_bytes()
    restored = decode_manifest(data)
    assert restored.schema_version == 1
    first, second, third = restored.assets
    assert first.metadata == AssetMetadata((PETS, ALPS), ("dog", "snow"), True, None)
    assert second.metadata == AssetMetadata((PETS,), ("garden",), True, None)
    assert third.metadata is None
    assert [a.in_library for a in restored.assets] == [True, False, False]
    # Written back unchanged as version 1; the same content as version 2 has another digest.
    assert encode_manifest(restored) == data
    upgraded = dataclasses.replace(restored, schema_version=SCHEMA_VERSION)
    assert content_digest(upgraded) != content_digest(restored)


@pytest.mark.parametrize("value", [None, [], [SECRET]])
def test_version_1_file_with_names_is_damaged(value: object) -> None:
    raw = json.loads(V1_FILE.read_bytes())
    raw["assets"][0]["metadata"]["persons"] = value
    with pytest.raises(ArchiveManifestFormatError, match=r"assets\[0\]\.metadata ") as caught:
        decode_manifest(json.dumps(raw).encode())
    assert SECRET not in str(caught.value)


def test_unknown_names_are_null_and_differ_from_nobody() -> None:
    def written(persons: tuple[str, ...] | None) -> object:
        data = encode_manifest(manifest(asset(metadata=AssetMetadata((), (), False, persons))))
        assert decode_manifest(data).assets[0].metadata == AssetMetadata((), (), False, persons)
        return json.loads(data)["assets"][0]["metadata"]["persons"]

    assert written(None) is None
    assert written(()) == []
    assert written(PEOPLE) == list(PEOPLE)


@pytest.mark.parametrize("version", [3, 9731])
def test_unsupported_version_is_told_apart_from_damage(version: int) -> None:
    # A later version may have any other fields, so the version is checked before them.
    with pytest.raises(ArchiveManifestVersionError) as caught:
        decode_manifest(json.dumps({"schema_version": version, "new": SECRET}).encode())
    assert not isinstance(caught.value, ArchiveManifestFormatError)
    assert SECRET not in str(caught.value)
    assert "9731" not in str(caught.value)
    assert "supported: 1, 2" in str(caught.value)


def test_errors_share_a_base_that_the_cli_prints() -> None:
    assert issubclass(ArchiveManifestError, CloudAlbumSyncError)
    assert issubclass(ArchiveManifestFormatError, ArchiveManifestError)
    assert issubclass(ArchiveManifestVersionError, ArchiveManifestError)


def test_size_limit_is_exact_for_reader_and_writer() -> None:
    assert MAX_MANIFEST_BYTES >= 128 * 1024 * 1024
    data = encode_manifest(manifest(asset()))
    limit = "cloudalbumsync.archive_manifest.MAX_MANIFEST_BYTES"
    with patch(limit, len(data)):
        assert decode_manifest(data) == manifest(asset())
    with patch(limit, len(data) - 1):
        with pytest.raises(ArchiveManifestFormatError, match="larger than"):
            decode_manifest(data)
        with pytest.raises(ArchiveManifestFormatError, match="larger than"):
            encode_manifest(manifest(asset()))


# --- local file --------------------------------------------------------------------------------


def test_local_file_is_private_and_round_trips(tmp_path: Path) -> None:
    with PinnedDir(tmp_path) as directory:
        path = write_manifest(directory, manifest(asset()))
        assert read_manifest(directory) == manifest(asset())
    assert path == tmp_path / MANIFEST_NAME == tmp_path / "cas-manifest.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_bytes() == encode_manifest(manifest(asset()))


def test_invalid_manifest_does_not_replace_the_local_file(tmp_path: Path) -> None:
    with PinnedDir(tmp_path) as directory:
        write_manifest(directory, manifest(asset()))
        with pytest.raises(ArchiveManifestFormatError):
            write_manifest(directory, manifest(asset(relpaths=("../x.jpg",))))
        assert read_manifest(directory) == manifest(asset())


def test_oversized_local_file_is_rejected(tmp_path: Path) -> None:
    (tmp_path / MANIFEST_NAME).write_bytes(b" " * 100)
    with (
        PinnedDir(tmp_path) as directory,
        patch("cloudalbumsync.archive_manifest.MAX_MANIFEST_BYTES", 10),
        pytest.raises(ArchiveManifestFormatError, match="larger than"),
    ):
        read_manifest(directory)


def test_missing_local_file_is_not_reported_as_damaged(tmp_path: Path) -> None:
    with PinnedDir(tmp_path) as directory, pytest.raises(FileNotFoundError):
        read_manifest(directory)


# --- building and merging (#131) ---------------------------------------------------------------

SNAPSHOT_TS = 1000.0


def build(
    *synced: SyncedAssetRecord,
    snapshot: dict[str, PhotoSnapshotItem] | None = None,
    previous: ArchiveManifest | None = None,
    person_names: bool = True,
) -> dict[str, ManifestAsset]:
    built = build_manifest(
        library_uuid=LIBRARY,
        generated_at=NOW,
        synced=synced,
        snapshot=snapshot or {},
        snapshot_ts=SNAPSHOT_TS,
        previous=previous,
        person_names=person_names,
    )
    assert built.schema_version == SCHEMA_VERSION
    assert round_trip(built).library_uuid == LIBRARY
    return {a.uuid: a for a in built.assets}


def record(uuid: str = U1, *, synced_at: float = SNAPSHOT_TS - 1) -> SyncedAssetRecord:
    return SyncedAssetRecord(uuid, 2.0, "new", ("new.heic",), synced_at)


def test_build_takes_files_from_the_record_and_metadata_from_the_snapshot() -> None:
    item = PhotoSnapshotItem(
        uuid=U1,
        original_filename="",
        date="",
        keywords=("snow",),
        favorite=True,
        album_paths=(("Immich", "Travel", "2026-Alps"), ("Pets",)),
        persons=PEOPLE,
    )
    built = build(record(), snapshot={U1: item}, previous=manifest(asset(in_library=False)))
    metadata = AssetMetadata((ALPS, PETS), ("snow",), favorite=True, persons=PEOPLE)
    assert built == {U1: ManifestAsset(U1, ("new.heic",), 2.0, "new", metadata)}


def test_build_marks_a_photo_missing_from_a_later_snapshot_as_gone() -> None:
    known = asset().metadata
    gone = build(record(), previous=manifest(asset(), asset(U2)))
    assert [(a.metadata, a.in_library) for a in gone.values()] == [(known, False)] * 2
    # Archived before the snapshot and never seen: it left the library before the upgrade.
    assert not build(record())[U1].in_library


@pytest.mark.parametrize("previous", [None, manifest(asset(metadata=None))])
def test_build_keeps_a_photo_added_after_the_snapshot_in_the_library(
    previous: ArchiveManifest | None,
) -> None:
    built = build(record(synced_at=SNAPSHOT_TS), previous=previous)[U1]
    assert (built.metadata, built.in_library) == (None, True)


def test_merge_prefers_the_first_manifest_but_keeps_known_metadata() -> None:
    first = manifest(asset(U1, metadata=None, metadata_sig="first"))
    second = manifest(asset(U1, metadata_sig="second"), asset(U2))
    merged = {a.uuid: a for a in merge_manifests(first, second).assets}
    assert merged == {U1: asset(U1, metadata_sig="first"), U2: asset(U2)}


# --- person names (#196) -----------------------------------------------------------------------


def persons_of(assets: dict[str, ManifestAsset]) -> dict[str, tuple[str, ...] | None]:
    return {uuid: a.metadata.persons for uuid, a in assets.items() if a.metadata is not None}


@pytest.mark.parametrize(
    ("recorded", "expected"), [(None, PEOPLE), ((), ()), (("Kim Placeholder",),) * 2]
)
def test_build_keeps_earlier_names_only_while_the_snapshot_has_none(
    recorded: tuple[str, ...] | None, expected: tuple[str, ...]
) -> None:
    # U1 is archived; U2 is known only from the earlier manifest, but is back in the library.
    snapshot = {
        uuid: PhotoSnapshotItem(uuid, "", "", keywords=("new",), album_paths=(), persons=recorded)
        for uuid in (U1, U2)
    }
    built = build(record(), snapshot=snapshot, previous=manifest(asset(), asset(U2)))
    metadata = AssetMetadata((), ("new",), False, expected)
    assert [a.metadata for a in built.values()] == [metadata, metadata]


@pytest.mark.parametrize("previous", [None, manifest(asset(metadata=None))])
def test_build_without_any_names_leaves_them_unknown(previous: ArchiveManifest | None) -> None:
    item = PhotoSnapshotItem(U1, "", "", album_paths=())
    assert persons_of(build(record(), snapshot={U1: item}, previous=previous)) == {U1: None}


def test_build_drops_every_name_when_told_to() -> None:
    gone = "00000000-0000-4000-8000-000000000003"
    unknown = "00000000-0000-4000-8000-000000000004"
    snapshot = {
        U1: PhotoSnapshotItem(U1, "", "", album_paths=(), persons=PEOPLE),
        U2: PhotoSnapshotItem(U2, "", "", album_paths=(), persons=()),
    }
    previous = manifest(*(asset(u) for u in (U1, U2, gone)), asset(unknown, metadata=None))
    built = build(record(), snapshot=snapshot, previous=previous, person_names=False)
    assert persons_of(built) == {U1: None, U2: None, gone: None}
    assert built[unknown].metadata is None
    # Nothing else is lost with the names.
    assert built[gone].metadata == AssetMetadata((PETS, ALPS), ("dog", "snow"), True, None)


def test_merge_fills_in_names_that_only_the_second_manifest_has() -> None:
    own = AssetMetadata((), ("own",), False)
    old = dataclasses.replace(manifest(asset(metadata=own), asset(U2)), schema_version=1)
    merged = merge_manifests(old, manifest(asset(), asset(U2, metadata=None)))
    assert [a.metadata for a in merged.assets] == [
        dataclasses.replace(own, persons=PEOPLE),
        asset().metadata,
    ]
    assert merged.schema_version == SCHEMA_VERSION  # version 1 has no field for the names


@pytest.mark.parametrize("persons", [(), ("Kim Placeholder",)])
def test_merge_keeps_known_names_of_the_first_manifest(persons: tuple[str, ...]) -> None:
    own = AssetMetadata((), (), False, persons)
    for other in (asset(), asset(metadata=None)):
        merged = merge_manifests(manifest(asset(metadata=own)), manifest(other))
        assert merged.assets[0].metadata == own
