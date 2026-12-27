"""Dual-mode metadata reconciler with multi-asset UUID merge and anti-loop guards."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable
from typing import Any

from .album_paths import normalize_album_name
from .ledger import ProvenanceLedger
from .models import LedgerEntry, PhotoSnapshotItem, WritebackOperation
from .sync_db import is_valid_uuid

_VIDEO_EXTS = frozenset({".mov", ".mp4", ".m4v"})
_RAW_EXTS = frozenset({".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2"})
_NAME_LIST_FIELDS = ("albums", "add_albums", "remove_albums", "keywords", "add_keywords")


def _as_bool(value: object) -> bool | None:
    """Accept real booleans and explicit "true"/"false" strings; anything else is unknown."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


def media_priority(item: dict[str, Any]) -> int:
    """Tie-breaker priority: edited still (4) > original still (3) > RAW (2) > Live video (1)."""
    path = str(item.get("originalPath", "")).lower()
    is_edited = "_edited" in path or bool(item.get("isEdited", False))
    if any(path.endswith(ext) for ext in _VIDEO_EXTS):
        return 1
    if any(path.endswith(ext) for ext in _RAW_EXTS):
        return 2
    return 4 if is_edited else 3


def compute_op_hash(
    *,
    albums_to_add: tuple[str, ...],
    albums_to_remove: tuple[str, ...],
    keywords_to_add: tuple[str, ...],
    favorite: bool | None,
) -> str:
    """Produce a deterministic order-independent hash covering every write-back field."""
    raw = json.dumps(
        {
            "add_albums": sorted(albums_to_add),
            "rem_albums": sorted(albums_to_remove),
            "add_kw": sorted(keywords_to_add),
            "fav": favorite,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _single_field_writes(op: WritebackOperation) -> list[WritebackOperation]:
    def write(
        *,
        albums: tuple[str, ...] = (),
        keywords: tuple[str, ...] = (),
        favorite: bool | None = None,
    ) -> WritebackOperation:
        return WritebackOperation(
            uuid=op.uuid,
            op_hash=compute_op_hash(
                albums_to_add=albums,
                albums_to_remove=(),
                keywords_to_add=keywords,
                favorite=favorite,
            ),
            albums_to_add=albums,
            keywords_to_add=keywords,
            favorite=favorite,
            source_assets=op.source_assets,
        )

    writes = [write(albums=(album,)) for album in op.albums_to_add]
    if op.favorite is not None:
        writes.append(write(favorite=op.favorite))
    if op.keywords_to_add:
        writes.append(write(keywords=op.keywords_to_add))
    return writes


def split_operation(op: WritebackOperation) -> list[WritebackOperation]:
    """Split `op` into one write per added album, one for the favorite and one for the keywords.

    Album removals are left out: PhotoKit runs them separately. An operation that is already a
    single write is returned as it is, so it keeps its hash.
    """
    writes = _single_field_writes(op)
    return [op] if len(writes) == 1 and not op.albums_to_remove else writes


def entry_write_keys(entry: LedgerEntry) -> set[tuple[str, str]]:
    """Return the `(uuid, op_hash)` key of `entry` and of every single write it covers.

    Earlier versions recorded several fields under one combined hash. That hash changes as soon as
    the asset gains another change, so the fields have to be recognized on their own.
    """
    covered = WritebackOperation(
        uuid=entry.uuid,
        op_hash=entry.op_hash,
        albums_to_add=entry.albums_added,
        keywords_to_add=entry.keywords_added,
        favorite=entry.favorite,
    )
    writes = _single_field_writes(covered)
    return {(entry.uuid, entry.op_hash)} | {(write.uuid, write.op_hash) for write in writes}


def _is_name_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def has_valid_name_lists(rec: dict[str, Any]) -> bool:
    """True if every album and keyword field is missing, null or a list of strings."""
    return all(rec.get(key) is None or _is_name_list(rec[key]) for key in _NAME_LIST_FIELDS)


def reconcile_operations(
    asset_records: list[dict[str, Any]],
    *,
    ledger: ProvenanceLedger,
    snapshot: dict[str, PhotoSnapshotItem] | None = None,
    tombstones: set[tuple[str, str, str]] | None = None,
    quarantined_ops: set[str] | None = None,
    conflict_policy: str = "fill_empty_only",
    unverified_albums: Collection[str] = frozenset(),
    suppress_removals: bool = False,
) -> list[WritebackOperation]:
    """Collapse multi-asset Apple UUID records into safe, idempotent write-back operations.

    Album names in `unverified_albums` had membership that could not be read reliably from
    Immich; no operation removes any asset from them (fail closed). `suppress_removals` extends
    that to every album, for runs that did not read all of Immich.

    A record without valid name lists is skipped as a whole. It may have named an album that
    should stay, so no album removal is planned for its photo either.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    malformed_uuids: set[str] = set()
    for rec in asset_records:
        uid = str(rec.get("uuid", "")).strip().upper()
        if not is_valid_uuid(uid):
            continue
        if not has_valid_name_lists(rec):
            malformed_uuids.add(uid)
            continue
        grouped.setdefault(uid, []).append(rec)

    active_tombstones = tombstones if tombstones is not None else ledger.load_tombstones()
    known_snapshot = snapshot if snapshot is not None else ledger.load_confirmed_snapshot()
    quarantined = quarantined_ops or set()
    written_map = ledger.bridge_written_albums()
    operations: list[WritebackOperation] = []

    for uid in sorted(grouped):
        op = _build_uuid_operation(
            uid,
            grouped[uid],
            ledger=ledger,
            existing=known_snapshot.get(uid),
            tombstones=active_tombstones,
            written_albums=written_map.get(uid, {}),
            conflict_policy=conflict_policy,
            unverified_albums=unverified_albums,
            suppress_removals=suppress_removals or uid in malformed_uuids,
        )
        if op is None:
            continue
        if f"{op.uuid}:{op.op_hash}" in quarantined:
            continue
        operations.append(op)
    return operations


def _nfc_names(names: Iterable[str]) -> frozenset[str]:
    return frozenset(normalize_album_name(name) for name in names)


def _listed_names(rec: dict[str, Any], *keys: str) -> list[str]:
    """Return the names listed under `keys`; a missing or null list counts as empty."""
    return [str(name) for key in keys for name in rec.get(key) or ()]


def _merge_album_changes(
    records: list[dict[str, Any]], *, ledger: ProvenanceLedger
) -> tuple[set[str], set[str]]:
    """Apply the album changes in record order, so the last change to each album wins.

    Returns the wanted managed albums and the NFC names of the albums to remove. Within one record,
    `remove_albums` comes after the adds.
    """
    wanted: set[str] = set()
    removed_nfc: set[str] = set()
    for rec in records:
        added = {
            a for a in _listed_names(rec, "albums", "add_albums") if ledger.is_managed_album(a)
        }
        removed = _nfc_names(_listed_names(rec, "remove_albums"))
        removed_nfc = (removed_nfc - _nfc_names(added)) | removed
        wanted = {a for a in wanted | added if normalize_album_name(a) not in removed}
    return wanted, removed_nfc


def _build_uuid_operation(
    uid: str,
    records: list[dict[str, Any]],
    *,
    ledger: ProvenanceLedger,
    existing: PhotoSnapshotItem | None,
    tombstones: set[tuple[str, str, str]],
    written_albums: dict[str, str],
    conflict_policy: str,
    unverified_albums: Collection[str],
    suppress_removals: bool,
) -> WritebackOperation | None:
    desired_albums, requested_remove_nfc = _merge_album_changes(records, ledger=ledger)
    desired_keywords: set[str] = set()
    source_ids: list[str] = []

    for rec in records:
        source_id = rec.get("asset_id") or rec.get("immich_asset_id")
        if source_id:
            source_ids.append(str(source_id))
        desired_keywords.update(
            k
            for k in _listed_names(rec, "keywords", "add_keywords")
            if ledger.is_managed_keyword(k)
        )
    # Delta records name only changes, so an album they leave out is not a removal.
    has_declarative_albums = any(rec.get("albums") is not None for rec in records)

    # Compare album names in NFC (Photos may return NFD); planned names keep their own spelling.
    existing_albums_nfc = _nfc_names(existing.albums) if existing else frozenset()
    desired_albums_nfc = _nfc_names(desired_albums)
    unverified_nfc = _nfc_names(unverified_albums)
    existing_keywords = set(existing.keywords) if existing else set()
    albums_to_add = tuple(
        sorted(
            a
            for a in desired_albums
            if normalize_album_name(a) not in existing_albums_nfc
            and (uid, "album", normalize_album_name(a)) not in tombstones
            and (uid, "album", a) not in tombstones
        )
    )
    keywords_to_add = tuple(
        sorted(
            k
            for k in desired_keywords
            if k not in existing_keywords and (uid, "keyword", k) not in tombstones
        )
    )
    albums_to_remove = tuple(
        sorted(
            a
            for a in written_albums
            if not suppress_removals
            and ledger.is_managed_album(a)
            and (
                normalize_album_name(a) in requested_remove_nfc
                or (has_declarative_albums and normalize_album_name(a) not in desired_albums_nfc)
            )
            and normalize_album_name(a) not in unverified_nfc
            and (existing is None or normalize_album_name(a) in existing_albums_nfc)
        )
    )
    album_ids_to_remove = {a: written_albums[a] for a in albums_to_remove if written_albums.get(a)}
    favorite = _resolve_scalar_favorite(records, existing=existing, conflict_policy=conflict_policy)

    if not albums_to_add and not albums_to_remove and not keywords_to_add and favorite is None:
        return None

    op_hash = compute_op_hash(
        albums_to_add=albums_to_add,
        albums_to_remove=albums_to_remove,
        keywords_to_add=keywords_to_add,
        favorite=favorite,
    )
    return WritebackOperation(
        uuid=uid,
        op_hash=op_hash,
        albums_to_add=albums_to_add,
        albums_to_remove=albums_to_remove,
        album_ids_to_remove=album_ids_to_remove,
        keywords_to_add=keywords_to_add,
        favorite=favorite,
        source_assets=tuple(sorted(set(source_ids))),
    )


def _resolve_scalar_favorite(
    records: list[dict[str, Any]],
    *,
    existing: PhotoSnapshotItem | None,
    conflict_policy: str,
) -> bool | None:
    candidates = [rec for rec in records if _as_bool(rec.get("favorite")) is not None]
    if not candidates:
        return None
    winner = max(
        candidates,
        key=lambda rec: (str(rec.get("updatedAt", "")), media_priority(rec)),
    )
    desired = bool(_as_bool(winner.get("favorite")))
    # Without a snapshot entry the photo may still be a favorite, so never clear it here.
    if conflict_policy == "fill_empty_only" and not desired:
        return None
    if existing is not None and existing.favorite == desired:
        return None
    return desired


def serialize_operations_payload(ops: list[WritebackOperation]) -> str:
    """Serialize batch operations cleanly for temporary 0600 JSON handoff to JXA."""
    return json.dumps([op.to_dict() for op in ops], indent=2, sort_keys=True)
