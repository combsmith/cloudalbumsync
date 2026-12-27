"""Send and first-seen time of new photos (#178) and the delay shown in status (#179)."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.cli import _check_failed
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.immich import record_immich_canary
from cloudalbumsync.models import (
    HealthLayerStatus,
    HealthReport,
    PhotoVisibility,
    SentPhotoRecord,
    SyncedAssetRecord,
)
from cloudalbumsync.remediation import HINTS
from cloudalbumsync.sanitizers import mcp_safe_text, swiftbar_safe_text
from cloudalbumsync.sync_db import (
    SENT_PHOTO_MAX_AGE_SECONDS,
    SyncStateStore,
    measure_visibility,
)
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


# --------------------------------------------------------------------------- status and doctor

DAY = 24 * HOUR
WAITING_TEXT = "new photos not seen in Immich yet: "


def _record(number: int, sent_at: float, seen_at: float | None = None) -> SentPhotoRecord:
    return SentPhotoRecord(f"{number:08d}-1111-4111-8111-111111111111", sent_at, seen_at)


def _seen_after(*delays: float, seen_at: float = NOW - HOUR) -> list[SentPhotoRecord]:
    return [_record(i, seen_at - delay, seen_at) for i, delay in enumerate(delays)]


def _health_cfg(root: Path, records: list[SentPhotoRecord], *, mode: str = "immich_api") -> Any:
    cfg = _bridge_cfg(root.resolve(), mode=mode)
    store = SyncStateStore(cfg.state_dir)
    store.add_new_sent_photos([_synced(r.uuid, r.sent_at) for r in records])
    for r in records:
        if r.first_seen_at is not None:
            store.mark_photos_seen([r.uuid], seen_at=r.first_seen_at)
    return cfg


def _bridge_layer(report: HealthReport) -> HealthLayerStatus:
    return next(layer for layer in report.layers if layer.layer == "bridge")


@pytest.mark.parametrize(
    ("delays", "median"),
    [((HOUR,), HOUR), ((HOUR, 9 * HOUR, 2 * HOUR), 2 * HOUR), ((HOUR, 2 * HOUR), 1.5 * HOUR)],
    ids=["one", "odd", "even"],
)
def test_median_delay(delays: tuple[float, ...], median: float) -> None:
    result = measure_visibility(_seen_after(*delays), now_ts=NOW)
    assert result == PhotoVisibility(len(delays), median, 0, None)


def test_only_photos_first_seen_in_the_last_seven_days_are_measured() -> None:
    records = [
        _record(1, NOW - 8 * DAY, NOW - 7 * DAY),
        _record(2, NOW - 20 * DAY, NOW - 7 * DAY - 1),
    ]
    assert measure_visibility(records, now_ts=NOW) == PhotoVisibility(1, DAY, 0, None)


def test_waiting_photos_are_counted_whatever_their_age() -> None:
    records = [_record(1, NOW - 29 * DAY), _record(2, NOW - HOUR)]
    assert measure_visibility(records, now_ts=NOW) == PhotoVisibility(0, None, 2, 29 * DAY)


def test_a_clock_set_back_gives_no_negative_times() -> None:
    records = [_record(1, NOW, NOW - HOUR), _record(2, NOW + HOUR)]
    assert measure_visibility(records, now_ts=NOW) == PhotoVisibility(1, 0.0, 1, 0.0)


@pytest.mark.parametrize(
    ("records", "text"),
    [
        (_seen_after(22.4 * HOUR), "new photos visible in Immich after 22.4 h"),
        (_seen_after(HOUR), "new photos visible in Immich after 1.0 h"),
        (_seen_after(HOUR - 1), "new photos visible in Immich after 59 min"),
        (_seen_after(5.0), "new photos visible in Immich after 1 min"),
        ([_record(1, NOW - 26 * HOUR)], f"{WAITING_TEXT}1 (oldest sent 26.0 h ago)"),
        (
            [*_seen_after(3 * HOUR), _record(8, NOW - 1800), _record(9, NOW - 60)],
            f"new photos visible in Immich after 3.0 h; {WAITING_TEXT}2 (oldest sent 30 min ago)",
        ),
    ],
    ids=["hours", "one_hour", "minutes", "seconds", "waiting", "both"],
)
def test_bridge_summary_shows_the_delay(
    tmp_path: Path, records: list[SentPhotoRecord], text: str
) -> None:
    report = evaluate_health(_health_cfg(tmp_path, records), now_ts=NOW)
    summary = _bridge_layer(report).summary
    assert f"; {text}; Immich canary" in summary
    assert text in swiftbar_safe_text(summary)
    assert text in mcp_safe_text(summary)


def test_details_status_and_privacy(tmp_path: Path) -> None:
    records = [*_seen_after(DAY, 3 * DAY), _record(8, NOW - 5 * DAY)]
    cfg = _health_cfg(tmp_path, records)
    with patch("httpx.Client", side_effect=AssertionError("no HTTP allowed")):
        report = evaluate_health(cfg, now_ts=NOW)
    layer = _bridge_layer(report)
    expected = {
        "measured_photos": 2,
        "median_delay_seconds": 2 * DAY,
        "not_seen_photos": 1,
        "oldest_not_seen_seconds": 5 * DAY,
    }
    assert layer.details["new_photo_delay"] == expected
    assert report.checks["new_photo_delay"] == expected
    assert layer.status == "ok"
    text = json.dumps(report.to_dict())
    assert not any(record.uuid in text for record in records)
    with sqlite3.connect(cfg.state_dir / "sync_state.db") as conn:
        conn.execute("DELETE FROM sent_photos")
    conn.close()
    before = evaluate_health(cfg, now_ts=NOW)
    assert [x.status for x in report.layers] == [x.status for x in before.layers]
    assert report.overall == before.overall


def test_canary_warning_stays_ahead_of_the_delay(tmp_path: Path) -> None:
    cfg = _health_cfg(tmp_path, _seen_after(3 * HOUR))
    record_immich_canary(
        cfg.state_dir, offline=(0, False), live_count=0, matched_count=0, synced_count=1
    )
    summary = _bridge_layer(evaluate_health(cfg, now_ts=NOW)).summary
    assert summary.index("no live assets") < summary.index("new photos visible")


@pytest.mark.parametrize(
    "case", ["no_records", "all_old", "no_table", "damaged", "queue", "disabled", "writeback_off"]
)
def test_summary_is_unchanged_without_a_usable_delay(tmp_path: Path, case: str) -> None:
    mode = {"queue": "jsonl_queue", "disabled": "disabled"}.get(case, "immich_api")
    records = {"no_records": [], "all_old": _seen_after(HOUR, seen_at=NOW - 8 * DAY)}.get(
        case, _seen_after(DAY)
    )
    cfg = _health_cfg(tmp_path, records, mode=mode)
    if case == "writeback_off":
        cfg = replace(cfg, photos=replace(cfg.photos, writeback_enabled=False))
    elif case == "damaged":
        _drop_table(cfg.state_dir)
    elif case == "no_table":
        with sqlite3.connect(cfg.state_dir / "sync_state.db") as conn:
            conn.execute("DROP TABLE sent_photos")
        conn.close()
    layer = _bridge_layer(evaluate_health(cfg, now_ts=NOW))
    assert layer.summary == (
        f"mode={mode}; 0 ledger rows; 0 quarantined ops; Immich canary not available"
    )
    assert layer.status == "ok"
    assert ("new_photo_delay" in layer.details) == (case == "all_old")
    assert "hints" not in run_doctor(cfg)["checks"].get("new_photo_delay", {})


def test_a_record_with_an_invalid_time_does_not_fail_status(tmp_path: Path) -> None:
    cfg = _health_cfg(tmp_path, _seen_after(DAY))
    with sqlite3.connect(cfg.state_dir / "sync_state.db") as conn:
        conn.execute("UPDATE sent_photos SET sent_at = 'yesterday'")
    conn.close()
    assert "new_photo_delay" not in _bridge_layer(evaluate_health(cfg, now_ts=NOW)).details


@pytest.mark.parametrize(("extra", "hinted"), [(0, False), (1, True)])
def test_doctor_hint_needs_more_than_two_hours(tmp_path: Path, extra: int, hinted: bool) -> None:
    cfg = _health_cfg(tmp_path, _seen_after(2 * HOUR + extra))
    with patch("cloudalbumsync.health.time.time", return_value=NOW):
        report = run_doctor(cfg, redact=True)
    check = report["checks"]["new_photo_delay"]
    finding = "new_photo_delay.slow"
    assert check.get("hints", []) == (
        [{"finding": finding, "hint": HINTS[finding]}] if hinted else []
    )
    assert not _check_failed(check)
    (layer,) = (x for x in report["layers"] if x["layer"] == "bridge")
    assert layer["details"]["new_photo_delay"]["median_delay_seconds"] == 2 * HOUR + extra


def test_mcp_health_status_shows_the_delay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    now = time.time()
    cfg = _health_cfg(tmp_path, _seen_after(3 * HOUR, seen_at=now - 60))
    with patch.object(mcp_server, "load_config", return_value=cfg):
        report = mcp_server.get_health_status()
    (layer,) = (x for x in report["layers"] if x["layer"] == "bridge")
    assert "new photos visible in Immich after 3.0 h" in layer["summary"]
    assert layer["details"]["new_photo_delay"]["measured_photos"] == 1


def test_sandbox_delay_is_constant_and_has_the_real_fields() -> None:
    first, second = (_bridge_layer(evaluate_health(sandbox=True, now_ts=t)) for t in (NOW, 1.0))
    assert first == second
    assert "new photos visible in Immich after 22.4 h" in first.summary
    delay = first.details["new_photo_delay"]
    assert PhotoVisibility(**delay).median_delay_seconds == 22.4 * HOUR
