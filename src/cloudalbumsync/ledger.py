"""Append-only provenance ledger with two-phase WAL-lag confirmation and tombstones."""

from __future__ import annotations

import json
import stat
import time
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, bounded_iter_jsonl
from .album_paths import normalize_album_name, split_album_path
from .exceptions import UnsafePathError
from .models import LedgerEntry, PhotoSnapshotItem, TombstoneRecord

LEDGER_FILE = "bridge_writes.jsonl"
APPLIED_STATE_FILE = "applied_state.json"
MISSING_STATE_FILE = "missing_state.json"
REMOVED_STATE_FILE = "removed_state.json"
TOMBSTONES_FILE = "tombstones.json"
CONFIRMED_SNAPSHOT_FILE = "confirmed_snapshot.json"
BRIDGE_REMOVALS_FILE = "bridge_removals.json"
ADD_INTENTS_FILE = "bridge_add_intents.json"
NESTED_ALBUMS_FILE = "nested_albums.json"
MAX_PENDING_MISSED_CYCLES = 2


def _photos_album_id(album_id: str) -> str:
    """Return the bare album id: JXA ids look like `<uuid>/L0/040`, osxphotos ids `<uuid>`."""
    return album_id.partition("/")[0].upper()


@dataclass(frozen=True)
class RecordedAlbums:
    """Every Photos album the bridge ever recorded, whatever the managed prefixes are now."""

    album_ids: frozenset[str]
    # NFC names recorded without any id, for example after an interrupted write.
    names_without_id: frozenset[str]

    def contains(self, album_id: str, full_path: str) -> bool:
        return (
            _photos_album_id(album_id) in self.album_ids
            or normalize_album_name(full_path) in self.names_without_id
        )


class ProvenanceLedger:
    """Manages write provenance, two-phase confirmation, tombstones, and namespace guards."""

    def __init__(
        self,
        state_dir: Path,
        *,
        managed_album_prefixes: tuple[str, ...] = ("Immich/",),
        managed_keyword_prefixes: tuple[str, ...] = ("immich:",),
        protected_albums: tuple[str, ...] = (),
        folder_albums: bool = False,
        create: bool = True,
    ) -> None:
        self.state_dir = state_dir.resolve()
        if create:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        self.managed_album_prefixes = managed_album_prefixes
        self.managed_keyword_prefixes = managed_keyword_prefixes
        self.protected_albums = frozenset(protected_albums)
        self.folder_albums = folder_albums
        self._protected_nfc = frozenset(normalize_album_name(a) for a in protected_albums)
        self._album_prefixes_nfc = tuple(normalize_album_name(p) for p in managed_album_prefixes)

    def is_managed_album(self, album_name: str) -> bool:
        if self.folder_albums or self.nested_albums_used():
            return self.is_managed_folder_album(album_name)
        name = normalize_album_name(album_name)
        if not name or name in self._protected_nfc:
            return False
        return any(name.startswith(prefix) for prefix in self._album_prefixes_nfc)

    def is_managed_folder_album(self, album_name: str) -> bool:
        """Folder-aware check: guard the full path, every parent path, and the leaf title."""
        name = normalize_album_name(album_name)
        if not name:
            return False
        path = split_album_path(name)
        guarded = (name, path.title, *path.parent_paths)
        if any(candidate in self._protected_nfc for candidate in guarded):
            return False
        return any(name.startswith(prefix) for prefix in self._album_prefixes_nfc)

    def is_managed_keyword(self, keyword: str) -> bool:
        if not keyword:
            return False
        return any(keyword.startswith(prefix) for prefix in self.managed_keyword_prefixes)

    def append_entries(self, entries: list[LedgerEntry]) -> None:
        if not entries:
            return
        with PinnedDir(self.state_dir) as pinned:
            for entry in entries:
                pinned.append_line(
                    LEDGER_FILE, json.dumps(entry.to_dict(), sort_keys=True), mode=0o600
                )

    def read_entries(self) -> list[LedgerEntry]:
        path = self.state_dir / LEDGER_FILE
        if not path.exists():
            return []
        entries: list[LedgerEntry] = []
        with PinnedDir(self.state_dir) as pinned, pinned.open_text(LEDGER_FILE) as stream:
            for raw in bounded_iter_jsonl(stream, source=LEDGER_FILE):
                entries.append(_parse_ledger_entry(raw))
        return entries

    def read_recent_entries(self, limit: int) -> list[LedgerEntry]:
        """Stream `bridge_writes.jsonl` through a bounded deque returning the last `limit` rows."""
        path = self.state_dir / LEDGER_FILE
        if not path.exists():
            return []
        tail: deque[LedgerEntry] = deque(maxlen=max(1, limit))
        with PinnedDir(self.state_dir) as pinned, pinned.open_text(LEDGER_FILE) as stream:
            for raw in bounded_iter_jsonl(stream, source=LEDGER_FILE):
                tail.append(_parse_ledger_entry(raw))
        return list(tail)

    def bridge_written_albums(self) -> dict[str, dict[str, str]]:
        """Return `{uuid: {album_name: album_local_id}}` for bridge-created album memberships."""
        result: dict[str, dict[str, str]] = {}
        for entry in _latest_entries_by_op(self.read_entries()).values():
            if entry.status not in ("pending_sqlite_visibility", "confirmed_in_sqlite"):
                continue
            bucket = result.setdefault(entry.uuid, {})
            for album in entry.albums_added:
                if self.is_managed_album(album):
                    bucket[album] = entry.album_ids.get(album, bucket.get(album, ""))
        return result

    def recorded_albums(self) -> RecordedAlbums:
        """Return the albums of all ledger rows and unsettled writes, in any status.

        Unlike `bridge_written_albums` this keeps albums under a managed prefix that has since
        been changed, so the forward mirror never takes them for the user's own.
        """
        names_without_id: set[str] = set()
        album_ids: set[str] = set()
        for entry in (*self.read_entries(), *self.load_add_intents().values()):
            ids_by_nfc = {
                normalize_album_name(name): album_id
                for name, album_id in entry.album_ids.items()
                if album_id
            }
            for album_id in ids_by_nfc.values():
                album_ids.add(_photos_album_id(album_id))
            for name in entry.albums_added:
                nfc = normalize_album_name(name)
                if nfc not in ids_by_nfc:
                    names_without_id.add(nfc)
        return RecordedAlbums(frozenset(album_ids), frozenset(names_without_id))

    def known_album_ids(self) -> dict[str, list[str]]:
        """Return recorded Photos album ids per NFC album name, latest-recorded asset first."""
        result: dict[str, list[str]] = {}
        for albums in reversed(self.bridge_written_albums().values()):
            for name, album_id in albums.items():
                ids = result.setdefault(normalize_album_name(name), [])
                if album_id and album_id not in ids:
                    ids.append(album_id)
        return result

    def nested_albums_used(self) -> bool:
        """Whether nested album creation was ever attempted, so nested albums may exist."""
        try:
            with PinnedDir(self.state_dir) as pinned:
                info = pinned.lstat(NESTED_ALBUMS_FILE)
        except FileNotFoundError:
            return False
        if info is None:
            return False
        if stat.S_ISLNK(info.st_mode):
            raise UnsafePathError(f"Refusing symlinked path: {self.state_dir / NESTED_ALBUMS_FILE}")
        return True

    def mark_nested_albums_used(self) -> None:
        if not self.nested_albums_used():
            self.save_json_state(NESTED_ALBUMS_FILE, {"used": True})

    def can_remove_album(
        self,
        asset_uuid: str,
        album_name: str,
        *,
        written: dict[str, dict[str, str]] | None = None,
    ) -> bool:
        """Allow PhotoKit removal strictly for bridge-written managed non-protected albums.

        `written` is a `bridge_written_albums()` result, so callers can check many albums without
        reading the ledger again.
        """
        if not self.is_managed_album(album_name):
            return False
        albums = self.bridge_written_albums() if written is None else written
        return album_name in albums.get(asset_uuid.upper(), {})

    def load_json_state(self, filename: str, default: Any) -> Any:
        path = self.state_dir / filename
        if not path.exists():
            return default
        with PinnedDir(self.state_dir) as pinned:
            return json.loads(pinned.read_text(filename))

    def save_json_state(self, filename: str, data: Any) -> None:
        with PinnedDir(self.state_dir) as pinned:
            pinned.write_atomic(filename, json.dumps(data, indent=2, sort_keys=True), mode=0o600)

    def load_parked_writes(self) -> dict[str, set[str]]:
        """Return the hashes of the writes parked per asset because Photos could not find it.

        Accepts one hash per asset (the format of earlier versions) or a list of hashes.
        """
        raw = self.load_json_state(MISSING_STATE_FILE, {})
        parked: dict[str, set[str]] = {}
        for uid, value in raw.items() if isinstance(raw, dict) else ():
            hashes = [value] if isinstance(value, str) else value
            if isinstance(hashes, list) and hashes:
                parked.setdefault(uid.upper(), set()).update(str(h) for h in hashes)
        return parked

    def save_parked_writes(self, parked: dict[str, set[str]]) -> None:
        """Save parked writes; a single one keeps the format that earlier versions can read."""
        self.save_json_state(
            MISSING_STATE_FILE,
            {
                uid: next(iter(hashes)) if len(hashes) == 1 else sorted(hashes)
                for uid, hashes in parked.items()
                if hashes
            },
        )

    def record_bridge_removals(
        self,
        pairs: list[tuple[str, str]],
        *,
        status: str = "completed",
        now_ts: float | None = None,
    ) -> None:
        """Remember `(uuid, album)` removals the bridge requested or completed via PhotoKit."""
        now = time.time() if now_ts is None else now_ts
        live = self._load_bridge_removals()
        for uid, album in pairs:
            key = (uid.upper(), album)
            existing = live.get(key)
            # Never downgrade a completed marker back to an unconfirmed intent.
            if existing is not None and existing["status"] == "completed" and status == "intent":
                continue
            live[key] = {"at": now, "status": status}
        self._save_bridge_removals(live)

    def clear_bridge_removal_intents(self, pairs: list[tuple[str, str]]) -> None:
        """Clear unconfirmed removal intents after pre-mutation failure; keep completed rows."""
        live = self._load_bridge_removals()
        changed = False
        for uid, album in pairs:
            key = (uid.upper(), album)
            entry = live.get(key)
            if entry is not None and entry["status"] == "intent":
                live.pop(key, None)
                changed = True
        if changed:
            self._save_bridge_removals(live)

    def finalize_bridge_removals(
        self,
        *,
        completed: list[tuple[str, str]],
        failed: list[tuple[str, str]],
        now_ts: float | None = None,
    ) -> None:
        """Promote succeeded removals to completed and clear known failed/skipped intents."""
        now = time.time() if now_ts is None else now_ts
        live = self._load_bridge_removals()
        for uid, album in completed:
            live[(uid.upper(), album)] = {"at": now, "status": "completed"}
        for uid, album in failed:
            key = (uid.upper(), album)
            entry = live.get(key)
            if entry is not None and entry["status"] == "intent":
                live.pop(key, None)
        self._save_bridge_removals(live)

    def completed_bridge_removals(self) -> list[tuple[str, str, float]]:
        """Return `(uuid, album, completed_at)` of removals that no snapshot has confirmed yet."""
        return [
            (uid, album, float(meta["at"]))
            for (uid, album), meta in sorted(self._load_bridge_removals().items())
            if meta["status"] == "completed"
        ]

    def _save_bridge_removals(self, live: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.save_json_state(
            BRIDGE_REMOVALS_FILE,
            [
                {"uuid": u, "album": a, "at": meta["at"], "status": meta["status"]}
                for (u, a), meta in sorted(live.items())
            ],
        )

    def _load_bridge_removals(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Load all unobserved bridge removal markers without wall-clock expiration."""
        raw = self.load_json_state(BRIDGE_REMOVALS_FILE, [])
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            key = (str(item["uuid"]).upper(), str(item["album"]))
            out[key] = {
                "at": float(item.get("at", 0.0)),
                "status": str(item.get("status", "completed")),
            }
        return out

    def record_add_intents(self, intents: list[LedgerEntry]) -> None:
        """Remember JXA writes about to start; an intent is never provenance by itself."""
        live = self.load_add_intents()
        live.update({(intent.uuid.upper(), intent.op_hash): intent for intent in intents})
        self._save_add_intents(live)

    def clear_add_intents(self, keys: Collection[tuple[str, str]]) -> None:
        """Clear the `(uuid, op_hash)` intents whose outcome is known."""
        live = self.load_add_intents()
        kept = {key: intent for key, intent in live.items() if key not in keys}
        if len(kept) != len(live):
            self._save_add_intents(kept)

    def load_add_intents(self) -> dict[tuple[str, str], LedgerEntry]:
        raw = self.load_json_state(ADD_INTENTS_FILE, [])
        intents = [_parse_ledger_entry(item) for item in raw if isinstance(item, dict)]
        return {(intent.uuid, intent.op_hash): intent for intent in intents}

    def _save_add_intents(self, live: dict[tuple[str, str], LedgerEntry]) -> None:
        self.save_json_state(ADD_INTENTS_FILE, [live[key].to_dict() for key in sorted(live)])

    def load_tombstones(self) -> set[tuple[str, str, str]]:
        raw = self.load_json_state(TOMBSTONES_FILE, [])
        return {(str(item["uuid"]).upper(), str(item["field"]), str(item["value"])) for item in raw}

    def save_tombstones(
        self, tombstones: set[tuple[str, str, str]], *, now_ts: float | None = None
    ) -> None:
        now = time.time() if now_ts is None else now_ts
        records = [
            TombstoneRecord(uuid=u, field=f, value=v, recorded_at=now).to_dict()
            for u, f, v in sorted(tombstones)
        ]
        self.save_json_state(TOMBSTONES_FILE, records)

    def load_confirmed_snapshot(self) -> dict[str, PhotoSnapshotItem]:
        raw = self.load_json_state(CONFIRMED_SNAPSHOT_FILE, {})
        items: dict[str, PhotoSnapshotItem] = {}
        for uid, data in dict(raw).items():
            try:
                mod_ts = float(data.get("mod_ts", 0.0) or 0.0)
            except (TypeError, ValueError):
                mod_ts = 0.0
            items[uid.upper()] = PhotoSnapshotItem(
                uuid=uid.upper(),
                original_filename=str(data.get("original_filename", "")),
                date=str(data.get("date", "")),
                albums=tuple(str(x) for x in data.get("albums", [])),
                keywords=tuple(str(x) for x in data.get("keywords", [])),
                favorite=bool(data.get("favorite", False)),
                mod_ts=mod_ts,
            )
        return items

    def save_confirmed_snapshot(self, snapshot: dict[str, PhotoSnapshotItem]) -> None:
        # Confirmation does not use person names, so no second copy of them is stored.
        self.save_json_state(
            CONFIRMED_SNAPSHOT_FILE,
            {
                uid.upper(): replace(item, persons=None).to_dict()
                for uid, item in sorted(snapshot.items())
            },
        )

    def reconcile_snapshot_confirmation(
        self,
        current_snapshot: dict[str, PhotoSnapshotItem],
        *,
        watermark: float,
        now_ts: float | None = None,
    ) -> tuple[int, set[str]]:
        """Promote pending writes seen in SQLite, quarantine unwritable ones, and record tombstones.

        Tombstones are generated ONLY when a field was previously confirmed in `Photos.sqlite`
        and disappeared in `current_snapshot`, eliminating phantom tombstones and infinite
        re-add loops under async `photolibraryd` WAL flush lag.
        """
        now = time.time() if now_ts is None else now_ts
        prev_confirmed = self.load_confirmed_snapshot()
        tombstones = self.load_tombstones()
        added_tombstones = 0
        bridge_removed = self._load_bridge_removals()

        # Retry parked JXA operations when a temporarily absent asset reappears in Photos.
        parked = self.load_parked_writes()
        if parked:
            present_upper = {uid.upper() for uid in current_snapshot}
            kept = {uid: hashes for uid, hashes in parked.items() if uid not in present_upper}
            if len(kept) != len(parked):
                self.save_parked_writes(kept)

        for uid, prev_item in prev_confirmed.items():
            cur_item = current_snapshot.get(uid)
            if cur_item is None:
                continue
            cur_albums = _normalized_albums(cur_item.albums)
            for album in sorted(set(prev_item.albums)):
                if normalize_album_name(album) in cur_albums:
                    continue  # still present, possibly in another Unicode spelling
                if _pop_bridge_removal(bridge_removed, uid, album):
                    continue  # our own PhotoKit removal, not a user deletion
                nfc_album = normalize_album_name(album)
                if self.is_managed_album(album) and (uid, "album", nfc_album) not in tombstones:
                    tombstones.add((uid, "album", nfc_album))
                    added_tombstones += 1
            for kw in set(prev_item.keywords) - set(cur_item.keywords):
                if self.is_managed_keyword(kw) and (uid, "keyword", kw) not in tombstones:
                    tombstones.add((uid, "keyword", kw))
                    added_tombstones += 1

        # Drop markers already absent from a snapshot taken after the removal completed.
        for key in list(bridge_removed):
            uid, album = key
            meta = bridge_removed[key]
            cur_item = current_snapshot.get(uid)
            if (
                cur_item is not None
                and normalize_album_name(album) not in _normalized_albums(cur_item.albums)
                and watermark > float(meta["at"])
            ):
                bridge_removed.pop(key, None)

        quarantined_ops: set[str] = set()
        new_events: list[LedgerEntry] = []
        latest_by_op = _latest_entries_by_op(self.read_entries())
        resolved_intents, visible_intents = _resolve_add_intents(
            self.load_add_intents(), latest_by_op, current_snapshot, watermark=watermark, now=now
        )
        new_events.extend(visible_intents)

        for entry in latest_by_op.values():
            if entry.status == "quarantined_unwritable":
                quarantined_ops.add(f"{entry.uuid}:{entry.op_hash}")
                continue
            if entry.status != "pending_sqlite_visibility":
                continue
            cur = current_snapshot.get(entry.uuid)
            if cur is not None and _entry_visible_in_snapshot(entry, cur):
                new_events.append(
                    LedgerEntry(
                        uuid=entry.uuid,
                        op_hash=entry.op_hash,
                        status="confirmed_in_sqlite",
                        timestamp=now,
                        albums_added=entry.albums_added,
                        album_ids=entry.album_ids,
                        keywords_added=entry.keywords_added,
                        favorite=entry.favorite,
                        watermark=watermark,
                        missed_cycles=0,
                    )
                )
            elif watermark > entry.watermark:
                missed = entry.missed_cycles + 1
                next_status = (
                    "quarantined_unwritable"
                    if missed >= MAX_PENDING_MISSED_CYCLES
                    else "pending_sqlite_visibility"
                )
                if next_status == "quarantined_unwritable":
                    quarantined_ops.add(f"{entry.uuid}:{entry.op_hash}")
                new_events.append(
                    LedgerEntry(
                        uuid=entry.uuid,
                        op_hash=entry.op_hash,
                        status=next_status,
                        timestamp=now,
                        albums_added=entry.albums_added,
                        album_ids=entry.album_ids,
                        keywords_added=entry.keywords_added,
                        favorite=entry.favorite,
                        watermark=watermark,
                        missed_cycles=missed,
                    )
                )

        if new_events:
            self.append_entries(new_events)
        self.clear_add_intents(resolved_intents)
        self.save_tombstones(tombstones, now_ts=now)
        self.save_confirmed_snapshot(current_snapshot)
        self._save_bridge_removals(bridge_removed)
        return added_tombstones, quarantined_ops


def _parse_ledger_entry(raw: dict[str, Any]) -> LedgerEntry:
    return LedgerEntry(
        uuid=str(raw["uuid"]).upper(),
        op_hash=str(raw["op_hash"]),
        status=str(raw["status"]),
        timestamp=float(raw.get("timestamp", 0.0)),
        albums_added=tuple(str(x) for x in raw.get("albums_added", [])),
        album_ids={str(k): str(v) for k, v in dict(raw.get("album_ids", {})).items()},
        keywords_added=tuple(str(x) for x in raw.get("keywords_added", [])),
        favorite=raw.get("favorite"),
        watermark=float(raw.get("watermark", 0.0)),
        missed_cycles=int(raw.get("missed_cycles", 0)),
    )


def _latest_entries_by_op(entries: list[LedgerEntry]) -> dict[tuple[str, str], LedgerEntry]:
    latest: dict[tuple[str, str], LedgerEntry] = {}
    for entry in entries:
        latest[(entry.uuid, entry.op_hash)] = entry
    return latest


def _resolve_add_intents(
    intents: dict[tuple[str, str], LedgerEntry],
    latest_by_op: dict[tuple[str, str], LedgerEntry],
    snapshot: dict[str, PhotoSnapshotItem],
    *,
    watermark: float,
    now: float,
) -> tuple[set[tuple[str, str]], list[LedgerEntry]]:
    """Return the intents that are settled, and ledger rows for what they left in Photos."""
    resolved: set[tuple[str, str]] = set()
    events: list[LedgerEntry] = []
    for key, intent in intents.items():
        latest = latest_by_op.get(key)
        if latest is not None and latest.status == "pending_sqlite_visibility":
            # Killed after the success was recorded: the ledger row already tracks this write.
            resolved.add(key)
        elif watermark > intent.watermark:
            resolved.add(key)
            visible = _visible_part(intent, snapshot.get(intent.uuid))
            if visible is not None:
                events.append(replace(visible, timestamp=now, watermark=watermark))
    return resolved, events


def _visible_part(intent: LedgerEntry, item: PhotoSnapshotItem | None) -> LedgerEntry | None:
    """Return a confirmed row for the parts of `intent` seen in Photos, or None for nothing."""
    if item is None:
        return None
    present = _normalized_albums(item.albums)
    albums = tuple(a for a in intent.albums_added if normalize_album_name(a) in present)
    keywords = tuple(k for k in intent.keywords_added if k in item.keywords)
    favorite = intent.favorite if intent.favorite == item.favorite else None
    if not albums and not keywords and favorite is None:
        return None
    return replace(
        intent,
        status="confirmed_in_sqlite",
        albums_added=albums,
        album_ids={a: intent.album_ids[a] for a in albums if a in intent.album_ids},
        keywords_added=keywords,
        favorite=favorite,
    )


def _normalized_albums(albums: tuple[str, ...]) -> frozenset[str]:
    return frozenset(normalize_album_name(a) for a in albums)


def _pop_bridge_removal(live: dict[tuple[str, str], dict[str, Any]], uid: str, album: str) -> bool:
    """Pop every removal marker for `(uid, album)`, matching the album in any Unicode spelling."""
    target = (uid.upper(), normalize_album_name(album))
    keys = [k for k in live if (k[0], normalize_album_name(k[1])) == target]
    for key in keys:
        live.pop(key, None)
    return bool(keys)


def _entry_visible_in_snapshot(entry: LedgerEntry, snapshot_item: PhotoSnapshotItem) -> bool:
    albums_ok = _normalized_albums(entry.albums_added) <= _normalized_albums(snapshot_item.albums)
    keywords_ok = set(entry.keywords_added).issubset(set(snapshot_item.keywords))
    fav_ok = entry.favorite is None or snapshot_item.favorite == entry.favorite
    return albums_ok and keywords_ok and fav_ok
