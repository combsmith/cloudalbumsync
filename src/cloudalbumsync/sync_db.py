"""Signature-aware SQLite state database for dynamic skip lists and backoff quarantine."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import statistics
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, sqlite_ro_uri
from .exceptions import SkipListAbortError, UnsafePathError
from .models import (
    FileExpectation,
    LibraryChanges,
    PhotoVisibility,
    ProblemAssetRecord,
    SentPhotoRecord,
    SyncedAssetRecord,
)

SYNC_STATE_DB_NAME = "sync_state.db"
SKIP_UUIDS_FILE = "skip_uuids.txt"
PROBLEM_UUIDS_FILE = "problem_uuids.txt"
EXPORT_SIGNATURES_FILE = "export_signatures.json"
SENT_PHOTO_MAX_AGE_SECONDS = 30 * 86400
VISIBILITY_WINDOW_SECONDS = 7 * 86400
BACKOFF_SECONDS: tuple[int, ...] = (3600, 21600, 86400)  # 1h -> 6h -> 24h -> quarantine
_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)


def is_valid_uuid(value: str) -> bool:
    """Return True if `value` matches canonical hyphenated UUID format."""
    return bool(_UUID_RE.fullmatch(value.strip()))


def asset_signature(original_filename: str, date: str) -> str:
    """Stable content-relevant signature of an asset's Photos metadata."""
    raw = json.dumps([original_filename, date], ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def load_current_signatures(state_dir: Path) -> dict[str, tuple[float, str]]:
    """Read `(mod_ts, signature)` per UUID from the PhotosDB snapshot (empty if unavailable)."""
    try:
        with PinnedDir(state_dir) as pinned:
            raw = json.loads(pinned.read_text(SNAPSHOT_FILE_NAME))
    except (OSError, ValueError, UnsafePathError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, tuple[float, str]] = {}
    for uid, row in raw.items():
        if not isinstance(row, dict):
            continue
        try:
            mod_ts = float(row.get("mod_ts", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(mod_ts):
            continue
        out[str(uid).upper()] = (
            mod_ts,
            asset_signature(str(row.get("original_filename", "")), str(row.get("date", ""))),
        )
    return out


def load_export_signatures(state_dir: Path) -> dict[str, dict[str, Any]]:
    """Load export-generation signature bindings keyed by spool-relative file path."""
    try:
        with PinnedDir(state_dir) as pinned:
            raw = json.loads(pinned.read_text(EXPORT_SIGNATURES_FILE))
    except (OSError, ValueError, UnsafePathError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def save_export_signatures(state_dir: Path, mapping: dict[str, dict[str, Any]]) -> None:
    """Atomically persist export-generation signature bindings inside `state_dir`."""
    with PinnedDir(state_dir, create=True) as pinned:
        pinned.write_atomic(
            EXPORT_SIGNATURES_FILE,
            json.dumps(mapping, indent=2, sort_keys=True),
            mode=0o600,
        )


def measure_visibility(records: Iterable[SentPhotoRecord], *, now_ts: float) -> PhotoVisibility:
    """Median delay of photos first seen in the last 7 days, and every photo not seen yet.

    A clock that was set back counts as no delay.
    """
    delays: list[float] = []
    waiting: list[float] = []
    for record in records:
        if record.first_seen_at is None:
            waiting.append(max(0.0, now_ts - record.sent_at))
        elif record.first_seen_at >= now_ts - VISIBILITY_WINDOW_SECONDS:
            delays.append(max(0.0, record.first_seen_at - record.sent_at))
    return PhotoVisibility(
        measured_photos=len(delays),
        median_delay_seconds=statistics.median(delays) if delays else None,
        not_seen_photos=len(waiting),
        oldest_not_seen_seconds=max(waiting, default=None),
    )


_Presence = tuple[bool | None, float | None]  # Shared Library flag and missing time


def _presence_updates(
    present: Mapping[str, bool | None],
    known: Mapping[str, _Presence],
    gone: Iterable[str],
    snapshot_ts: float,
) -> dict[str, _Presence]:
    """Return the records of one Photos library that a new snapshot adds or changes."""
    updates: dict[str, _Presence] = {
        uid: (None, snapshot_ts) for uid in gone if uid not in known and uid not in present
    }
    for uid, flag in present.items():
        if known.get(uid) != (flag, None):
            updates[uid] = (flag, None)
    for uid, (flag, since) in known.items():
        # A later time than this snapshot means that the clock was set back.
        if uid not in present and (since is None or since > snapshot_ts):
            updates[uid] = (flag, snapshot_ts)
    return updates


SNAPSHOT_FILE_NAME = "photos_snapshot.json"


def _is_unopenable(exc: sqlite3.OperationalError) -> bool:
    """True only for open/readonly failures; schema errors (e.g. missing table) must surface."""
    msg = str(exc).lower()
    return "unable to open database" in msg or "readonly" in msg or "read-only" in msg


class SyncStateStore:
    """WAL-mode local state DB tracking synced asset signatures and stalling UUID backoff."""

    def __init__(self, state_dir: Path, *, read_only: bool = False) -> None:
        self.state_dir = state_dir.resolve()
        self.read_only = read_only
        self.db_path = self.state_dir / SYNC_STATE_DB_NAME
        if not read_only:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.state_dir, 0o700)
            self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            conn = sqlite3.connect(sqlite_ro_uri(self.db_path), uri=True, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            return conn
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 10000;")
        return conn

    def _init_schema(self) -> None:
        with contextlib.closing(self._connect()) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS synced_assets (
                    uuid TEXT PRIMARY KEY,
                    apple_mod_ts REAL NOT NULL,
                    metadata_sig TEXT NOT NULL,
                    exported_relpaths_json TEXT NOT NULL,
                    synced_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS problem_assets (
                    uuid TEXT PRIMARY KEY,
                    strikes INTEGER NOT NULL,
                    first_failed_at REAL NOT NULL,
                    next_retry_at REAL NOT NULL,
                    quarantined INTEGER NOT NULL,
                    last_error TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS file_expectations (
                    relpath TEXT PRIMARY KEY,
                    uuid TEXT NOT NULL,
                    st_size INTEGER NOT NULL,
                    st_mtime_ns INTEGER NOT NULL,
                    xmp_sha256 TEXT,
                    recorded_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_file_expectations_uuid
                    ON file_expectations (uuid);
                CREATE TABLE IF NOT EXISTS sent_photos (
                    uuid TEXT PRIMARY KEY,
                    sent_at REAL NOT NULL,
                    first_seen_at REAL
                );
                CREATE TABLE IF NOT EXISTS library_presence (
                    library_uuid TEXT NOT NULL,
                    uuid TEXT NOT NULL,
                    shared_library INTEGER,  -- NULL: unknown
                    missing_since REAL,  -- NULL: in the library
                    PRIMARY KEY (library_uuid, uuid)
                );
                CREATE TABLE IF NOT EXISTS dedup_uuids (
                    uuid TEXT PRIMARY KEY,
                    added_at REAL NOT NULL
                );
                """
            )
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def upsert_synced_assets(self, records: list[SyncedAssetRecord]) -> int:
        if not records:
            return 0
        with contextlib.closing(self._connect()) as conn, conn:
            conn.executemany(
                """
                INSERT INTO synced_assets (
                    uuid, apple_mod_ts, metadata_sig, exported_relpaths_json, synced_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET
                    apple_mod_ts = excluded.apple_mod_ts,
                    metadata_sig = excluded.metadata_sig,
                    exported_relpaths_json = excluded.exported_relpaths_json,
                    synced_at = excluded.synced_at
                """,
                [
                    (
                        r.uuid.upper(),
                        r.apple_mod_ts,
                        r.metadata_sig,
                        json.dumps(sorted(r.exported_relpaths)),
                        r.synced_at,
                    )
                    for r in records
                    if is_valid_uuid(r.uuid)
                ],
            )
        return len(records)

    def synced_count(self) -> int:
        if self.read_only and not self.db_path.is_file():
            return 0
        try:
            with contextlib.closing(self._connect()) as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM synced_assets").fetchone()
                return int(row["cnt"]) if row else 0
        except sqlite3.OperationalError as exc:
            if self.read_only and _is_unopenable(exc):
                return 0  # unreadable read-only store (e.g. 0500 dir, no WAL sidecars)
            raise

    def list_synced(self) -> dict[str, SyncedAssetRecord]:
        if self.read_only and not self.db_path.is_file():
            return {}
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM synced_assets").fetchall()
        return {
            str(r["uuid"]): SyncedAssetRecord(
                uuid=str(r["uuid"]),
                apple_mod_ts=float(r["apple_mod_ts"]),
                metadata_sig=str(r["metadata_sig"]),
                exported_relpaths=tuple(json.loads(str(r["exported_relpaths_json"]))),
                synced_at=float(r["synced_at"]),
            )
            for r in rows
        }

    def replace_file_expectations(self, expectations: Sequence[FileExpectation]) -> int:
        """Replace every row of each listed asset UUID with `expectations` in one transaction.

        Relpaths are stored byte-for-byte as rsync sent them (no NFC normalisation).
        """
        if not expectations:
            return 0
        uuids = sorted({e.uuid.upper() for e in expectations})
        with contextlib.closing(self._connect()) as conn, conn:
            conn.executemany("DELETE FROM file_expectations WHERE uuid = ?", [(u,) for u in uuids])
            # A relpath re-used by another asset now holds the newest transfer's file.
            conn.executemany(
                "DELETE FROM file_expectations WHERE relpath = ?",
                [(e.relpath,) for e in expectations],
            )
            conn.executemany(
                "INSERT INTO file_expectations ("
                "relpath, uuid, st_size, st_mtime_ns, xmp_sha256, recorded_at"
                ") VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        e.relpath,
                        e.uuid.upper(),
                        e.st_size,
                        e.st_mtime_ns,
                        e.xmp_sha256,
                        e.recorded_at,
                    )
                    for e in expectations
                ],
            )
        return len(expectations)

    def _has_table(self, conn: sqlite3.Connection, name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def list_file_expectations(self) -> dict[str, FileExpectation]:
        """Return expectations keyed by relpath (empty for a read-only v0.1.0 database)."""
        if self.read_only and not self.db_path.is_file():
            return {}
        with contextlib.closing(self._connect()) as conn:
            # A read-only store cannot run the schema upgrade; only the absent table is benign.
            if self.read_only and not self._has_table(conn, "file_expectations"):
                return {}
            rows = conn.execute(
                "SELECT relpath, uuid, st_size, st_mtime_ns, xmp_sha256, recorded_at "
                "FROM file_expectations ORDER BY relpath"
            ).fetchall()
        return {
            str(r["relpath"]): FileExpectation(
                relpath=str(r["relpath"]),
                uuid=str(r["uuid"]),
                st_size=int(r["st_size"]),
                st_mtime_ns=int(r["st_mtime_ns"]),
                xmp_sha256=None if r["xmp_sha256"] is None else str(r["xmp_sha256"]),
                recorded_at=float(r["recorded_at"]),
            )
            for r in rows
        }

    def add_new_sent_photos(self, records: Sequence[SyncedAssetRecord]) -> None:
        """Record the send time of each photo that is not in `synced_assets` yet.

        Call this before `upsert_synced_assets`. An existing record keeps its time: a photo sent
        again after an interrupted run reached the NAS the first time.
        """
        if not records:
            return
        with contextlib.closing(self._connect()) as conn, conn:
            conn.executemany(
                "INSERT OR IGNORE INTO sent_photos (uuid, sent_at) "
                "SELECT :uuid, :sent_at "
                "WHERE NOT EXISTS (SELECT 1 FROM synced_assets WHERE uuid = :uuid)",
                [{"uuid": r.uuid.upper(), "sent_at": r.synced_at} for r in records],
            )

    def mark_photos_seen(self, uuids: Iterable[str], *, seen_at: float) -> None:
        """Set the first-seen time of recorded photos that have none yet."""
        rows = [(seen_at, uid) for uid in sorted({u.upper() for u in uuids})]
        if not rows:
            return
        with contextlib.closing(self._connect()) as conn, conn:
            conn.executemany(
                "UPDATE sent_photos SET first_seen_at = ? WHERE uuid = ? AND first_seen_at IS NULL",
                rows,
            )

    def delete_old_sent_photos(self, *, now_ts: float) -> None:
        """Delete records of photos sent more than 30 days ago, seen in Immich or not."""
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM sent_photos WHERE sent_at < ?", (now_ts - SENT_PHOTO_MAX_AGE_SECONDS,)
            )

    def list_sent_photos(self) -> dict[str, SentPhotoRecord]:
        """Return the records keyed by UUID (empty for a read-only database without the table)."""
        if self.read_only and not self.db_path.is_file():
            return {}
        with contextlib.closing(self._connect()) as conn:
            if self.read_only and not self._has_table(conn, "sent_photos"):
                return {}
            rows = conn.execute(
                "SELECT uuid, sent_at, first_seen_at FROM sent_photos ORDER BY uuid"
            ).fetchall()
        return {
            str(r["uuid"]): SentPhotoRecord(
                uuid=str(r["uuid"]),
                sent_at=float(r["sent_at"]),
                first_seen_at=None if r["first_seen_at"] is None else float(r["first_seen_at"]),
            )
            for r in rows
        }

    def update_library_presence(
        self,
        library_uuid: str,
        snapshot: Mapping[str, bool | None],
        *,
        snapshot_ts: float,
        gone_before: Iterable[str] = (),
    ) -> LibraryChanges | None:
        """Record which photos are in the Photos library, and since when the others are missing.

        `snapshot` maps each photo to its Shared Library flag (None: unknown). `gone_before` are
        archived photos the manifest lists as gone; their time starts now if they have no record.
        Returns None and records nothing for an empty snapshot.

        A photo that left before it was archived is recorded too, because its files can still be in
        the spool. Look up `synced_assets` to know whether a missing photo is archived.
        """
        if not snapshot:
            return None
        library = library_uuid.upper()
        present = {uid.upper(): flag for uid, flag in snapshot.items()}
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            known: dict[str, _Presence] = {}
            elsewhere: set[str] = set()
            for row in conn.execute("SELECT * FROM library_presence"):
                if row["library_uuid"] == library:
                    known[row["uuid"]] = (row["shared_library"], row["missing_since"])
                else:
                    elsewhere.add(row["uuid"])
            # The manifest of this library can also list photos synced from an earlier library.
            gone = {uid.upper() for uid in gone_before} - elsewhere
            updates = _presence_updates(present, known, gone, snapshot_ts)
            conn.executemany(
                "INSERT OR REPLACE INTO library_presence "
                "(library_uuid, uuid, shared_library, missing_since) VALUES (?, ?, ?, ?)",
                [(library, uid, flag, since) for uid, (flag, since) in updates.items()],
            )
        return LibraryChanges(
            left=sum(since is None for uid, (_, since) in known.items() if uid not in present),
            returned=sum(since is not None for uid, (_, since) in known.items() if uid in present),
        )

    def add_dedup_uuids(self, uuids: Iterable[str], *, now_ts: float | None = None) -> int:
        """Permanently skip photos whose content is already archived under another UUID.

        Invalid UUIDs are ignored. A stored UUID keeps its first time. Returns the number of
        UUIDs that were not stored before.
        """
        now = time.time() if now_ts is None else now_ts
        rows = [
            (uid, now) for uid in sorted({u.strip().upper() for u in uuids if is_valid_uuid(u)})
        ]
        if not rows:
            return 0
        with contextlib.closing(self._connect()) as conn, conn:
            cur = conn.executemany(
                "INSERT OR IGNORE INTO dedup_uuids (uuid, added_at) VALUES (?, ?)", rows
            )
            return cur.rowcount

    def list_dedup_uuids(self) -> set[str]:
        """Return the stored UUIDs (empty for a read-only database without the table)."""
        if self.read_only and not self.db_path.is_file():
            return set()
        with contextlib.closing(self._connect()) as conn:
            if self.read_only and not self._has_table(conn, "dedup_uuids"):
                return set()
            rows = conn.execute("SELECT uuid FROM dedup_uuids").fetchall()
        return {str(r["uuid"]) for r in rows}

    def dedup_count(self) -> int:
        """Return the number of stored UUIDs (0 for a read-only database without the table)."""
        return len(self.list_dedup_uuids())

    def compute_skip_uuids(
        self,
        current_signatures: dict[str, tuple[float, str]] | None = None,
        *,
        extra_dedup_uuids: set[str] | None = None,
        min_floor: int | None = None,
    ) -> list[str]:
        """Emit skip UUIDs only for assets whose Apple mod timestamp and metadata match.

        The UUIDs from `add_dedup_uuids` are always included, whatever their signature.
        """
        synced = self.list_synced()
        if min_floor is not None and len(synced) < min_floor:
            raise SkipListAbortError(
                f"Synced asset count ({len(synced)}) dropped below safety floor ({min_floor}); "
                "refusing to shrink skip list or prune spool."
            )
        skip = self.list_dedup_uuids()
        # Fail closed: without a current Photos signature or bound export signature no synced
        # asset is skipped, so edited or unbound assets are re-exported, not silently frozen.
        for asset_uuid, rec in synced.items():
            if not rec.metadata_sig or rec.apple_mod_ts < 0.0:
                continue
            cur = (current_signatures or {}).get(asset_uuid)
            if cur is None:
                continue
            cur_mod, cur_sig = cur
            if abs(cur_mod - rec.apple_mod_ts) < 1e-3 and cur_sig == rec.metadata_sig:
                skip.add(asset_uuid)
        if extra_dedup_uuids:
            skip.update(u.upper() for u in extra_dedup_uuids if is_valid_uuid(u))
        return sorted(skip)

    def write_skip_and_problem_files(
        self,
        *,
        current_signatures: dict[str, tuple[float, str]] | None = None,
        extra_dedup_uuids: set[str] | None = None,
        now_ts: float | None = None,
        min_floor: int | None = None,
    ) -> tuple[int, int]:
        """Atomically write `skip_uuids.txt` and `problem_uuids.txt` inside `state_dir`."""
        skip_uuids = self.compute_skip_uuids(
            current_signatures=current_signatures,
            extra_dedup_uuids=extra_dedup_uuids,
            min_floor=min_floor,
        )
        active_problems = self.active_problem_uuids(now_ts=now_ts)
        with PinnedDir(self.state_dir) as pinned:
            pinned.write_atomic(
                SKIP_UUIDS_FILE,
                "\n".join(skip_uuids) + ("\n" if skip_uuids else ""),
                mode=0o600,
            )
            pinned.write_atomic(
                PROBLEM_UUIDS_FILE,
                "\n".join(active_problems) + ("\n" if active_problems else ""),
                mode=0o600,
            )
        return len(skip_uuids), len(active_problems)

    def record_problem_strike(
        self,
        asset_uuid: str,
        *,
        error: str,
        now_ts: float | None = None,
    ) -> ProblemAssetRecord:
        """Increment failure strikes using cooldown (`1h -> 6h -> 24h -> quarantine`)."""
        clean_uuid = asset_uuid.strip().upper()
        if not is_valid_uuid(clean_uuid):
            raise ValueError(f"Invalid asset UUID: {asset_uuid!r}")
        now = time.time() if now_ts is None else now_ts
        with contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT strikes, first_failed_at FROM problem_assets WHERE uuid = ?",
                (clean_uuid,),
            ).fetchone()
            strikes = int(row["strikes"]) + 1 if row else 1
            first_failed = float(row["first_failed_at"]) if row else now
            quarantined = strikes > len(BACKOFF_SECONDS)
            next_retry = 0.0 if quarantined else now + BACKOFF_SECONDS[strikes - 1]
            conn.execute(
                """
                INSERT INTO problem_assets (
                    uuid, strikes, first_failed_at, next_retry_at, quarantined, last_error
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET
                    strikes = excluded.strikes,
                    next_retry_at = excluded.next_retry_at,
                    quarantined = excluded.quarantined,
                    last_error = excluded.last_error
                """,
                (clean_uuid, strikes, first_failed, next_retry, int(quarantined), error[:500]),
            )
        return ProblemAssetRecord(
            uuid=clean_uuid,
            strikes=strikes,
            first_failed_at=first_failed,
            next_retry_at=next_retry,
            quarantined=quarantined,
            last_error=error[:500],
        )

    def active_problem_uuids(self, *, now_ts: float | None = None) -> list[str]:
        if self.read_only and not self.db_path.is_file():
            return []
        now = time.time() if now_ts is None else now_ts
        with contextlib.closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT uuid FROM problem_assets "
                "WHERE quarantined = 1 OR next_retry_at > ? ORDER BY uuid",
                (now,),
            ).fetchall()
        return [str(r["uuid"]) for r in rows]

    def list_problem_assets(self) -> list[ProblemAssetRecord]:
        if self.read_only and not self.db_path.is_file():
            return []
        try:
            with contextlib.closing(self._connect()) as conn:
                rows = conn.execute(
                    "SELECT * FROM problem_assets ORDER BY quarantined DESC, strikes DESC, uuid"
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if self.read_only and _is_unopenable(exc):
                return []  # unreadable read-only store (e.g. 0500 dir, no WAL sidecars)
            raise
        return [
            ProblemAssetRecord(
                uuid=str(r["uuid"]),
                strikes=int(r["strikes"]),
                first_failed_at=float(r["first_failed_at"]),
                next_retry_at=float(r["next_retry_at"]),
                quarantined=bool(r["quarantined"]),
                last_error=str(r["last_error"]),
            )
            for r in rows
        ]

    def clear_problem_assets(
        self, *, asset_uuid: str | None = None, clear_all: bool = False
    ) -> int:
        with contextlib.closing(self._connect()) as conn, conn:
            if clear_all:
                cur = conn.execute("DELETE FROM problem_assets")
                return int(cur.rowcount or 0)
            if asset_uuid:
                cur = conn.execute(
                    "DELETE FROM problem_assets WHERE uuid = ?", (asset_uuid.strip().upper(),)
                )
                return int(cur.rowcount or 0)
        return 0

    def summary(self) -> dict[str, Any]:
        problems = self.list_problem_assets()
        return {
            "synced_count": self.synced_count(),
            "problem_count": len(problems),
            "quarantined_count": sum(1 for p in problems if p.quarantined),
        }
