"""Send time and first-seen time of new photos in `sync_state.db` (#178)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.models import SentPhotoRecord, SyncedAssetRecord
from cloudalbumsync.sync_db import SENT_PHOTO_MAX_AGE_SECONDS, SyncStateStore
from tests.test_bridge_state import HOUR, NOW, U1, U2, Bridge, FakeImmich
from tests.test_bridge_state import _cfg as _bridge_cfg
from tests.test_incremental_sync import EditableImmich
from tests.test_transfer import _cfg as _transfer_cfg
from tests.test_transfer import _create_export_db, _create_v010_db, _run, _spool_asset

U3 = "33333333-3333-4333-8333-333333333333"
CLOCK = "cloudalbumsync.transfer.time.time"
FAILURES = [sqlite3.OperationalError("database is locked"), OSError("disk failure")]


def _synced(uuid: str, synced_at: float) -> SyncedAssetRecord:
    return SyncedAssetRecord(uuid, 1.0, "sig", (f"{uuid[:8]}.heic",), synced_at)


def _drop_table(state_dir: Path) -> None:
    """Make every later statement on the table fail with a real SQLite error."""
    conn = sqlite3.connect(state_dir / "sync_state.db")
    conn.executescript("DROP TABLE sent_photos; CREATE TABLE sent_photos (broken TEXT);")
    conn.close()


# --------------------------------------------------------------------------- store


def test_add_keeps_existing_records_and_ignores_synced_photos(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path / "state")
    store.upsert_synced_assets([_synced(U1, 5.0)])
    store.add_new_sent_photos([_synced(U1, 10.0), _synced(U2.lower(), 10.0)])
    store.add_new_sent_photos([_synced(U2, 20.0)])
    assert store.list_sent_photos() == {U2: SentPhotoRecord(U2, 10.0, None)}


def test_first_seen_is_set_once_and_only_for_recorded_photos(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path / "state")
    store.add_new_sent_photos([_synced(U1, 10.0), _synced(U2, 10.0)])
    store.mark_photos_seen([U1.lower(), U1, U3], seen_at=20.0)
    store.mark_photos_seen([U1, U2], seen_at=30.0)
    seen = {uid: rec.first_seen_at for uid, rec in store.list_sent_photos().items()}
    assert seen == {U1: 20.0, U2: 30.0}


def test_only_records_past_the_age_limit_are_deleted(tmp_path: Path) -> None:
    store = SyncStateStore(tmp_path / "state")
    cutoff = NOW - SENT_PHOTO_MAX_AGE_SECONDS
    store.add_new_sent_photos([_synced(U1, cutoff - 1), _synced(U2, cutoff - 1)])
    store.add_new_sent_photos([_synced(U3, cutoff)])
    store.mark_photos_seen([U1], seen_at=NOW)
    store.delete_old_sent_photos(now_ts=NOW)
    assert set(store.list_sent_photos()) == {U3}
    assert SENT_PHOTO_MAX_AGE_SECONDS == 30 * 86400


def test_old_database_reads_as_empty_and_is_upgraded_without_records(tmp_path: Path) -> None:
    state = tmp_path / "state"
    _create_v010_db(state)
    assert SyncStateStore(state, read_only=True).list_sent_photos() == {}
    assert SyncStateStore(tmp_path / "absent", read_only=True).list_sent_photos() == {}
    store = SyncStateStore(state)
    assert store.synced_count() == 1
    assert store.list_sent_photos() == {}
    store.add_new_sent_photos([_synced(U1, 10.0), _synced(U2, 10.0)])
    assert set(SyncStateStore(state, read_only=True).list_sent_photos()) == {U2}


def test_read_only_store_still_reports_a_damaged_table(tmp_path: Path) -> None:
    state = tmp_path / "state"
    SyncStateStore(state)
    _drop_table(state)
    with pytest.raises(sqlite3.OperationalError):
        SyncStateStore(state, read_only=True).list_sent_photos()


# --------------------------------------------------------------------------- transfer


class Transfer:
    """Sends photos through `run_transfer` with a fixed clock."""

    def __init__(self, root: Path) -> None:
        self.cfg = _transfer_cfg(root)
        self.store = SyncStateStore(self.cfg.state_dir)

    def spool(self, uuid: str, data: bytes = b"photo") -> Path:
        name = f"2026/IMG_{uuid[:8]}.heic"
        path = _spool_asset(self.cfg, {name: data})[name]
        export_db = self.cfg.state_dir / "export.db"
        export_db.unlink(missing_ok=True)
        _create_export_db(export_db, [(uuid, str(path), "{}")])
        return path

    def run(self, now: float, **kwargs: Any) -> dict[str, Any]:
        with patch(CLOCK, return_value=now):
            return _run(self.cfg, self.store, **kwargs).to_dict()


@pytest.fixture
def transfer(tmp_path: Path) -> Transfer:
    return Transfer(tmp_path.resolve())


def test_new_photo_is_recorded_and_an_edit_is_not(transfer: Transfer) -> None:
    transfer.spool(U1)
    transfer.run(NOW)
    expected = {U1: SentPhotoRecord(U1, NOW, None)}
    assert transfer.store.list_sent_photos() == expected
    assert transfer.store.list_synced()[U1].synced_at == NOW
    transfer.spool(U1, b"edited")
    transfer.run(NOW + HOUR)
    assert transfer.store.list_synced()[U1].synced_at == NOW + HOUR
    assert transfer.store.list_sent_photos() == expected


def test_edit_of_a_photo_sent_before_the_upgrade_is_not_recorded(transfer: Transfer) -> None:
    transfer.store.upsert_synced_assets([_synced(U1, 1.0)])
    transfer.spool(U1, b"edited")
    transfer.run(NOW)
    assert transfer.store.list_sent_photos() == {}


def test_photo_sent_again_after_an_interrupted_run_keeps_its_first_time(
    transfer: Transfer,
) -> None:
    transfer.spool(U1)
    with (
        patch.object(SyncStateStore, "upsert_synced_assets", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        transfer.run(NOW)
    transfer.run(NOW + HOUR)
    assert transfer.store.list_sent_photos() == {U1: SentPhotoRecord(U1, NOW, None)}


def test_transfer_dry_run_adds_and_deletes_nothing(transfer: Transfer) -> None:
    transfer.store.add_new_sent_photos([_synced(U2, 1.0)])
    transfer.run(NOW, dry_run=True)
    transfer.spool(U1)
    transfer.run(NOW, dry_run=True)
    assert set(transfer.store.list_sent_photos()) == {U2}


@pytest.mark.parametrize("with_photo", [True, False], ids=["photo", "empty_spool"])
def test_transfer_deletes_expired_records(transfer: Transfer, with_photo: bool) -> None:
    transfer.store.add_new_sent_photos([_synced(U2, NOW - SENT_PHOTO_MAX_AGE_SECONDS - 1)])
    if with_photo:
        transfer.spool(U1)
    transfer.run(NOW)
    assert set(transfer.store.list_sent_photos()) == ({U1} if with_photo else set())


@pytest.mark.parametrize("error", FAILURES, ids=["sqlite", "os"])
@pytest.mark.parametrize("method", ["add_new_sent_photos", "delete_old_sent_photos"])
def test_transfer_result_and_pruning_survive_a_failure(
    tmp_path: Path, method: str, error: Exception
) -> None:
    healthy, failing = Transfer(tmp_path / "healthy"), Transfer(tmp_path / "failing")
    paths = [healthy.spool(U1), failing.spool(U1)]
    expected = healthy.run(NOW)
    with patch.object(SyncStateStore, method, side_effect=error) as call:
        assert failing.run(NOW) == expected
    call.assert_called_once()
    assert not any(path.exists() for path in paths)
    assert set(failing.store.list_synced()) == {U1}


def test_transfer_survives_a_damaged_table(transfer: Transfer) -> None:
    path = transfer.spool(U1)
    _drop_table(transfer.cfg.state_dir)
    assert transfer.run(NOW)["files_pruned"] == 1
    assert not path.exists()


# --------------------------------------------------------------------------- bridge


def _bridge(
    root: Path,
    handle: Callable[[httpx.Request], httpx.Response],
    *,
    mode: str = "immich_api",
    sent: tuple[str, ...] = (U1, U2),
) -> Bridge:
    root.mkdir(exist_ok=True)
    bridge = Bridge(_bridge_cfg(root.resolve(), mode=mode), handle)
    _store(bridge).add_new_sent_photos([_synced(uid, NOW - HOUR) for uid in sent])
    return bridge


def _store(bridge: Bridge) -> SyncStateStore:
    return SyncStateStore(bridge.cfg.state_dir)


def _seen(bridge: Bridge) -> dict[str, float | None]:
    return {uid: rec.first_seen_at for uid, rec in _store(bridge).list_sent_photos().items()}


@pytest.fixture
def server() -> EditableImmich:
    fake = EditableImmich()
    fake.put_asset("as1", U1, "as1.heic")
    fake.tick(HOUR)
    return fake


def test_full_sweep_then_tick_record_the_first_time_only(
    tmp_path: Path, server: EditableImmich
) -> None:
    bridge = _bridge(tmp_path, server.handle)
    assert bridge.run(NOW).sweep == "full"
    assert _seen(bridge) == {U1: NOW, U2: None}
    server.put_asset("as2", U2, "as2.heic")
    server.edit("as1")
    assert bridge.run(NOW + HOUR).sweep == "incremental"
    assert _seen(bridge) == {U1: NOW, U2: NOW + HOUR}
    assert bridge.run(NOW + 2 * HOUR, full_reconcile=True).sweep == "full"
    assert _seen(bridge) == {U1: NOW, U2: NOW + HOUR}


def test_matched_photo_without_a_record_gets_none(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, FakeImmich().handle, sent=(U1,))
    bridge.run()
    assert _seen(bridge) == {U1: NOW}


def test_first_seen_is_kept_when_the_photos_write_fails(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, FakeImmich().handle)
    bridge.apply_error = RuntimeError("Photos quit")
    with pytest.raises(RuntimeError, match="Photos quit"):
        bridge.run()
    assert _seen(bridge) == {U1: NOW, U2: NOW}


def test_bridge_dry_run_writes_no_first_seen_time(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, FakeImmich().handle)
    assert bridge.run(dry_run=True).status == "dry_run"
    assert _seen(bridge) == {U1: None, U2: None}


@pytest.mark.parametrize("case", ["jsonl_queue", "disabled", "writeback_off"])
def test_other_modes_write_no_first_seen_time(tmp_path: Path, case: str) -> None:
    mode = "immich_api" if case == "writeback_off" else case
    bridge = _bridge(tmp_path, FakeImmich().handle, mode=mode)
    queue = bridge.cfg.immich.queue_path
    assert queue is not None
    queue.write_text(f'{{"uuid": "{U1}", "albums": [], "keywords": []}}\n', encoding="utf-8")
    if case == "writeback_off":
        photos = replace(bridge.cfg.photos, writeback_enabled=False)
        bridge.cfg = replace(bridge.cfg, photos=photos)
    assert bridge.run().status == ("ok" if case == "jsonl_queue" else "disabled")
    assert _seen(bridge) == {U1: None, U2: None}


def test_bridge_deletes_expired_records(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, FakeImmich().handle)
    bridge.run(NOW + SENT_PHOTO_MAX_AGE_SECONDS)
    assert _seen(bridge) == {}


def _comparable(bridge: Bridge) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Results of a full sweep and a tick, without the measured time, plus the saved state."""
    results = [bridge.run(NOW).to_dict(), bridge.run(NOW + HOUR).to_dict()]
    return [r | {"immich_request_seconds": 0} for r in results], bridge.saved()


@pytest.mark.parametrize("failure", [*FAILURES, None], ids=["sqlite", "os", "damaged_table"])
def test_bridge_result_state_and_requests_survive_a_failure(
    tmp_path: Path, failure: Exception | None
) -> None:
    healthy = _bridge(tmp_path / "healthy", FakeImmich().handle)
    failing = _bridge(tmp_path / "failing", FakeImmich().handle)
    expected = _comparable(healthy)
    if failure is None:
        _drop_table(failing.cfg.state_dir)
        assert _comparable(failing) == expected
        return
    with patch.object(SyncStateStore, "mark_photos_seen", side_effect=failure) as call:
        assert _comparable(failing) == expected
    assert call.call_count == 2


def test_bridge_survives_a_store_that_cannot_be_opened(tmp_path: Path) -> None:
    bridge = _bridge(tmp_path, FakeImmich().handle)
    with patch.object(SyncStateStore, "_init_schema", side_effect=sqlite3.DatabaseError("bad")):
        assert bridge.run().status == "ok"
    assert bridge.saved()["last_full_sync_at"] == NOW


def test_records_add_no_immich_request(tmp_path: Path) -> None:
    calls: dict[str, list[str]] = {"with": [], "without": []}

    def run(name: str, sent: tuple[str, ...]) -> None:
        server = FakeImmich()

        def handle(request: httpx.Request) -> httpx.Response:
            calls[name].append(f"{request.method} {request.url.path} {request.content!r}")
            return server.handle(request)

        bridge = _bridge(tmp_path / name, handle, sent=sent)
        bridge.run(NOW)
        bridge.run(NOW + HOUR)

    run("with", (U1, U2))
    run("without", ())
    assert calls["with"] == calls["without"] != []
