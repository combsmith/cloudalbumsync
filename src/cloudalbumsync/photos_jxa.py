"""Hybrid JXA batch applier, PhotoKit removal helper runner, and PhotosDB snapshot."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, resolve_trusted_binary
from .album_paths import FOLDER_SEPARATOR, normalize_album_name, split_album_path
from .exceptions import MetadataBridgeError, TCCPermissionError, UnsafePathError
from .ledger import (
    APPLIED_STATE_FILE,
    LEDGER_FILE,
    REMOVED_STATE_FILE,
    ProvenanceLedger,
    _latest_entries_by_op,
)
from .models import (
    AppConfig,
    LedgerEntry,
    MirrorAlbum,
    MirrorPhoto,
    MirrorSnapshot,
    PhotoSnapshotItem,
    WritebackOperation,
)
from .reconciler import entry_write_keys, split_operation
from .swift_helper import SwiftHelper, compile_swift_helper

SNAPSHOT_FILE = "photos_snapshot.json"
SNAPSHOT_SHA_FILE = "photos_snapshot.sha256"
SNAPSHOT_TIMEOUT_SECONDS = 1800.0

# `AlbumRemoveHelper.swift` exits 2 (bad request) and 3 (no permission) before any change.
HELPER_UNCHANGED_EXIT_CODES = frozenset({2, 3})

# Zero interpolated user data: payload path is passed strictly via argv[0].
JXA_APPLY_SCRIPT = r"""
ObjC.import("Foundation");

function readJson(path) {
  var data = $.NSData.dataWithContentsOfFile(path);
  if (!data) { throw new Error("Unable to read payload: " + path); }
  var str = $.NSString.alloc.initWithDataEncoding(data, $.NSUTF8StringEncoding);
  return JSON.parse(ObjC.unwrap(str));
}

// Exact NFC match (Photos `whose` ignores case). Elements are returned by id because index
// specifiers shift when a new album or folder is created.
function childrenNamed(collection, name) {
  var names = collection.name() || [];
  var ids = collection.id() || [];
  if (names.length !== ids.length) { throw new Error("Photos albums changed during lookup"); }
  var wanted = name.normalize("NFC");
  var found = [];
  for (var i = 0; i < names.length; i++) {
    if (String(names[i]).normalize("NFC") === wanted) { found.push(collection.byId(ids[i])); }
  }
  return found;
}

function isMissingObject(err) {
  return err.errorNumber === -1728 || err.errorNumber === -1719;
}

// Only "no such object" means missing; any other error is reported instead of risking a duplicate.
function existingById(collection, id) {
  try {
    var element = collection.byId(id);
    return element.exists() ? element : null;
  } catch (err) {
    if (isMissingObject(err)) { return null; }
    throw err;
  }
}

function isTopLevel(folder) {
  try {
    return !folder.parent();
  } catch (err) {
    if (isMissingObject(err)) { return true; }
    throw err;
  }
}

function foldersNamed(photos, parents, name) {
  if (parents === null) { return childrenNamed(photos.folders, name).filter(isTopLevel); }
  return parents.reduce(function (all, parent) {
    return all.concat(childrenNamed(parent.folders, name));
  }, []);
}

function albumsNamed(parents, name) {
  return parents.reduce(function (all, parent) {
    return all.concat(childrenNamed(parent.albums, name));
  }, []);
}

// Callers look the new object up again in its parent, so a misplaced one is an error.
function makeNamed(photos, kind, name, parent) {
  var args = {new: kind, named: name};
  if (parent) { args.at = parent; }
  photos.make(args);
}

function requireCreated(found, kind, name) {
  if (found.length === 0) {
    throw new Error("Photos did not create " + kind + " in the expected folder: " + name);
  }
  return found;
}

// Returns every folder matching the path (titles may repeat), or [] when absent and not created.
function resolveFolders(photos, names, create) {
  var parents = null;
  for (var i = 0; i < names.length; i++) {
    var found = foldersNamed(photos, parents, names[i]);
    if (found.length === 0) {
      if (!create) { return []; }
      makeNamed(photos, "folder", names[i], parents && parents[0]);
      found = requireCreated(foldersNamed(photos, parents, names[i]), "folder", names[i]);
    }
    parents = found;
  }
  return parents || [];
}

// Order: recorded album id, flat album with the full name, leaf album in the exact folder path.
function ensureTargetAlbum(photos, name, target) {
  for (var i = 0; i < target.album_ids.length; i++) {
    var known = existingById(photos.albums, target.album_ids[i]);
    if (known) { return known; }
  }
  var flat = childrenNamed(photos.albums, name);
  if (flat.length > 0) { return flat[0]; }
  if (target.folders.length === 0) { return createFlatAlbum(photos, name); }
  var nested = albumsNamed(resolveFolders(photos, target.folders, false), target.title);
  if (nested.length > 0) { return nested[0]; }
  if (!target.create_nested) { return createFlatAlbum(photos, name); }
  var parents = resolveFolders(photos, target.folders, true);
  makeNamed(photos, "album", target.title, parents[0]);
  return requireCreated(albumsNamed([parents[0]], target.title), "album", target.title)[0];
}

function createFlatAlbum(photos, name) {
  return photos.make({new: "album", withProperties: {name: name}});
}

function ensureAlbum(photos, name, target) {
  if (target) { return ensureTargetAlbum(photos, name, target); }
  var matches = photos.albums.whose({name: name});
  if (matches.length > 0) {
    // By id, because a `whose` match repeats its search every time it is used.
    return photos.albums.byId(matches[0].id());
  }
  return createFlatAlbum(photos, name);
}

// `cache` maps full album names to albums for one batch; a failed lookup is not remembered.
function cachedAlbum(photos, name, target, cache) {
  if (!cache[name]) { cache[name] = ensureAlbum(photos, name, target); }
  return cache[name];
}

// The prefix search scans the whole library, so it only runs when the usual id does not exist.
function findMediaItem(photos, uuid) {
  var item = existingById(photos.mediaItems, uuid + "/L0/001");
  if (item) { return item; }
  var found = photos.mediaItems.whose({id: {_beginsWith: uuid}});
  // By id, because a `whose` match repeats its library scan every time it is used.
  return found.length > 0 ? photos.mediaItems.byId(found[0].id()) : null;
}

// `items` maps uuids to media items (null when missing) for one batch, because an asset has one
// operation per field and a failed id lookup searches the whole library.
function cachedItem(photos, uuid, items) {
  if (!(uuid in items)) { items[uuid] = findMediaItem(photos, uuid); }
  return items[uuid];
}

function applyToItem(photos, item, op, out, cache) {
  if (op.keywords_to_add && op.keywords_to_add.length > 0) {
    var existingKw = item.keywords() || [];
    var merged = existingKw.slice();
    for (var k = 0; k < op.keywords_to_add.length; k++) {
      if (merged.indexOf(op.keywords_to_add[k]) === -1) {
        merged.push(op.keywords_to_add[k]);
      }
    }
    item.keywords = merged;
  }
  if (op.favorite !== null && op.favorite !== undefined) {
    item.favorite = Boolean(op.favorite);
  }
  if (op.albums_to_add && op.albums_to_add.length > 0) {
    for (var a = 0; a < op.albums_to_add.length; a++) {
      var albumName = op.albums_to_add[a];
      var album = cachedAlbum(photos, albumName, (op.album_targets || {})[albumName], cache);
      photos.add([item], {to: album});
      out.album_ids[albumName] = String(album.id());
    }
  }
  out.readback = {
    keywords: item.keywords() || [],
    favorite: Boolean(item.favorite())
  };
}

function applyOperation(photos, op, cache, items) {
  var started = Date.now();
  var out = {uuid: op.uuid, op_hash: op.op_hash, status: "ok", album_ids: {}, readback: {}};
  try {
    var item = cachedItem(photos, op.uuid, items);
    if (item) {
      applyToItem(photos, item, op, out, cache);
    } else {
      out.status = "missing";
    }
  } catch (err) {
    out.status = "error";
    out.error = String(err);
  }
  // The wall clock can step backwards during a batch.
  out.elapsed_ms = Math.max(0, Date.now() - started);
  return out;
}

// Takes the Photos object so that tests can pass a stub.
function applyOperations(photos, ops) {
  var cache = Object.create(null);
  var items = Object.create(null);
  return ops.map(function (op) { return applyOperation(photos, op, cache, items); });
}

function run(argv) {
  return JSON.stringify(applyOperations(Application("Photos"), readJson(argv[0])));
}
""".strip()

# Runs under `osxphotos`'s interpreter with `-E -I`, so it must stay self-contained (no
# `cloudalbumsync` import). Albums inside Photos folders are listed under their joined path
# (`Immich/Travel/2026-Alps`) IN ADDITION to the plain title: replacing the plain title would
# make every managed album vanish between snapshots and create phantom tombstones on upgrade.
# Segments that are empty or contain `/` would not split back unambiguously, so they are skipped.
# `album_paths` lists every album as `[*folders, title]` instead, so no name is ambiguous there; it
# is null when `osxphotos` gives no album details.
# `user_albums` is for the album mirror (`load_mirror_snapshot`): one entry per Photos album id, so
# a bridge-made album is not listed twice and albums with the same folders and title stay apart. It
# is null in the same case as `album_paths`.
# `persons` leaves out people without a name, which `osxphotos` lists as `_UNKNOWN_`. It is null
# when `osxphotos` gives no list of people.
# `shared_library` is whether the photo is in an iCloud Shared Library, read by
# `load_shared_library_flags`. It is null when `osxphotos` does not say. Who shared the photo is
# never read.
# `db.photos()` leaves out unselected burst frames, but `osxphotos export` adds them back through
# `burst_photos`, so they need rows here too or they never reach the skip list. Trashed frames are
# kept because the export does not filter them either.
SNAPSHOT_PY_SNIPPET = r"""
import json, sys, osxphotos
def album_paths(infos):
    if infos is None:
        return None
    return sorted({(*map(str, i.folder_names or []), str(i.title or "")) for i in infos})
def joined_paths(paths):
    return {
        "/".join(parts)
        for parts in paths or []
        if len(parts) > 1 and all(parts) and not any("/" in x for x in parts)
    }
def user_albums(infos):
    if infos is None:
        return None
    albums = {
        str(i.uuid): {
            "id": str(i.uuid),
            "folders": [str(name) for name in i.folder_names or []],
            "title": str(i.title or ""),
            "shared": i.uuid in shared_ids,
        }
        for i in infos
    }
    return [albums[album_id] for album_id in sorted(albums)]
def person_names(names):
    if names is None:
        return None
    return sorted({str(name) for name in names if name and name != "_UNKNOWN_"})
def title_key(title):  # osxphotos lists an album without a title as None
    return (title or "", title is None)
db = osxphotos.PhotosDB(dbfile=sys.argv[1])
shared_ids = {i.uuid for i in db.album_info_shared}
items = {}
def add_item(p):
    in_shared_library = getattr(p, "shared_library", None)
    infos = getattr(p, "album_info", None)
    paths = album_paths(infos)
    items[p.uuid.upper()] = {
        "uuid": p.uuid.upper(),
        "original_filename": p.original_filename or "",
        "date": p.date.isoformat() if p.date else "",
        "albums": sorted(set(p.albums or []) | joined_paths(paths), key=title_key),
        "album_paths": paths,
        "keywords": sorted(set(p.keywords or [])),
        "favorite": bool(p.favorite),
        "mod_ts": p.date_modified.timestamp() if p.date_modified else 0.0,
        "user_albums": user_albums(infos),
        "hidden": bool(p.hidden),
        "persons": person_names(getattr(p, "persons", None)),
        "shared_library": None if in_shared_library is None else bool(in_shared_library),
    }
for photo in db.photos():
    add_item(photo)
    if getattr(photo, "burst", False):
        for frame in getattr(photo, "burst_photos", None) or []:
            frame_uuid = getattr(frame, "uuid", "")
            if frame_uuid and frame_uuid.upper() not in items:
                add_item(frame)
print(json.dumps(items, sort_keys=True))
""".strip()


def resolve_osxphotos_python(osxphotos_bin: str) -> str:
    """Extract the Python interpreter from `osxphotos`'s shebang for isolated snapshot runs."""
    try:
        first_line = (
            Path(osxphotos_bin).read_text(encoding="utf-8", errors="ignore").splitlines()[0]
        )
    except (OSError, IndexError) as exc:
        raise MetadataBridgeError(f"Could not read osxphotos shebang: {exc}") from exc
    if first_line.startswith("#!"):
        candidate = first_line[2:].strip().split()[0]
        if Path(candidate).is_file():
            return candidate
    return sys.executable


def _run_snapshot_script(
    config: AppConfig,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    timeout: float = SNAPSHOT_TIMEOUT_SECONDS,
) -> str:
    """Read the live Photos library through `osxphotos` and return the snapshot JSON."""
    osxphotos_bin = resolve_trusted_binary("osxphotos")
    py_bin = resolve_osxphotos_python(osxphotos_bin)
    cmd = [py_bin, "-E", "-I", "-c", SNAPSHOT_PY_SNIPPET, str(config.photos.library_path)]
    if sys.platform == "darwin":
        with contextlib.suppress(UnsafePathError):
            cmd = [resolve_trusted_binary("caffeinate"), "-i", *cmd]
    proc = runner(
        cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False
    )
    if proc.returncode != 0:
        raise MetadataBridgeError(
            f"PhotosDB snapshot failed (exit={proc.returncode}): {proc.stderr.strip()[:300]}"
        )
    return proc.stdout


def read_photos_snapshot(
    config: AppConfig,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: float = SNAPSHOT_TIMEOUT_SECONDS,
) -> dict[str, PhotoSnapshotItem]:
    """Return the live snapshot without creating or changing any file in `state_dir`.

    Saving it would move `snapshot_watermark`, which counts toward quarantining pending writes.
    """
    return _parse_snapshot(_run_snapshot_script(config, runner, timeout))


def refresh_photos_snapshot(
    config: AppConfig,
    *,
    force: bool = False,
    now_ts: float | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[dict[str, PhotoSnapshotItem], bool, bool]:
    """Refresh the PhotosDB snapshot when older than `snapshot_max_age_hours`.

    Returns `(snapshot_dict, refreshed, changed)`.
    """
    now = time.time() if now_ts is None else now_ts
    snap_path = config.state_dir / SNAPSHOT_FILE
    max_age_s = config.photos.snapshot_max_age_hours * 3600
    if not force and snap_path.exists() and (now - snap_path.stat().st_mtime) < max_age_s:
        return _load_snapshot_file(config.state_dir), False, False

    stdout = _run_snapshot_script(config, runner)
    digest = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
    prev_sha = _read_prev_sha(config.state_dir)
    changed = digest != prev_sha
    with PinnedDir(config.state_dir, create=True) as pinned:
        pinned.write_atomic(SNAPSHOT_FILE, stdout, mode=0o600)
        pinned.write_atomic(SNAPSHOT_SHA_FILE, digest + "\n", mode=0o600)
    return _load_snapshot_file(config.state_dir), True, changed


def snapshot_watermark(state_dir: Path) -> float:
    """Monotonic snapshot generation: the snapshot file mtime, which only moves on refresh."""
    try:
        return (state_dir / SNAPSHOT_FILE).stat().st_mtime
    except OSError:
        return 0.0


def _read_prev_sha(state_dir: Path) -> str:
    sha_path = state_dir / SNAPSHOT_SHA_FILE
    if not sha_path.exists():
        return ""
    with PinnedDir(state_dir) as pinned:
        return pinned.read_text(SNAPSHOT_SHA_FILE).strip()


def _load_snapshot_file(state_dir: Path) -> dict[str, PhotoSnapshotItem]:
    with PinnedDir(state_dir) as pinned:
        return _parse_snapshot(pinned.read_text(SNAPSHOT_FILE))


def load_saved_snapshot(state_dir: Path) -> dict[str, PhotoSnapshotItem]:
    """Return the saved snapshot without refreshing it; empty if it is missing or damaged."""
    try:
        return _load_snapshot_file(state_dir)
    except (OSError, ValueError, TypeError, AttributeError, UnsafePathError):
        return {}


def load_snapshot_uuids(state_dir: Path) -> frozenset[str]:
    """UUIDs (upper case) in the saved snapshot, without refreshing it.

    Unlike `load_saved_snapshot`, this raises if the file is missing (`FileNotFoundError`) or
    damaged, so that neither looks like a library without photos.
    """
    return frozenset(_load_snapshot_file(state_dir))


def load_shared_library_flags(state_dir: Path) -> dict[str, bool | None]:
    """Return for each photo in the saved snapshot whether it is in an iCloud Shared Library.

    None means unknown, also for a snapshot from an earlier version. The result is empty if the
    snapshot is missing or damaged.
    """
    try:
        with PinnedDir(state_dir) as pinned:
            rows = dict(json.loads(pinned.read_text(SNAPSHOT_FILE)))
        flags = {str(uid).upper(): row.get("shared_library") for uid, row in rows.items()}
    except (OSError, ValueError, TypeError, AttributeError, UnsafePathError):
        return {}
    return {uid: flag if isinstance(flag, bool) else None for uid, flag in flags.items()}


def _parse_album_paths(value: list[list[str]] | None) -> tuple[tuple[str, ...], ...] | None:
    """Keep a missing field (snapshot from an earlier version) distinct from "in no album"."""
    if value is None:
        return None
    return tuple(tuple(str(part) for part in path) for path in value)


def _parse_persons(value: list[str] | None) -> tuple[str, ...] | None:
    """Keep a missing field (snapshot from an earlier version) distinct from "nobody named"."""
    return None if value is None else tuple(str(name) for name in value)


def _parse_snapshot(text: str) -> dict[str, PhotoSnapshotItem]:
    raw = json.loads(text)
    items: dict[str, PhotoSnapshotItem] = {}
    for uid, row in dict(raw).items():
        items[uid.upper()] = PhotoSnapshotItem(
            uuid=uid.upper(),
            original_filename=str(row.get("original_filename", "")),
            date=str(row.get("date", "")),
            albums=tuple(str(x) for x in row.get("albums", [])),
            keywords=tuple(str(x) for x in row.get("keywords", [])),
            favorite=bool(row.get("favorite", False)),
            mod_ts=float(row.get("mod_ts", 0.0) or 0.0),
            album_paths=_parse_album_paths(row.get("album_paths")),
            persons=_parse_persons(row.get("persons")),
        )
    return items


def load_mirror_snapshot(state_dir: Path) -> MirrorSnapshot | None:
    """Load the saved snapshot for the album mirror, or None if it has no album data.

    None means that an earlier version wrote the snapshot, so its albums are unknown. A library
    without albums gives a `MirrorSnapshot` with empty `albums` instead. A missing file raises
    `FileNotFoundError`.
    """
    with PinnedDir(state_dir) as pinned:
        rows = dict(json.loads(pinned.read_text(SNAPSHOT_FILE)))
    if any("user_albums" not in row for row in rows.values()):
        return None
    albums: dict[str, MirrorAlbum] = {}
    photos: list[MirrorPhoto] = []
    for uid, row in sorted(rows.items()):
        photo_albums = _parse_user_albums(row["user_albums"])
        albums.update((album.album_id, album) for album in photo_albums or ())
        album_ids = None if photo_albums is None else tuple(a.album_id for a in photo_albums)
        photos.append(MirrorPhoto(uid.upper(), album_ids, hidden=bool(row["hidden"])))
    return MirrorSnapshot(
        albums=tuple(albums[album_id] for album_id in sorted(albums)), photos=tuple(photos)
    )


def _parse_user_albums(value: list[dict[str, Any]] | None) -> tuple[MirrorAlbum, ...] | None:
    if value is None:
        return None
    return tuple(
        MirrorAlbum(
            album_id=str(entry["id"]),
            folders=tuple(str(name) for name in entry["folders"]),
            title=str(entry["title"]),
            shared=bool(entry["shared"]),
        )
        for entry in value
    )


def _leaf_title(name: str) -> str:
    """Leaf title in the caller's own Unicode spelling; empty when `name` has no folders."""
    return name.rsplit(FOLDER_SEPARATOR, 1)[1] if split_album_path(name).is_foldered else ""


def _album_targets(
    op: WritebackOperation,
    *,
    ledger: ProvenanceLedger,
    known_ids: dict[str, list[str]],
    create_nested: bool,
) -> dict[str, dict[str, Any]]:
    """Describe where each album of `op` may already exist and where a new one belongs.

    Names guarded in folder-aware mode get no target, so a protected folder is never searched.
    Folder and leaf names keep the Immich spelling so the snapshot matches the desired name.
    """
    targets: dict[str, dict[str, Any]] = {}
    for name in op.albums_to_add:
        if not ledger.is_managed_folder_album(name):
            continue
        leaf = _leaf_title(name)
        targets[name] = {
            "folders": name.split(FOLDER_SEPARATOR)[:-1] if leaf else [],
            "title": leaf or name,
            "album_ids": known_ids.get(normalize_album_name(name), []),
            "create_nested": create_nested,
        }
    return targets


def _batch_payload(
    batch: list[WritebackOperation], *, config: AppConfig, ledger: ProvenanceLedger
) -> str:
    """Serialize a JXA batch, adding `album_targets` only when nested albums may be involved.

    After the setting is switched off again, targets are still sent (without nested creation) so
    that existing nested albums are found instead of duplicated.
    """
    rows = [op.to_dict() for op in batch]
    create_nested = config.photos.nested_album_folders
    if any(op.albums_to_add for op in batch) and (create_nested or ledger.nested_albums_used()):
        if create_nested:
            # Recorded before Photos is touched: a timed-out batch may still create albums.
            ledger.mark_nested_albums_used()
        known_ids = ledger.known_album_ids()
        for op, row in zip(batch, rows, strict=True):
            targets = _album_targets(
                op, ledger=ledger, known_ids=known_ids, create_nested=create_nested
            )
            if targets:
                row["album_targets"] = targets
    return json.dumps(rows, sort_keys=True)


def _sendable_writes(
    ops: list[WritebackOperation],
    *,
    ledger: ProvenanceLedger,
    parked: dict[str, set[str]],
) -> list[list[WritebackOperation]]:
    """Split `ops` into single writes grouped by asset, without the ones that must not be sent.

    A write is held back while it is pending, quarantined, parked or has an unresolved intent,
    either under its own hash or as part of a combined operation from an earlier version.
    """
    held = [
        entry
        for entry in _latest_entries_by_op(ledger.read_entries()).values()
        if entry.status in ("pending_sqlite_visibility", "quarantined_unwritable")
    ]
    # The outcome of a kept intent is unknown until a newer snapshot resolves it.
    held.extend(ledger.load_add_intents().values())
    blocked = {key for entry in held for key in entry_write_keys(entry)}
    blocked.update((uid, op_hash) for uid, hashes in parked.items() for op_hash in hashes)

    by_asset: dict[str, list[WritebackOperation]] = {}
    for op in ops:
        if (op.uuid, op.op_hash) in blocked:
            continue
        writes = [w for w in split_operation(op) if (w.uuid, w.op_hash) not in blocked]
        if writes:
            by_asset.setdefault(op.uuid, []).extend(writes)
    return list(by_asset.values())


def apply_jxa_batches(
    ops: list[WritebackOperation],
    *,
    config: AppConfig,
    ledger: ProvenanceLedger,
    watermark: float = 0.0,
    now_ts: float | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[int, int]:
    """Apply JXA add/keyword/favorite writes in checkpointed batches with zero JS interpolation.

    Every album, favorite and keyword write is sent and recorded on its own. The returned
    `(applied, missing)` counts and `photos.batch_size` count assets; an asset is applied when all
    of its writes sent in this run succeeded.
    """
    now = time.time() if now_ts is None else now_ts
    missing_state = ledger.load_parked_writes()
    assets = _sendable_writes(ops, ledger=ledger, parked=missing_state)
    if not assets:
        return 0, 0
    osascript = resolve_trusted_binary("osascript")
    applied_state: dict[str, str] = ledger.load_json_state(APPLIED_STATE_FILE, {})
    applied_count = 0
    missing_count = 0
    batch_size = config.photos.batch_size

    for idx in range(0, len(assets), batch_size):
        batch = [write for writes in assets[idx : idx + batch_size] for write in writes]
        intents = [_add_intent(op, watermark=watermark, now=now) for op in batch]
        stdout = _run_jxa_batch(
            osascript,
            _batch_payload(batch, config=config, ledger=ledger),
            f".jxa-batch-{os.getpid()}-{idx}.json",
            intents=intents,
            ledger=ledger,
            runner=runner,
        )

        failures: list[str] = []
        try:
            new_entries, batch_applied, batch_missing = _process_jxa_results(
                batch,
                stdout,
                applied_state=applied_state,
                missing_state=missing_state,
                watermark=watermark,
                now=now,
            )
        except _PartialJxaFailure as partial:
            new_entries, batch_applied, batch_missing = (
                partial.entries,
                partial.applied,
                partial.missing,
            )
            failures = partial.errors
            # Nested albums are only removable by id, so keep the ids a failed row reported.
            ledger.record_add_intents(
                [
                    replace(intent, album_ids=partial.album_ids[intent.uuid, intent.op_hash])
                    for intent in intents
                    if (intent.uuid, intent.op_hash) in partial.album_ids
                ]
            )
        applied_count += batch_applied
        missing_count += batch_missing
        ledger.append_entries(new_entries)
        ledger.save_json_state(APPLIED_STATE_FILE, applied_state)
        ledger.save_parked_writes(missing_state)
        # Errors and operations without a result row keep their intent.
        ledger.clear_add_intents(
            {(entry.uuid, entry.op_hash) for entry in new_entries}
            | {
                (op.uuid, op.op_hash)
                for op in batch
                if op.op_hash in missing_state.get(op.uuid, ())
            }
        )
        if failures:
            raise MetadataBridgeError(
                f"JXA failed for {len(failures)} operation(s): " + "; ".join(failures[:5])
            )

    return applied_count, missing_count


def _add_intent(op: WritebackOperation, *, watermark: float, now: float) -> LedgerEntry:
    return LedgerEntry(
        uuid=op.uuid,
        op_hash=op.op_hash,
        status="intent",
        timestamp=now,
        albums_added=op.albums_to_add,
        keywords_added=op.keywords_to_add,
        favorite=op.favorite,
        watermark=watermark,
    )


def _run_jxa_batch(
    osascript: str,
    payload: str,
    payload_name: str,
    *,
    intents: list[LedgerEntry],
    ledger: ProvenanceLedger,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    """Run one batch with its intents saved first; clear them only if nothing can have changed."""
    keys = {(intent.uuid, intent.op_hash) for intent in intents}
    with PinnedDir(ledger.state_dir, create=True) as pinned:
        payload_path = pinned.write_atomic(payload_name, payload, mode=0o600)
        try:
            ledger.record_add_intents(intents)
            proc = runner(
                [osascript, "-l", "JavaScript", "-", str(payload_path)],
                input=JXA_APPLY_SCRIPT,
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise MetadataBridgeError(
                f"JXA batch did not finish within {exc.timeout:g} seconds; its write intents are "
                "kept until a newer Photos snapshot shows what was applied"
            ) from exc
        except OSError as exc:
            # Launch failure: osascript never ran, so nothing was written to Photos.
            ledger.clear_add_intents(keys)
            raise MetadataBridgeError(
                f"JXA batch could not launch ({type(exc).__name__}); write intents cleared"
            ) from exc
        finally:
            pinned.unlink(payload_name, missing_ok=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        if "-1743" in err or "not authorized" in err.lower():
            ledger.clear_add_intents(keys)
            raise TCCPermissionError(
                "Automation permission denied (-1743) while applying metadata to Photos.app."
            )
        raise MetadataBridgeError(f"JXA batch failed (exit={proc.returncode}): {err[:300]}")
    return proc.stdout


class _PartialJxaFailure(Exception):
    """Internal: carries successful results alongside per-write JXA errors."""

    def __init__(
        self,
        entries: list[LedgerEntry],
        applied: int,
        missing: int,
        errors: list[str],
        album_ids: dict[tuple[str, str], dict[str, str]],
    ) -> None:
        super().__init__("; ".join(errors))
        self.entries = entries
        self.applied = applied
        self.missing = missing
        self.errors = errors
        self.album_ids = album_ids


def _match_write(row: dict[str, Any], batch: list[WritebackOperation]) -> WritebackOperation | None:
    """Find the write a result row is about; without a hash only if the asset had one write."""
    uid = str(row.get("uuid", "")).upper()
    writes = [op for op in batch if op.uuid == uid]
    if row.get("op_hash") is None:
        return writes[0] if len(writes) == 1 else None
    return next((op for op in writes if op.op_hash == row["op_hash"]), None)


def _process_jxa_results(
    batch: list[WritebackOperation],
    stdout: str,
    *,
    applied_state: dict[str, str],
    missing_state: dict[str, set[str]],
    watermark: float,
    now: float,
) -> tuple[list[LedgerEntry], int, int]:
    try:
        rows = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise MetadataBridgeError(f"Invalid JSON returned by JXA batch: {exc}") from exc
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise MetadataBridgeError("Unexpected JSON returned by JXA batch: not a list of results")
    entries: list[LedgerEntry] = []
    missing: dict[str, set[str]] = {}
    errors: list[str] = []
    failed_album_ids: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        op = _match_write(row, batch)
        if op is None:
            continue
        uid = op.uuid
        status = str(row.get("status", "error"))
        raw_ids = row.get("album_ids") or {}
        if not isinstance(raw_ids, dict):
            errors.append(f"{uid}: malformed album_ids in JXA result")
            continue
        album_ids = {str(k): str(v) for k, v in raw_ids.items()}
        if status == "missing":
            missing.setdefault(uid, set()).add(op.op_hash)
            continue
        if status != "ok":
            errors.append(f"{uid}: {str(row.get('error', status))[:200]}")
            failed_album_ids[uid, op.op_hash] = album_ids
            continue
        # Photos found the asset, so writes parked by an earlier run may be sent again.
        missing_state.pop(uid, None)
        applied_state[uid] = op.op_hash
        entries.append(
            LedgerEntry(
                uuid=uid,
                op_hash=op.op_hash,
                status="pending_sqlite_visibility",
                timestamp=now,
                albums_added=op.albums_to_add,
                album_ids=album_ids,
                keywords_added=op.keywords_to_add,
                favorite=op.favorite,
                watermark=watermark,
            )
        )
    for uid, hashes in missing.items():
        missing_state.setdefault(uid, set()).update(hashes)
    succeeded = {(entry.uuid, entry.op_hash) for entry in entries}
    incomplete = {op.uuid for op in batch if (op.uuid, op.op_hash) not in succeeded}
    applied = len({op.uuid for op in batch} - incomplete)
    if errors:
        # Persist what succeeded first (caller), then surface the failures.
        raise _PartialJxaFailure(entries, applied, len(missing), errors, failed_album_ids)
    return entries, applied, len(missing)


HELPER_INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key>
    <string>com.combsmith.cloudalbumsync.album-remove</string>
    <key>NSPhotoLibraryUsageDescription</key>
    <string>CloudAlbumSync removes bridge-managed album memberships in Apple Photos.</string>
</dict>
</plist>
"""


ALBUM_REMOVE_HELPER = SwiftHelper(
    template="AlbumRemoveHelper",
    binary_prefix="cas-album-remove",
    info_plist=HELPER_INFO_PLIST,
)


def compile_album_remove_helper(state_dir: Path) -> Path:
    """Compile the bundled PhotoKit Swift helper into a SHA-keyed 0700 cache dir."""
    return compile_swift_helper(
        state_dir, ALBUM_REMOVE_HELPER, find_swiftc=lambda: resolve_trusted_binary("swiftc")
    )


def _removal_request(
    op: WritebackOperation, album: str, *, config: AppConfig, ledger: ProvenanceLedger
) -> dict[str, str]:
    """Build one helper request; `leaf_title` lets the helper accept a nested album by id."""
    album_id = op.album_ids_to_remove.get(album, "")
    request = {"uuid": op.uuid, "album_title": album, "album_id": album_id}
    leaf = _leaf_title(album)
    # With the setting switched off, flat albums keep the exact full-title rules.
    may_be_nested = config.photos.nested_album_folders or (
        bool(album_id) and ledger.nested_albums_used() and ledger.is_managed_folder_album(album)
    )
    if leaf and may_be_nested:
        request["leaf_title"] = leaf
    return request


def _parse_removal_output(stdout: str) -> tuple[dict[str, Any], int, int]:
    """Return the helper's report with its removed and skipped counts, or raise if unreadable."""
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise MetadataBridgeError(f"Invalid JSON returned by AlbumRemoveHelper: {exc}") from exc
    if not isinstance(result, dict):
        raise MetadataBridgeError("AlbumRemoveHelper returned a non-object JSON payload")
    removed, skipped = result.get("removed_count"), result.get("skipped_count", 0)
    if not isinstance(removed, int) or not isinstance(skipped, int):
        raise MetadataBridgeError("AlbumRemoveHelper returned no valid removal counts")
    return result, removed, skipped


def run_photokit_removals(
    ops: list[WritebackOperation],
    *,
    config: AppConfig,
    ledger: ProvenanceLedger,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    helper_path: Path | None = None,
) -> int:
    """Invoke the PhotoKit Swift helper strictly for provenance-verified managed album removals."""
    requests: list[dict[str, Any]] = []
    removal_ops = [op for op in ops if op.albums_to_remove]
    written = ledger.bridge_written_albums() if removal_ops else {}
    for op in removal_ops:
        for album in op.albums_to_remove:
            if not ledger.can_remove_album(op.uuid, album, written=written):
                continue
            requests.append(_removal_request(op, album, config=config, ledger=ledger))
    if not requests:
        return 0
    pairs = [(r["uuid"], r["album_title"]) for r in requests]
    # An intent kept from an earlier run may stand for a committed removal, so a failure of this
    # run proves nothing about it.
    earlier = ledger._load_bridge_removals()
    new_pairs = [pair for pair in pairs if pair not in earlier]
    # Persist crash-safe removal intent before mutating; finalize per request after execution.
    ledger.record_bridge_removals(pairs, status="intent")

    # Pre-mutation failures (compile / payload write) provably changed nothing: clear intents.
    # The helper commits one removal at a time, so a timeout, a crash or unreadable output leaves
    # per-request outcomes unknown. Those intents are retained: clearing them would let a later
    # snapshot misread a committed bridge removal as a user deletion.
    req_name = f".remove-req-{os.getpid()}.json"
    pinned_ctx: PinnedDir | None = None
    try:
        binary = (
            helper_path
            if helper_path is not None
            else compile_album_remove_helper(config.state_dir)
        )
        payload = {
            "ledger_path": str(config.state_dir / LEDGER_FILE),
            "managed_album_prefixes": list(config.photos.managed_album_prefixes),
            "protected_albums": list(config.photos.protected_albums),
            "removals": requests,
        }
        pinned_ctx = PinnedDir(config.state_dir, create=True)
        req_path = pinned_ctx.write_atomic(
            req_name, json.dumps(payload, sort_keys=True), mode=0o600
        )
    except Exception:
        if pinned_ctx is not None:
            pinned_ctx.close()
        ledger.clear_bridge_removal_intents(new_pairs)
        raise
    assert pinned_ctx is not None
    try:
        proc = runner(
            [str(binary), str(req_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MetadataBridgeError(
            f"AlbumRemoveHelper did not finish ({type(exc).__name__}); removal intents retained "
            "because some removals may have been committed"
        ) from exc
    except OSError as exc:
        # Launch failure: the helper never ran, so nothing was mutated.
        ledger.clear_bridge_removal_intents(new_pairs)
        raise MetadataBridgeError(
            f"AlbumRemoveHelper could not launch ({type(exc).__name__}); removal intents cleared"
        ) from exc
    finally:
        pinned_ctx.unlink(req_name, missing_ok=True)
        pinned_ctx.close()

    if proc.returncode != 0:
        if proc.returncode in HELPER_UNCHANGED_EXIT_CODES:
            ledger.clear_bridge_removal_intents(new_pairs)
        raise MetadataBridgeError(
            f"AlbumRemoveHelper failed (exit={proc.returncode}): {proc.stderr.strip()[:300]}"
        )
    result, removed, skipped = _parse_removal_output(proc.stdout)
    raw_removed = result.get("removed")
    raw_failures = result.get("failures")
    failure_msgs: list[str] = []

    if isinstance(raw_removed, list) or isinstance(raw_failures, list):
        completed_pairs = [
            (str(item["uuid"]).upper(), str(item["album_title"]))
            for item in (raw_removed or [])
            if isinstance(item, dict) and "uuid" in item and "album_title" in item
        ]
        failed_pairs: list[tuple[str, str]] = []
        for item in raw_failures or []:
            if isinstance(item, dict) and "uuid" in item and "album_title" in item:
                uid = str(item["uuid"]).upper()
                title = str(item["album_title"])
                failed_pairs.append((uid, title))
                failure_msgs.append(f"{uid}:{title} ({str(item.get('reason', 'failed'))[:120]})")
        # A request without a reported outcome keeps its intent.
        for uid, title in sorted(set(pairs) - set(completed_pairs) - set(failed_pairs)):
            failure_msgs.append(f"{uid}:{title} (no outcome reported)")
    elif skipped == 0 and removed == len(pairs):
        completed_pairs = list(pairs)
        failed_pairs = []
    else:
        completed_pairs = []
        # A partial count does not say which albums were removed, so those intents are kept.
        failed_pairs = list(pairs) if removed == 0 else []
        failure_msgs.append(f"removed={removed}, skipped={skipped}, expected={len(pairs)}")

    ledger.finalize_bridge_removals(
        completed=completed_pairs, failed=[pair for pair in failed_pairs if pair not in earlier]
    )
    removed_state: dict[str, Any] = ledger.load_json_state(REMOVED_STATE_FILE, {})
    removed_state["last_removed_count"] = removed
    removed_state["last_skipped_count"] = skipped
    removed_state["last_run_at"] = time.time()
    ledger.save_json_state(REMOVED_STATE_FILE, removed_state)
    if skipped > 0 or failure_msgs:
        summary = "; ".join(failure_msgs[:5]) or f"skipped={skipped}"
        raise MetadataBridgeError(
            f"PhotoKit failed/skipped {max(skipped, len(failure_msgs))} album removal(s): {summary}"
        )
    return removed
