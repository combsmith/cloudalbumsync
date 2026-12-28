"""`cas migrate`: seed `state_dir` from a legacy osxphotos + JSONL setup (#260)."""

from __future__ import annotations

import json
import os
import posixpath
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config
from cloudalbumsync.exceptions import CloudAlbumSyncError, ConfigError, UnsafePathError
from cloudalbumsync.ledger import CONFIRMED_SNAPSHOT_FILE, LEDGER_FILE, ProvenanceLedger
from cloudalbumsync.legacy_import import MigrateInputs, run_migrate
from cloudalbumsync.lock import RunLock
from cloudalbumsync.models import AppConfig, LedgerEntry, PhotoSnapshotItem, SyncedAssetRecord
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE, SNAPSHOT_SHA_FILE, load_saved_snapshot
from cloudalbumsync.reconciler import compute_op_hash
from cloudalbumsync.sync_db import (
    EXPORT_SIGNATURES_FILE,
    SKIP_UUIDS_FILE,
    SyncStateStore,
    asset_signature,
    load_current_signatures,
    load_export_signatures,
)
from cloudalbumsync.transfer import capture_spool_manifest, load_completed_export_records

DATE = "2024-05-01T10:00:00+02:00"
MODIFIED = "2024-06-01T00:00:00+00:00"
MODIFIED_TS = datetime(2024, 6, 1, tzinfo=UTC).timestamp()
APPLIED = "2024-07-01T12:00:00Z"
APPLIED_TS = datetime(2024, 7, 1, 12, tzinfo=UTC).timestamp()


def _uuid(n: int) -> str:
    return f"{n:08X}-0000-4000-8000-{n:012X}"


def _name(n: int) -> str:
    return f"IMG_{n}.HEIC"


def _rel(n: int) -> str:
    return f"2024/05/01/IMG_{n}.heic"


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"state_dir: {tmp_path / 'state'}\n"
        f"spool:\n  dir: {tmp_path / 'spool'}\n"
        "nas:\n  host: nas.example\n  user: tester\n  remote_path: /volume1/photos\n"
        "immich:\n  mode: disabled\n"
        f"photos:\n  library_path: {tmp_path / 'Test.photoslibrary'}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    return load_config(path)


def _export_db(
    path: Path,
    rows: dict[str, int],
    *,
    info: dict[int, object] | None = None,
    sizes: dict[str, int | None] | None = None,
    wal: bool = False,
) -> Path:
    """Write `{filepath: photo number}`; `info` maps a photo number to its `photoinfo` value."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        if sizes is None:
            conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
            conn.executemany(
                "INSERT INTO export_data VALUES (?, ?)", [(_uuid(n), p) for p, n in rows.items()]
            )
        else:
            conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT, dest_size INTEGER)")
            conn.executemany(
                "INSERT INTO export_data VALUES (?, ?, ?)",
                [(_uuid(n), p, sizes.get(p)) for p, n in rows.items()],
            )
        if info is not None:
            conn.execute("CREATE TABLE photoinfo (uuid TEXT, photoinfo JSON)")
            conn.executemany(
                "INSERT INTO photoinfo VALUES (?, ?)",
                [
                    (_uuid(n), value if isinstance(value, str) else json.dumps(value))
                    for n, value in info.items()
                ],
            )
    return path


def _photoinfo(n: int, modified: str | None = MODIFIED) -> dict[str, object]:
    return {"original_filename": _name(n), "date": DATE, "date_modified": modified}


def _jsonl(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def _snapshot_row(n: int, **extra: object) -> dict[str, Any]:
    return {
        "uuid": _uuid(n),
        "original_filename": _name(n),
        "date": DATE,
        "albums": ["Immich/Trip"],
        "keywords": ["immich:sun"],
        "favorite": True,
        "mod_ts": MODIFIED_TS,
        **extra,
    }


def _lines(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def inputs(tmp_path: Path) -> MigrateInputs:
    """Photos 1 and 2 are exported, 3 is a duplicate, 4 stalls."""
    return MigrateInputs(
        export_db=_export_db(
            tmp_path / "legacy.db",
            {_rel(1): 1, f"{_rel(1)}.xmp": 1, _rel(2): 2},
            info={1: _photoinfo(1), 2: _photoinfo(2, None)},
        ),
        dedup_uuids=_lines(tmp_path / "dedup.txt", "# duplicates", "", _uuid(3).lower()),
        problem_uuids=_lines(tmp_path / "problems.txt", _uuid(4)),
        snapshot_jsonl=_jsonl(
            tmp_path / "snapshot.jsonl",
            [_snapshot_row(1), _snapshot_row(2, mod_ts=0.0), _snapshot_row(5)],
        ),
        bridge_writes_jsonl=_jsonl(
            tmp_path / "writes.jsonl",
            [
                {
                    "uuid": _uuid(1),
                    "op_hash": "abc",
                    "albums_added": ["Immich/Trip"],
                    "keywords_added": ["immich:sun"],
                    "applied_at": APPLIED,
                },
                {"uuid": _uuid(2), "albums_added": ["Immich/Trip"], "applied_at": APPLIED_TS},
            ],
        ),
    )


def _tree(root: Path) -> dict[str, tuple[int, int, bytes]]:
    return {
        str(p.relative_to(root)): (
            p.stat().st_mtime_ns,
            p.stat().st_mode,
            p.read_bytes() if p.is_file() else b"",
        )
        for p in [root, *root.rglob("*")]
    }


def _skip_uuids(cfg: AppConfig) -> list[str]:
    return (cfg.state_dir / SKIP_UUIDS_FILE).read_text(encoding="utf-8").split()


EXPECTED = {
    "export_uuids": 2,
    "dedup_uuids": 1,
    "problem_uuids": 1,
    "snapshot_uuids": 3,
    "ledger_entries_imported": 2,
    "skip_uuids_total": 3,
}


def test_live_run_seeds_the_whole_state(cfg: AppConfig, inputs: MigrateInputs) -> None:
    assert run_migrate(cfg, inputs) == {"dry_run": False, **EXPECTED}

    store = SyncStateStore(cfg.state_dir, read_only=True)
    synced = store.list_synced()
    assert synced[_uuid(1)].exported_relpaths == (_rel(1), f"{_rel(1)}.xmp")
    assert synced[_uuid(1)].apple_mod_ts == MODIFIED_TS
    assert synced[_uuid(1)].metadata_sig == asset_signature(_name(1), DATE)
    assert _skip_uuids(cfg) == [_uuid(1), _uuid(2), _uuid(3)]
    [problem] = store.list_problem_assets()
    assert (problem.uuid, problem.strikes) == (_uuid(4), 1)
    assert problem.last_error == "imported from legacy problem list"
    ledger = ProvenanceLedger(cfg.state_dir)
    assert [(e.op_hash, e.status, e.timestamp) for e in ledger.read_entries()] == [
        ("abc", "confirmed_in_sqlite", APPLIED_TS),
        (
            compute_op_hash(
                albums_to_add=("Immich/Trip",),
                albums_to_remove=(),
                keywords_to_add=(),
                favorite=None,
            ),
            "confirmed_in_sqlite",
            APPLIED_TS,
        ),
    ]
    confirmed = ledger.load_confirmed_snapshot()
    assert confirmed == load_saved_snapshot(cfg.state_dir)
    assert confirmed[_uuid(5)] == PhotoSnapshotItem(
        _uuid(5), _name(5), DATE, ("Immich/Trip",), ("immich:sun",), True, MODIFIED_TS
    )
    names = {p.name for p in cfg.state_dir.iterdir()}
    assert {"export.db", SNAPSHOT_FILE, SNAPSHOT_SHA_FILE, CONFIRMED_SNAPSHOT_FILE} <= names
    assert not [n for n in names if n.startswith(".cas-migrate") or n == "run.lock"]
    for name in ("export.db", SNAPSHOT_FILE, SNAPSHOT_SHA_FILE):
        assert (cfg.state_dir / name).stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("seeded", [False, True])
def test_dry_run_changes_no_file_and_predicts_the_live_run(
    cfg: AppConfig, inputs: MigrateInputs, seeded: bool
) -> None:
    if seeded:
        SyncStateStore(cfg.state_dir).add_dedup_uuids([_uuid(9)])
        ProvenanceLedger(cfg.state_dir).append_entries(
            [LedgerEntry(_uuid(1), "abc", "confirmed_in_sqlite", 1.0)]
        )
    before = _tree(cfg.state_dir) if seeded else None
    planned = run_migrate(cfg, inputs, dry_run=True)
    if before is None:
        assert not cfg.state_dir.exists()
    else:
        assert _tree(cfg.state_dir) == before
        assert (planned["ledger_entries_imported"], planned["skip_uuids_total"]) == (1, 4)
    assert planned["dry_run"] is True
    assert run_migrate(cfg, inputs) == {**planned, "dry_run": False}


def test_dry_run_leaves_wal_databases_in_state_dir_alone(cfg: AppConfig) -> None:
    """SQLite writes `-shm` files next to a WAL database even for a read-only connection."""
    export = _export_db(cfg.state_dir / "export.db", {_rel(1): 1}, info={}, wal=True)
    before = _tree(cfg.state_dir)
    summary = run_migrate(cfg, MigrateInputs(export_db=export), dry_run=True)
    assert summary["export_uuids"] == 1
    assert _tree(cfg.state_dir) == before


def test_repeated_run_is_idempotent(cfg: AppConfig, inputs: MigrateInputs) -> None:
    first = run_migrate(cfg, inputs)
    store = SyncStateStore(cfg.state_dir)
    store.add_dedup_uuids([_uuid(9)])
    problems, synced = store.list_problem_assets(), store.list_synced()
    ledger_text = (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8")

    second = run_migrate(cfg, inputs)

    assert second == {**first, "ledger_entries_imported": 0, "skip_uuids_total": 4}
    assert (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8") == ledger_text
    assert store.list_dedup_uuids() == {_uuid(3), _uuid(9)}
    assert store.list_problem_assets() == problems
    assert store.list_synced() == synced


def test_later_state_of_cas_wins_over_a_repeated_import(
    cfg: AppConfig, inputs: MigrateInputs
) -> None:
    """An edit that `cas` has not exported yet must not be marked as synced."""
    run_migrate(cfg, inputs)
    edited = _snapshot_row(1, mod_ts=MODIFIED_TS + 60, albums=["Immich/New"])
    (cfg.state_dir / SNAPSHOT_FILE).write_text(json.dumps({_uuid(1): edited}), encoding="utf-8")
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.save_confirmed_snapshot(load_saved_snapshot(cfg.state_dir))

    run_migrate(cfg, MigrateInputs(export_db=inputs.export_db))
    assert _uuid(1) not in _skip_uuids(cfg)
    run_migrate(cfg, inputs)
    assert _uuid(1) not in _skip_uuids(cfg)
    assert ledger.load_confirmed_snapshot()[_uuid(1)].albums == ("Immich/New",)
    assert load_saved_snapshot(cfg.state_dir)[_uuid(1)].albums == ("Immich/New",)


def test_unsigned_synced_record_gets_a_signature(cfg: AppConfig, inputs: MigrateInputs) -> None:
    SyncStateStore(cfg.state_dir).upsert_synced_assets(
        [SyncedAssetRecord(_uuid(1), -1.0, "", (_rel(1),), 1.0)]
    )
    run_migrate(cfg, inputs)
    assert _uuid(1) in _skip_uuids(cfg)


def test_albums_removed_cancels_only_earlier_additions(cfg: AppConfig, tmp_path: Path) -> None:
    def row(n: int, op: str, added: list[str], removed: list[str] | None = None) -> dict[str, Any]:
        return {"uuid": _uuid(n), "op_hash": op, "albums_added": added, "albums_removed": removed}

    writes = _jsonl(
        tmp_path / "w.jsonl",
        [
            row(1, "a", ["Immich/Caf\u00e9", "Immich/Keep"]),
            row(2, "a", ["Immich/Caf\u00e9"]),
            row(1, "b", [], ["Immich/Cafe\u0301"]),  # the same name in another Unicode spelling
            row(3, "a", ["Immich/Gone"]),
            row(3, "b", [], ["Immich/Gone"]),
            row(4, "a", ["Immich/Back"]),
            row(4, "b", [], ["Immich/Back"]),
            row(4, "a", ["Immich/Back"]),
        ],
    )
    summary = run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=writes))
    assert summary["ledger_entries_imported"] == 3
    assert ProvenanceLedger(cfg.state_dir).bridge_written_albums() == {
        _uuid(1): {"Immich/Keep": ""},
        _uuid(2): {"Immich/Caf\u00e9": ""},
        _uuid(4): {"Immich/Back": ""},
    }


def test_rows_of_one_operation_are_merged_and_failed_rows_ignored(
    cfg: AppConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The ledger keeps only the latest row per operation, so two rows would lose an album."""
    base = {"uuid": _uuid(1), "op_hash": "a"}
    writes = _jsonl(
        tmp_path / "w.jsonl",
        [
            {**base, "albums_added": ["Immich/A"], "album_ids": {"Immich/A": "id-a"}},
            {**base, "albums_added": ["Immich/B"], "timestamp": "12.5", "status": "ok"},
            {**base, "albums_added": ["Immich/C"], "status": "failed"},
            {"uuid": "not-a-uuid", "albums_added": ["Immich/D"]},
            {"uuid": _uuid(2), "favorite": True, "applied_at": "yesterday"},
        ],
    )
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=writes))
    ledger = ProvenanceLedger(cfg.state_dir)
    merged, favorite = ledger.read_entries()
    assert ledger.bridge_written_albums()[_uuid(1)] == {"Immich/A": "id-a", "Immich/B": ""}
    assert merged.timestamp == 12.5
    assert (favorite.favorite, favorite.timestamp) == (True, 0.0)
    err = caplog.text
    assert "Ignored 1 rows of --bridge-writes-jsonl: without a valid UUID" in err
    assert "Ignored 1 rows of --bridge-writes-jsonl: with the status of a failed write" in err
    assert "not-a-uuid" not in err


def test_signature_falls_back_to_photoinfo(cfg: AppConfig, tmp_path: Path) -> None:
    export = _export_db(
        tmp_path / "legacy.db",
        {_rel(n): n for n in range(1, 6)},
        info={
            1: _photoinfo(1),
            2: _photoinfo(2, None),
            3: "{broken",
            4: ["list"],
            6: _photoinfo(6),
        },
    )
    run_migrate(cfg, MigrateInputs(export_db=export))
    synced = SyncStateStore(cfg.state_dir).list_synced()
    found = {n: (synced[_uuid(n)].apple_mod_ts, synced[_uuid(n)].metadata_sig) for n in range(1, 6)}
    assert found == {
        1: (MODIFIED_TS, asset_signature(_name(1), DATE)),
        2: (0.0, asset_signature(_name(2), DATE)),
        3: (0.0, ""),
        4: (0.0, ""),
        5: (0.0, ""),
    }
    assert _skip_uuids(cfg) == []  # nothing is skipped until a Photos snapshot confirms it


def test_snapshot_without_mod_ts_uses_the_time_from_photoinfo(
    cfg: AppConfig, inputs: MigrateInputs, tmp_path: Path
) -> None:
    rows = [_snapshot_row(1, mod_ts=None), _snapshot_row(2, mod_ts=MODIFIED)]
    snapshot = _jsonl(tmp_path / "s.jsonl", rows)
    run_migrate(cfg, MigrateInputs(export_db=inputs.export_db, snapshot_jsonl=snapshot))
    sigs = load_current_signatures(cfg.state_dir)
    assert [sigs[_uuid(n)][0] for n in (1, 2)] == [MODIFIED_TS, MODIFIED_TS]
    assert _skip_uuids(cfg) == [_uuid(1), _uuid(2)]


def test_existing_photos_snapshot_supplies_signatures_and_is_kept(
    cfg: AppConfig, tmp_path: Path
) -> None:
    cfg.state_dir.mkdir()
    text = json.dumps({_uuid(1): _snapshot_row(1, mod_ts=77.0)})
    (cfg.state_dir / SNAPSHOT_FILE).write_text(text, encoding="utf-8")
    export = _export_db(tmp_path / "legacy.db", {_rel(1): 1}, info={1: _photoinfo(1)})
    snapshot = _jsonl(tmp_path / "s.jsonl", [_snapshot_row(2)])
    run_migrate(cfg, MigrateInputs(export_db=export, snapshot_jsonl=snapshot))
    assert _skip_uuids(cfg) == [_uuid(1)]
    assert (cfg.state_dir / SNAPSHOT_FILE).read_text(encoding="utf-8") == text
    assert not (cfg.state_dir / SNAPSHOT_SHA_FILE).exists()
    assert set(ProvenanceLedger(cfg.state_dir).load_confirmed_snapshot()) == {_uuid(2)}


def test_export_paths_are_made_relative_to_the_spool(
    cfg: AppConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spool = cfg.spool.dir
    export = _export_db(
        tmp_path / "legacy.db",
        {
            str(spool / _rel(1)): 1,
            f"./2024/./x/../{_rel(2)}": 2,
            "/elsewhere/IMG_3.heic": 3,
            "../IMG_4.heic": 4,
        },
    )
    summary = run_migrate(cfg, MigrateInputs(export_db=export))
    assert summary["export_uuids"] == 2
    synced = SyncStateStore(cfg.state_dir).list_synced()
    assert {u: r.exported_relpaths for u, r in synced.items()} == {
        _uuid(1): (_rel(1),),
        _uuid(2): (f"2024/{_rel(2)}",),
    }
    assert "Ignored 2 rows of --export-db" in caplog.text


def test_export_db_copy_includes_the_wal(cfg: AppConfig, tmp_path: Path) -> None:
    export = _export_db(tmp_path / "legacy.db", {_rel(1): 1}, wal=True)
    with closing(sqlite3.connect(export)) as open_conn:
        open_conn.execute("INSERT INTO export_data VALUES (?, ?)", (_uuid(2), _rel(2)))
        open_conn.commit()
        assert (tmp_path / "legacy.db-wal").stat().st_size > 0
        summary = run_migrate(cfg, MigrateInputs(export_db=export))
    assert summary["export_uuids"] == 2
    with closing(sqlite3.connect(cfg.state_dir / "export.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM export_data").fetchone() == (2,)


def test_export_db_already_in_state_dir_is_used_in_place(cfg: AppConfig) -> None:
    export = _export_db(cfg.state_dir / "export.db", {_rel(1): 1})
    before = (export.stat().st_ino, export.read_bytes())
    assert run_migrate(cfg, MigrateInputs(export_db=export))["export_uuids"] == 1
    assert (export.stat().st_ino, export.read_bytes()) == before


def test_in_place_export_db_gets_canonical_paths(cfg: AppConfig) -> None:
    export = _export_db(cfg.state_dir / "export.db", {"2024/x/../IMG_1.heic": 1})
    assert run_migrate(cfg, MigrateInputs(export_db=export))["export_uuids"] == 1
    with closing(sqlite3.connect(cfg.state_dir / "export.db")) as conn:
        paths = {row[0] for row in conn.execute("SELECT filepath FROM export_data")}
    assert paths == {"2024/IMG_1.heic"}


def _state_paths(cfg: AppConfig) -> set[str]:
    with closing(sqlite3.connect(cfg.state_dir / "export.db")) as conn:
        return {row[0] for row in conn.execute("SELECT filepath FROM export_data")}


@pytest.mark.parametrize(
    ("existing", "expected"),
    [
        ({}, {_rel(1), _rel(2)}),  # empty: replaced
        ({_rel(1): 1}, {_rel(1), _rel(2)}),  # older copy: replaced
        ({_rel(1): 1, _rel(2): 2, _rel(3): 3}, {_rel(1), _rel(2), _rel(3)}),  # newer: kept
    ],
)
def test_existing_export_db_never_loses_rows(
    cfg: AppConfig, inputs: MigrateInputs, existing: dict[str, int], expected: set[str]
) -> None:
    rows = {f"{_rel(1)}.xmp": 1, **existing} if existing else {}
    _export_db(cfg.state_dir / "export.db", rows, wal=True)
    run_migrate(cfg, MigrateInputs(export_db=inputs.export_db))
    assert _state_paths(cfg) == expected | {f"{_rel(1)}.xmp"}


def test_unrelated_export_db_in_state_dir_stops_the_import(
    cfg: AppConfig, inputs: MigrateInputs
) -> None:
    _export_db(cfg.state_dir / "export.db", {_rel(8): 8})
    for dry_run in (True, False):
        with pytest.raises(ConfigError, match=r"already has an export\.db"):
            run_migrate(cfg, inputs, dry_run=dry_run)
    assert _state_paths(cfg) == {_rel(8)}
    assert not (cfg.state_dir / "sync_state.db").exists()


def test_no_input_is_a_config_error(cfg: AppConfig, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(ConfigError, match="--export-db"):
        run_migrate(cfg, MigrateInputs())
    assert main(["--config", str(cfg.config_path), "migrate", "--dry-run"]) == 1
    assert "--export-db" in capsys.readouterr().err
    assert not cfg.state_dir.exists()


@pytest.mark.parametrize(
    "field",
    ["export_db", "dedup_uuids", "problem_uuids", "snapshot_jsonl", "bridge_writes_jsonl"],
)
@pytest.mark.parametrize("dry_run", [True, False])
def test_symlinked_and_missing_inputs_are_refused(
    cfg: AppConfig, inputs: MigrateInputs, tmp_path: Path, field: str, dry_run: bool
) -> None:
    link = tmp_path / "link"
    link.symlink_to(getattr(inputs, field))
    with pytest.raises(UnsafePathError, match="symlink"):
        run_migrate(cfg, MigrateInputs(**{field: link}), dry_run=dry_run)
    flag = "--" + field.replace("_", "-")
    with pytest.raises(CloudAlbumSyncError, match=flag):
        run_migrate(cfg, MigrateInputs(**{field: tmp_path / "absent"}), dry_run=dry_run)


@pytest.mark.parametrize(
    ("field", "content"),
    [
        ("export_db", "not a database, but long enough to be read as one" * 20),
        ("export_db", ""),
        ("snapshot_jsonl", "{broken"),
        ("snapshot_jsonl", "[]"),
        ("snapshot_jsonl", json.dumps({"uuid": _uuid(1), "albums": "Trip"})),
        ("bridge_writes_jsonl", json.dumps({"uuid": _uuid(1), "albums_added": 3})),
    ],
)
def test_damaged_input_changes_nothing(
    cfg: AppConfig, inputs: MigrateInputs, tmp_path: Path, field: str, content: str
) -> None:
    bad = tmp_path / "bad"
    bad.write_text(content, encoding="utf-8")
    fields = {"dedup_uuids": inputs.dedup_uuids, field: bad}
    with pytest.raises(CloudAlbumSyncError, match="--" + field.replace("_", "-")):
        run_migrate(cfg, MigrateInputs(**fields))
    assert not [p for p in cfg.state_dir.iterdir() if p.name != "run.lock.guard"]


def test_invalid_uuid_lines_are_counted_not_shown(
    cfg: AppConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = _lines(tmp_path / "dedup.txt", _uuid(1), _uuid(1).lower(), "private name")
    assert run_migrate(cfg, MigrateInputs(dedup_uuids=path))["dedup_uuids"] == 1
    err = caplog.text
    assert "Ignored 1 rows of --dedup-uuids" in err
    assert "private" not in err


def test_legacy_log_already_in_state_dir_is_explained(
    cfg: AppConfig, inputs: MigrateInputs
) -> None:
    cfg.state_dir.mkdir()
    legacy = _jsonl(cfg.state_dir / LEDGER_FILE, [{"uuid": _uuid(1), "op_hash": "a"}])
    with pytest.raises(CloudAlbumSyncError, match="Move it out of state_dir"):
        run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=legacy))


@pytest.mark.parametrize("name", ["export.db", CONFIRMED_SNAPSHOT_FILE])
def test_damaged_state_stops_the_import(cfg: AppConfig, inputs: MigrateInputs, name: str) -> None:
    cfg.state_dir.mkdir()
    (cfg.state_dir / name).write_text("[1, damaged" * 200, encoding="utf-8")
    before = (cfg.state_dir / name).read_bytes()
    with pytest.raises(CloudAlbumSyncError, match="nothing was imported"):
        run_migrate(cfg, inputs)
    assert (cfg.state_dir / name).read_bytes() == before
    assert not (cfg.state_dir / "sync_state.db").exists()


def test_live_run_needs_the_run_lock_and_a_dry_run_does_not(
    cfg: AppConfig, inputs: MigrateInputs
) -> None:
    with RunLock(cfg.state_dir, command="sync"):
        assert run_migrate(cfg, inputs, dry_run=True)["export_uuids"] == 2
        with pytest.raises(CloudAlbumSyncError, match="run is active"):
            run_migrate(cfg, inputs)


def test_state_that_keeps_changing_stops_a_dry_run(cfg: AppConfig, inputs: MigrateInputs) -> None:
    counter = iter(range(100))
    with (
        patch("cloudalbumsync.legacy_import._stamps", side_effect=lambda *_: next(counter)),
        pytest.raises(CloudAlbumSyncError, match="changed while it was read"),
    ):
        run_migrate(cfg, inputs, dry_run=True)


def test_cli_prints_the_summary(
    cfg: AppConfig, inputs: MigrateInputs, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--config", str(cfg.config_path), "migrate"]
    for name in MigrateInputs.__dataclass_fields__:
        argv += ["--" + name.replace("_", "-"), os.fspath(getattr(inputs, name))]
    assert main([*argv, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {"migrate": {"dry_run": True, **EXPECTED}}
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"migrate": {"dry_run": False, **EXPECTED}}


def test_staged_spool_files_keep_imported_signatures_for_first_transfer(
    cfg: AppConfig, tmp_path: Path
) -> None:
    spool_file = cfg.spool.dir / "2024/05/IMG_1.HEIC"
    xmp_file = cfg.spool.dir / "2024/05/IMG_1.HEIC.xmp"
    spool_file.parent.mkdir(parents=True, exist_ok=True)
    spool_file.write_bytes(b"photo-bytes")
    xmp_file.write_bytes(b"<xmp/>")
    export_db = _export_db(
        tmp_path / "legacy.db",
        {"2024/05/IMG_1.HEIC": 1, "2024/05/IMG_1.HEIC.xmp": 1},
        info={1: _photoinfo(1)},
        sizes={
            "2024/05/IMG_1.HEIC": len(b"photo-bytes"),
            "2024/05/IMG_1.HEIC.xmp": len(b"<xmp/>"),
        },
    )
    assert run_migrate(cfg, MigrateInputs(export_db=export_db))["export_uuids"] == 1
    manifest = capture_spool_manifest(cfg.spool.dir)
    bound = load_export_signatures(cfg.state_dir)
    assert bound["2024/05/IMG_1.HEIC"]["uuid"] == _uuid(1)
    assert bound["2024/05/IMG_1.HEIC.xmp"]["uuid"] == _uuid(1)
    records = load_completed_export_records(
        cfg.state_dir / "export.db",
        cfg.spool.dir,
        set(manifest.keys()),
        pre_manifest=manifest,
        export_signatures=bound,
    )
    assert len(records) == 1
    assert records[0].apple_mod_ts == MODIFIED_TS
    assert records[0].metadata_sig == asset_signature(_name(1), DATE)


def test_existing_export_signature_binding_is_not_overwritten(
    cfg: AppConfig, tmp_path: Path
) -> None:
    spool_file = cfg.spool.dir / "2024/05/IMG_1.HEIC"
    xmp_file = cfg.spool.dir / "2024/05/IMG_1.HEIC.xmp"
    spool_file.parent.mkdir(parents=True, exist_ok=True)
    spool_file.write_bytes(b"photo-bytes")
    xmp_file.write_bytes(b"<xmp/>")
    export_db = _export_db(
        tmp_path / "legacy.db",
        {"2024/05/IMG_1.HEIC": 1, "2024/05/IMG_1.HEIC.xmp": 1},
        info={1: _photoinfo(1)},
        sizes={
            "2024/05/IMG_1.HEIC": len(b"photo-bytes"),
            "2024/05/IMG_1.HEIC.xmp": len(b"<xmp/>"),
        },
    )
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    sentinel = {
        "2024/05/IMG_1.HEIC": {
            "uuid": _uuid(1),
            "apple_mod_ts": 123.0,
            "metadata_sig": "keep-me",
            "st_ino": 1,
            "st_size": 2,
            "st_mtime_ns": 3,
        }
    }
    (cfg.state_dir / "export_signatures.json").write_text(json.dumps(sentinel), encoding="utf-8")
    assert run_migrate(cfg, MigrateInputs(export_db=export_db))["export_uuids"] == 1
    updated = load_export_signatures(cfg.state_dir)
    assert updated["2024/05/IMG_1.HEIC"] == sentinel["2024/05/IMG_1.HEIC"]


def test_shared_relpath_keeps_first_export_signature_binding(cfg: AppConfig) -> None:
    from cloudalbumsync.legacy_import import _seed_export_signatures
    from cloudalbumsync.models import FileStatStamp

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    stamp = FileStatStamp("a/shared.HEIC", st_ino=1, st_size=2, st_mtime_ns=3)
    records = [
        SyncedAssetRecord(uid, 5.0, "sig", ("a/shared.HEIC",), 1.0) for uid in ("u-1", "u-2")
    ]
    _seed_export_signatures(cfg.state_dir, {"a/shared.HEIC": stamp}, records)
    assert load_export_signatures(cfg.state_dir)["a/shared.HEIC"]["uuid"] == "u-1"


@pytest.mark.parametrize(
    ("case", "rows", "sizes", "create_xmp"),
    [
        (
            "truncated",
            {"2024/05/IMG_1.HEIC": 1, "2024/05/IMG_1.HEIC.xmp": 1},
            {"2024/05/IMG_1.HEIC": 999, "2024/05/IMG_1.HEIC.xmp": len(b"<xmp/>")},
            True,
        ),
        (
            "missing_xmp",
            {"2024/05/IMG_1.HEIC": 1},
            {"2024/05/IMG_1.HEIC": len(b"photo-bytes")},
            False,
        ),
        (
            "missing_dest_size",
            {"2024/05/IMG_1.HEIC": 1, "2024/05/IMG_1.HEIC.xmp": 1},
            None,
            True,
        ),
    ],
)
def test_incomplete_staged_export_is_not_marked_synced(
    cfg: AppConfig,
    tmp_path: Path,
    case: str,
    rows: dict[str, int],
    sizes: dict[str, int | None] | None,
    create_xmp: bool,
) -> None:
    spool_file = cfg.spool.dir / "2024/05/IMG_1.HEIC"
    spool_file.parent.mkdir(parents=True, exist_ok=True)
    spool_file.write_bytes(b"photo-bytes")
    if create_xmp:
        (cfg.spool.dir / "2024/05/IMG_1.HEIC.xmp").write_bytes(b"<xmp/>")
    export_db = _export_db(
        tmp_path / f"legacy-{case}.db",
        rows,
        info={1: _photoinfo(1)},
        sizes=sizes,
    )
    snapshot = _jsonl(tmp_path / f"snap-{case}.jsonl", [_snapshot_row(1)])
    run_migrate(cfg, MigrateInputs(export_db=export_db, snapshot_jsonl=snapshot))
    assert _uuid(1) not in SyncStateStore(cfg.state_dir).list_synced()
    assert load_export_signatures(cfg.state_dir) == {}
    assert _uuid(1) not in _skip_uuids(cfg)


def test_invalid_utf8_sqlite_error_is_content_free(cfg: AppConfig, tmp_path: Path) -> None:
    export_db = _export_db(tmp_path / "legacy-utf8.db", {_rel(1): 1}, info={})
    with closing(sqlite3.connect(export_db)) as conn, conn:
        conn.execute(
            "INSERT INTO photoinfo VALUES (?, CAST(? AS TEXT))",
            (_uuid(1), b'{"original_filename": "PrivateFilename\xff.jpg"}'),
        )
    with pytest.raises(CloudAlbumSyncError, match="--export-db") as exc_info:
        run_migrate(cfg, MigrateInputs(export_db=export_db))
    assert "PrivateFilename" not in str(exc_info.value)


def test_install_export_db_restores_wal_on_replace_failure(cfg: AppConfig, tmp_path: Path) -> None:
    from cloudalbumsync.legacy_import import _install_export_db

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    wal_path = cfg.state_dir / "export.db-wal"
    wal_path.write_bytes(b"existing-wal")
    source = tmp_path / "new.db"
    source.write_bytes(b"new-db")

    def fail_replace(*_args: Any, **_kwargs: Any) -> None:
        if _args[1] == "export.db":
            raise OSError("EXDEV")
        real_replace(*_args, **_kwargs)

    real_replace = os.replace
    with (
        patch("cloudalbumsync.legacy_import.os.replace", side_effect=fail_replace),
        pytest.raises(OSError, match="EXDEV"),
    ):
        _install_export_db(source, cfg.state_dir)
    assert wal_path.read_bytes() == b"existing-wal"


def test_existing_saved_mod_ts_wins_over_legacy_photoinfo(cfg: AppConfig, tmp_path: Path) -> None:
    existing_ts = MODIFIED_TS + 3600.0
    snapshot_file = cfg.state_dir / SNAPSHOT_FILE
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(
        json.dumps(
            {
                _uuid(1): {
                    "uuid": _uuid(1),
                    "original_filename": _name(1),
                    "date": DATE,
                    "albums": [],
                    "keywords": [],
                    "favorite": False,
                    "mod_ts": existing_ts,
                }
            }
        ),
        encoding="utf-8",
    )
    export_db = _export_db(tmp_path / "legacy.db", {_rel(1): 1}, info={1: _photoinfo(1)})
    row = _snapshot_row(1)
    row.pop("mod_ts")
    legacy_snap = _jsonl(tmp_path / "snap.jsonl", [row])
    run_migrate(cfg, MigrateInputs(export_db=export_db, snapshot_jsonl=legacy_snap))
    confirmed = ProvenanceLedger(cfg.state_dir).load_confirmed_snapshot()
    assert confirmed[_uuid(1)].mod_ts == existing_ts


def test_installed_export_db_holds_the_normalized_paths(cfg: AppConfig, tmp_path: Path) -> None:
    export = tmp_path / "legacy.db"
    export = _export_db(export, {f"./2024/./x/../{_rel(2)}": 2})
    run_migrate(cfg, MigrateInputs(export_db=export))
    with sqlite3.connect(cfg.state_dir / "export.db") as conn:
        paths = [row[0] for row in conn.execute("SELECT filepath FROM export_data")]
    assert paths == [posixpath.normpath(f"./2024/./x/../{_rel(2)}")]


def test_later_import_revokes_earlier_imported_ownership(cfg: AppConfig, tmp_path: Path) -> None:
    path = tmp_path / "w.jsonl"
    add = {"uuid": _uuid(1), "op_hash": "a", "albums_added": ["Immich/Trip"]}
    _jsonl(path, [add])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    ledger = ProvenanceLedger(cfg.state_dir)
    assert ledger.bridge_written_albums() == {_uuid(1): {"Immich/Trip": ""}}
    remove = {"uuid": _uuid(1), "op_hash": "b", "albums_removed": ["Immich/Trip"]}
    _jsonl(path, [add, remove])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    assert ledger.bridge_written_albums().get(_uuid(1), {}) == {}
    text = (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8")
    again = run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    assert again["ledger_entries_imported"] == 0
    assert (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8") == text


def test_legacy_removal_keeps_newer_cas_ownership(cfg: AppConfig, tmp_path: Path) -> None:
    path = tmp_path / "w.jsonl"
    add = {"uuid": _uuid(1), "op_hash": "a", "albums_added": ["Immich/Trip"], "applied_at": 100}
    remove = {"uuid": _uuid(1), "op_hash": "b", "albums_removed": ["Immich/Trip"]}
    _jsonl(path, [add])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [replace(entry, timestamp=500.0) for entry in ledger.read_entries() if entry.op_hash == "a"]
    )
    _jsonl(path, [add, remove])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    assert ledger.bridge_written_albums() == {_uuid(1): {"Immich/Trip": ""}}


def test_retry_binds_records_committed_by_an_earlier_attempt(
    cfg: AppConfig, tmp_path: Path
) -> None:
    photo, xmp = "2024/05/IMG_1.HEIC", "2024/05/IMG_1.HEIC.xmp"
    (cfg.spool.dir / photo).parent.mkdir(parents=True, exist_ok=True)
    (cfg.spool.dir / photo).write_bytes(b"photo-bytes")
    (cfg.spool.dir / xmp).write_bytes(b"<xmp/>")
    export_db = _export_db(
        tmp_path / "legacy.db",
        {photo: 1, xmp: 1},
        info={1: _photoinfo(1)},
        sizes={photo: len(b"photo-bytes"), xmp: len(b"<xmp/>")},
    )
    inputs = MigrateInputs(export_db=export_db)
    run_migrate(cfg, inputs)
    before = load_export_signatures(cfg.state_dir)
    assert set(before) == {photo, xmp}
    (cfg.state_dir / EXPORT_SIGNATURES_FILE).unlink()  # the earlier attempt stopped before this
    run_migrate(cfg, inputs)
    assert load_export_signatures(cfg.state_dir) == before


def test_removal_after_a_newer_cas_entry_still_revokes(cfg: AppConfig, tmp_path: Path) -> None:
    path = tmp_path / "w.jsonl"
    add = {"uuid": _uuid(1), "op_hash": "a", "albums_added": ["Immich/Trip"], "applied_at": 100}
    remove = {
        "uuid": _uuid(1),
        "op_hash": "b",
        "albums_removed": ["Immich/Trip"],
        "applied_at": 600,
    }
    _jsonl(path, [add])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [replace(e, timestamp=500.0) for e in ledger.read_entries() if e.op_hash == "a"]
    )
    _jsonl(path, [add, remove])
    run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    assert ledger.bridge_written_albums().get(_uuid(1), {}) == {}


def test_album_added_again_after_removal_is_owned_again(cfg: AppConfig, tmp_path: Path) -> None:
    path = tmp_path / "w.jsonl"
    add = {"uuid": _uuid(1), "op_hash": "a", "albums_added": ["Immich/Trip"], "applied_at": 100}
    remove = {
        "uuid": _uuid(1),
        "op_hash": "b",
        "albums_removed": ["Immich/Trip"],
        "applied_at": 200,
    }
    again = {**add, "applied_at": 300}
    ledger = ProvenanceLedger(cfg.state_dir)
    for rows in ([add], [add, remove], [add, remove, again]):
        _jsonl(path, rows)
        run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))
    assert ledger.bridge_written_albums() == {_uuid(1): {"Immich/Trip": ""}}
    text = (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8")
    assert run_migrate(cfg, MigrateInputs(bridge_writes_jsonl=path))["ledger_entries_imported"] == 0
    assert (cfg.state_dir / LEDGER_FILE).read_text(encoding="utf-8") == text


def test_retry_does_not_bind_files_to_a_newer_cas_record(cfg: AppConfig, tmp_path: Path) -> None:
    photo, xmp = "2024/05/IMG_1.HEIC", "2024/05/IMG_1.HEIC.xmp"
    (cfg.spool.dir / photo).parent.mkdir(parents=True, exist_ok=True)
    (cfg.spool.dir / photo).write_bytes(b"photo-bytes")
    (cfg.spool.dir / xmp).write_bytes(b"<xmp/>")
    export_db = _export_db(
        tmp_path / "legacy.db",
        {photo: 1, xmp: 1},
        info={1: _photoinfo(1)},
        sizes={photo: len(b"photo-bytes"), xmp: len(b"<xmp/>")},
    )
    inputs = MigrateInputs(export_db=export_db)
    run_migrate(cfg, inputs)
    store = SyncStateStore(cfg.state_dir)
    old = store.list_synced()[_uuid(1)]
    store.upsert_synced_assets([replace(old, apple_mod_ts=old.apple_mod_ts + 1000.0)])
    (cfg.state_dir / EXPORT_SIGNATURES_FILE).unlink()
    run_migrate(cfg, inputs)
    assert load_export_signatures(cfg.state_dir) == {}
