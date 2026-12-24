"""Append-only provenance ledger with two-phase WAL-lag confirmation and tombstones."""

from __future__ import annotations

import json
import time
from collections import deque
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, bounded_iter_jsonl
from .models import LedgerEntry, PhotoSnapshotItem, TombstoneRecord

LEDGER_FILE = "bridge_writes.jsonl"
APPLIED_STATE_FILE = "applied_state.json"
MISSING_STATE_FILE = "missing_state.json"
REMOVED_STATE_FILE = "removed_state.json"
TOMBSTONES_FILE = "tombstones.json"
CONFIRMED_SNAPSHOT_FILE = "confirmed_snapshot.json"
BRIDGE_REMOVALS_FILE = "bridge_removals.json"
MAX_PENDING_MISSED_CYCLES = 2


class ProvenanceLedger:
    """Manages write provenance, two-phase confirmation, tombstones, and namespace guards."""

    def __init__(
        self,
        state_dir: Path,
        *,
        managed_album_prefixes: tuple[str, ...] = ("Immich/",),
        managed_keyword_prefixes: tuple[str, ...] = ("immich:",),
        protected_albums: tuple[str, ...] = (),
        create: bool = True,
    ) -> None:
        self.state_dir = state_dir.resolve()
        if create:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        self.managed_album_prefixes = managed_album_prefixes
        self.managed_keyword_prefixes = managed_keyword_prefixes
        self.protected_albums = frozenset(protected_albums)

    def is_managed_album(self, album_name: str) -> bool:
        if not album_name or album_name in self.protected_albums:
            return False
        return any(album_name.startswith(prefix) for prefix in self.managed_album_prefixes)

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

    def can_remove_album(self, asset_uuid: str, album_name: str) -> bool:
        """Allow PhotoKit removal strictly for bridge-written managed non-protected albums."""
        if not self.is_managed_album(album_name):
            return False
        written = self.bridge_written_albums().get(asset_uuid.upper(), {})
        return album_name in written

    def load_json_state(self, filename: str, default: Any) -> Any:
        path = self.state_dir / filename
        if not path.exists():
            return default
        with PinnedDir(self.state_dir) as pinned:
            return json.loads(pinned.read_text(filename))

    def save_json_state(self, filename: str, data: Any) -> None:
        with PinnedDir(self.state_dir) as pinned:
            pinned.write_atomic(filename, json.dumps(data, indent=2, sort_keys=True), mode=0o600)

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
        self.save_json_state(
            CONFIRMED_SNAPSHOT_FILE,
            {uid.upper(): item.to_dict() for uid, item in sorted(snapshot.items())},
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
        missing_state = self.load_json_state(MISSING_STATE_FILE, {})
        if isinstance(missing_state, dict) and missing_state:
            present_upper = {uid.upper() for uid in current_snapshot}
            kept_missing = {
                str(uid).upper(): val
                for uid, val in missing_state.items()
                if str(uid).upper() not in present_upper
            }
            if len(kept_missing) != len(missing_state):
                self.save_json_state(MISSING_STATE_FILE, kept_missing)

        for uid, prev_item in prev_confirmed.items():
            cur_item = current_snapshot.get(uid)
            if cur_item is None:
                continue
            for album in set(prev_item.albums) - set(cur_item.albums):
                if bridge_removed.pop((uid.upper(), album), None) is not None:
                    continue  # our own PhotoKit removal, not a user deletion
                if self.is_managed_album(album) and (uid, "album", album) not in tombstones:
                    tombstones.add((uid, "album", album))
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
                and album not in cur_item.albums
                and watermark > float(meta["at"])
            ):
                bridge_removed.pop(key, None)

        quarantined_ops: set[str] = set()
        new_events: list[LedgerEntry] = []
        latest_by_op = _latest_entries_by_op(self.read_entries())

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


def _entry_visible_in_snapshot(entry: LedgerEntry, snapshot_item: PhotoSnapshotItem) -> bool:
    albums_ok = set(entry.albums_added).issubset(set(snapshot_item.albums))
    keywords_ok = set(entry.keywords_added).issubset(set(snapshot_item.keywords))
    fav_ok = entry.favorite is None or snapshot_item.favorite == entry.favorite
    return albums_ok and keywords_ok and fav_ok
