from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import types
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import MetadataBridgeError, TCCPermissionError
from cloudalbumsync.ledger import ADD_INTENTS_FILE, MISSING_STATE_FILE, ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    MirrorAlbum,
    MirrorPhoto,
    MirrorSnapshot,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.photos_jxa import (
    JXA_APPLY_SCRIPT,
    SNAPSHOT_FILE,
    SNAPSHOT_PY_SNIPPET,
    SNAPSHOT_SHA_FILE,
    _load_snapshot_file,
    apply_jxa_batches,
    load_mirror_snapshot,
    read_photos_snapshot,
    refresh_photos_snapshot,
    run_photokit_removals,
    snapshot_watermark,
)
from cloudalbumsync.reconciler import compute_op_hash, reconcile_operations

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
U3 = "33333333-3333-4333-8333-333333333333"


def _cfg(root: Path) -> AppConfig:
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary", batch_size=2),
    )


def test_apply_jxa_batches_passes_json_via_argv_and_parks_missing(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ops = [
        WritebackOperation(uuid=U1, op_hash="h1", albums_to_add=("Immich/Trips",)),
        WritebackOperation(uuid=U2, op_hash="h2", keywords_to_add=("immich:note",)),
    ]
    out = json.dumps(
        [
            {"uuid": U1, "op_hash": "h1", "status": "ok", "album_ids": {"Immich/Trips": "ID-1"}},
            {"uuid": U2, "op_hash": "h2", "status": "missing"},
        ]
    )
    captured_payload: list[dict[str, object]] = []

    def _runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        captured_payload.extend(json.loads(Path(cmd[4]).read_text(encoding="utf-8")))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=out, stderr="")

    runner = MagicMock(side_effect=_runner)
    with patch(
        "cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/osascript"
    ):
        applied, missing = apply_jxa_batches(
            ops, config=cfg, ledger=ledger, watermark=1.0, now_ts=10.0, runner=runner
        )
    assert applied == 1
    assert missing == 1
    cmd = runner.call_args.args[0]
    assert cmd[:4] == ["/usr/bin/osascript", "-l", "JavaScript", "-"]
    assert cmd[4].endswith(".json")
    assert [row["uuid"] for row in captured_payload] == [U1, U2]
    assert "Immich/Trips" not in runner.call_args.kwargs["input"]
    assert ledger.load_json_state(MISSING_STATE_FILE, {}) == {U2: "h2"}
    assert ledger.read_entries()[0].album_ids == {"Immich/Trips": "ID-1"}


def test_apply_jxa_batches_translates_tcc_1743(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ops = [WritebackOperation(uuid=U1, op_hash="h1", favorite=True)]
    denied = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr="not authorized (-1743)"
    )
    with (
        patch(
            "cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/osascript"
        ),
        pytest.raises(TCCPermissionError, match="-1743"),
    ):
        apply_jxa_batches(ops, config=cfg, ledger=ledger, runner=MagicMock(return_value=denied))


def test_run_photokit_removals_requires_provenance(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/Trips",),
                album_ids={"Immich/Trips": "ID-1"},
            )
        ]
    )
    ops = [
        WritebackOperation(
            uuid=U1,
            op_hash="rem1",
            albums_to_remove=("Immich/Trips", "Immich/Unproven", "Family"),
            album_ids_to_remove={"Immich/Trips": "ID-1"},
        )
    ]
    helper = tmp_path.resolve() / "fake-helper"
    helper.write_text("", encoding="utf-8")
    captured_req: dict[str, object] = {}

    def _run_helper(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        captured_req.update(json.loads(Path(cmd[1]).read_text(encoding="utf-8")))
        stdout = json.dumps(
            {
                "removed_count": 1,
                "skipped_count": 0,
                "removed": [{"uuid": U1, "album_title": "Immich/Trips"}],
                "failures": [],
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    runner = MagicMock(side_effect=_run_helper)
    removed = run_photokit_removals(
        ops, config=cfg, ledger=ledger, runner=runner, helper_path=helper
    )
    assert removed == 1
    captured_removals = captured_req["removals"]
    assert isinstance(captured_removals, list)
    assert [r["album_title"] for r in captured_removals] == ["Immich/Trips"]
    assert ledger._load_bridge_removals()[(U1, "Immich/Trips")]["status"] == "completed"


def test_run_photokit_removals_surfaces_failures_and_clears_intents(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/Trips",),
                album_ids={"Immich/Trips": "ID-1"},
            )
        ]
    )
    ops = [
        WritebackOperation(
            uuid=U1,
            op_hash="rem1",
            albums_to_remove=("Immich/Trips",),
            album_ids_to_remove={"Immich/Trips": "ID-1"},
        )
    ]
    helper = tmp_path.resolve() / "fake-helper"
    helper.write_text("", encoding="utf-8")
    fail_out = json.dumps(
        {
            "removed_count": 0,
            "skipped_count": 1,
            "removed": [],
            "failures": [{"uuid": U1, "album_title": "Immich/Trips", "reason": "denied"}],
        }
    )
    runner = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=fail_out, stderr="")
    )
    with pytest.raises(MetadataBridgeError, match="denied"):
        run_photokit_removals(ops, config=cfg, ledger=ledger, runner=runner, helper_path=helper)
    assert ledger._load_bridge_removals() == {}


def test_refresh_photos_snapshot_tracks_sha_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    payload1 = json.dumps(
        {
            U1: {
                "uuid": U1,
                "original_filename": "a.heic",
                "date": "2026-12-23",
                "albums": [],
                "keywords": [],
                "favorite": False,
            }
        }
    )
    payload2 = json.dumps(
        {
            U1: {
                "uuid": U1,
                "original_filename": "a.heic",
                "date": "2026-12-23",
                "albums": ["Immich/Trips"],
                "keywords": [],
                "favorite": True,
            }
        }
    )
    runner = MagicMock(
        side_effect=[
            subprocess.CompletedProcess(args=[], returncode=0, stdout=payload1, stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout=payload2, stderr=""),
        ]
    )
    with (
        patch(
            "cloudalbumsync.photos_jxa.resolve_trusted_binary",
            return_value="/opt/homebrew/bin/osxphotos",
        ),
        patch(
            "cloudalbumsync.photos_jxa.resolve_osxphotos_python", return_value="/usr/bin/python3"
        ),
        patch("cloudalbumsync.photos_jxa.sys.platform", "linux"),
    ):
        snap1, ref1, chg1 = refresh_photos_snapshot(cfg, now_ts=100.0, runner=runner)
        snap2, ref2, chg2 = refresh_photos_snapshot(cfg, now_ts=110.0, runner=runner)
        snap3, ref3, chg3 = refresh_photos_snapshot(cfg, force=True, now_ts=120.0, runner=runner)
    assert U1 in snap1 and ref1 is True and chg1 is True
    assert U1 in snap2 and ref2 is False and chg2 is False
    assert snap3[U1].favorite is True and ref3 is True and chg3 is True


def _snapshot_runner(stdout: str = "", *, returncode: int = 0, stderr: str = "") -> MagicMock:
    return MagicMock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr
        )
    )


@pytest.fixture
def _stub_osxphotos_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    module = "cloudalbumsync.photos_jxa."
    monkeypatch.setattr(module + "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(module + "resolve_osxphotos_python", lambda _bin: "/usr/bin/python3")


@pytest.mark.usefixtures("_stub_osxphotos_binary")
def test_read_photos_snapshot_leaves_the_saved_snapshot_alone(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    saved = json.dumps({U1: {"uuid": U1, "albums": ["Old"], "album_paths": [["Old"]]}})
    live = json.dumps({U2: {"uuid": U2, "albums": ["New"], "album_paths": [["Folder", "New"]]}})
    refresh_photos_snapshot(cfg, force=True, runner=_snapshot_runner(saved))
    for name in (SNAPSHOT_FILE, SNAPSHOT_SHA_FILE):
        os.utime(cfg.state_dir / name, (1234.0, 1234.0))
    before = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
        for path in cfg.state_dir.iterdir()
    }

    snapshot = read_photos_snapshot(cfg, runner=_snapshot_runner(live))

    assert list(snapshot) == [U2]
    assert snapshot[U2].album_paths == (("Folder", "New"),)
    after = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
        for path in cfg.state_dir.iterdir()
    }
    assert after == before
    assert {SNAPSHOT_FILE, SNAPSHOT_SHA_FILE} <= set(before)
    assert snapshot_watermark(cfg.state_dir) == 1234.0


@pytest.mark.usefixtures("_stub_osxphotos_binary")
def test_read_photos_snapshot_does_not_create_the_state_dir(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    assert read_photos_snapshot(cfg, runner=_snapshot_runner("{}")) == {}
    assert not cfg.state_dir.exists()


@pytest.mark.usefixtures("_stub_osxphotos_binary")
def test_read_and_refresh_run_the_same_command_and_return_the_same_items(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    payload = json.dumps({U1: {"uuid": U1, "album_paths": [["A", "B"]], "favorite": True}})
    read_runner, refresh_runner = _snapshot_runner(payload), _snapshot_runner(payload)
    snapshot = read_photos_snapshot(cfg, runner=read_runner)
    refreshed = refresh_photos_snapshot(cfg, force=True, runner=refresh_runner)
    assert refreshed == (snapshot, True, True)
    assert read_runner.call_args == refresh_runner.call_args
    assert (cfg.state_dir / SNAPSHOT_FILE).read_text(encoding="utf-8") == payload


@pytest.mark.usefixtures("_stub_osxphotos_binary")
def test_read_and_refresh_report_the_same_osxphotos_failure(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    runner = _snapshot_runner(returncode=1, stderr="no access\n")
    message = r"^PhotosDB snapshot failed \(exit=1\): no access$"
    with pytest.raises(MetadataBridgeError, match=message):
        read_photos_snapshot(cfg, runner=runner)
    with pytest.raises(MetadataBridgeError, match=message):
        refresh_photos_snapshot(cfg, force=True, runner=runner)
    assert not cfg.state_dir.exists()


def test_snapshot_saved_by_an_earlier_version_has_unknown_album_paths(tmp_path: Path) -> None:
    rows = {
        U1: {"uuid": U1, "albums": ["Trips"]},
        U2: {"uuid": U2, "albums": [], "album_paths": []},
    }
    (tmp_path / SNAPSHOT_FILE).write_text(json.dumps(rows), encoding="utf-8")
    items = _load_snapshot_file(tmp_path.resolve())
    assert items[U1].albums == ("Trips",)
    assert items[U1].album_paths is None
    assert items[U2].album_paths == ()
    assert items[U1].to_dict()["album_paths"] is None
    assert items[U2].to_dict()["album_paths"] == []


def test_album_paths_do_not_affect_confirmation_or_tombstones(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="pending_sqlite_visibility",
                timestamp=1.0,
                albums_added=("Immich/Trips",),
            )
        ]
    )
    all_paths: list[tuple[tuple[str, ...], ...] | None] = [
        None,
        (("Immich/Trips",),),
        (("Immich", "Trips"), ("Trips",)),
        (),
    ]
    for watermark, paths in enumerate(all_paths, start=1):
        item = PhotoSnapshotItem(
            uuid=U1,
            original_filename="a.heic",
            date="2026-12-23",
            albums=("Immich/Trips",),
            album_paths=paths,
        )
        result = ledger.reconcile_snapshot_confirmation(
            {U1: item}, watermark=float(watermark), now_ts=float(watermark)
        )
        assert result == (0, set())
    assert ledger.load_tombstones() == set()
    assert [e.status for e in ledger.read_entries()] == [
        "pending_sqlite_visibility",
        "confirmed_in_sqlite",
    ]


def test_run_photokit_removals_timeout_retains_intents(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/Trips",),
                album_ids={"Immich/Trips": "ID-1"},
            )
        ]
    )
    ops = [
        WritebackOperation(
            uuid=U1,
            op_hash="rem1",
            albums_to_remove=("Immich/Trips",),
            album_ids_to_remove={"Immich/Trips": "ID-1"},
        )
    ]
    helper = tmp_path.resolve() / "fake-helper"
    helper.write_text("", encoding="utf-8")
    runner = MagicMock(side_effect=subprocess.TimeoutExpired(cmd="h", timeout=120))
    with pytest.raises(MetadataBridgeError, match="retained"):
        run_photokit_removals(ops, config=cfg, ledger=ledger, runner=runner, helper_path=helper)
    assert ledger._load_bridge_removals()[(U1, "Immich/Trips")]["status"] == "intent"


# --- Intents for interrupted writes (#59) --------------------------------------------------------

TRIPS = "Immich/Trips"
FOOD = "Immich/Food"
TWO_ALBUMS = WritebackOperation(uuid=U1, op_hash="h1", albums_to_add=(FOOD, TRIPS))
FOOD_HASH, TRIPS_HASH = (
    compute_op_hash(albums_to_add=(a,), albums_to_remove=(), keywords_to_add=(), favorite=None)
    for a in (FOOD, TRIPS)
)
NOTE = WritebackOperation(uuid=U2, op_hash="h2", keywords_to_add=("immich:note",))


def _proc(stdout: str = "", returncode: int = 0, stderr: str = "") -> MagicMock:
    return MagicMock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr
        )
    )


def _apply(
    cfg: AppConfig, ops: list[WritebackOperation], runner: MagicMock, watermark: float = 1.0
) -> tuple[int, int]:
    with patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="osascript"):
        return apply_jxa_batches(
            ops,
            config=cfg,
            ledger=ProvenanceLedger(cfg.state_dir),
            watermark=watermark,
            now_ts=10.0,
            runner=runner,
        )


def _seen(uid: str, *albums: str) -> dict[str, PhotoSnapshotItem]:
    return {
        uid: PhotoSnapshotItem(
            uuid=uid, original_filename="a.heic", date="2026-12-23", albums=albums
        )
    }


def _intent_keys(cfg: AppConfig) -> set[tuple[str, str]]:
    return set(ProvenanceLedger(cfg.state_dir).load_add_intents())


def test_jxa_intents_are_on_disk_before_osascript_and_cleared_after(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    seen: list[dict[str, Any]] = []

    def _runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        path = cfg.state_dir / ADD_INTENTS_FILE
        assert path.stat().st_mode & 0o777 == 0o600
        seen.extend(json.loads(path.read_text(encoding="utf-8")))
        rows = [
            {"uuid": U1, "op_hash": FOOD_HASH, "status": "ok"},
            {"uuid": U1, "op_hash": TRIPS_HASH, "status": "ok"},
            {"uuid": U2, "op_hash": "h2", "status": "missing"},
        ]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), "")

    assert _apply(cfg, [TWO_ALBUMS, NOTE], MagicMock(side_effect=_runner), 7.0) == (1, 1)
    assert {(i["uuid"], i["op_hash"], i["watermark"]) for i in seen} == {
        (U1, FOOD_HASH, 7.0),
        (U1, TRIPS_HASH, 7.0),
        (U2, "h2", 7.0),
    }
    fields = {i["op_hash"]: (i["albums_added"], i["keywords_added"]) for i in seen}
    assert fields == {
        FOOD_HASH: ([FOOD], []),
        TRIPS_HASH: ([TRIPS], []),
        "h2": ([], ["immich:note"]),
    }
    assert _intent_keys(cfg) == set()


@pytest.mark.parametrize(
    ("runner", "error", "match"),
    [
        (
            MagicMock(side_effect=subprocess.TimeoutExpired(cmd="osascript", timeout=300)),
            MetadataBridgeError,
            "did not finish",
        ),
        (_proc(returncode=1, stderr="boom"), MetadataBridgeError, "exit=1"),
        (_proc(returncode=-9), MetadataBridgeError, "exit=-9"),
        (_proc("not json"), MetadataBridgeError, "Invalid JSON"),
        (_proc(""), MetadataBridgeError, "Invalid JSON"),
        (_proc("{}"), MetadataBridgeError, "Unexpected JSON"),
        (_proc("[1]"), MetadataBridgeError, "Unexpected JSON"),
        (MagicMock(side_effect=KeyboardInterrupt), KeyboardInterrupt, None),
    ],
    ids=["timeout", "exit-1", "signal", "bad-json", "empty", "object", "non-row", "killed"],
)
def test_jxa_intents_kept_when_outcome_is_unknown(
    tmp_path: Path, runner: MagicMock, error: type[BaseException], match: str | None
) -> None:
    cfg = _cfg(tmp_path.resolve())
    with pytest.raises(error, match=match):
        _apply(cfg, [TWO_ALBUMS], runner)
    assert _intent_keys(cfg) == {(U1, FOOD_HASH), (U1, TRIPS_HASH)}
    ledger = ProvenanceLedger(cfg.state_dir)
    assert ledger.read_entries() == []
    # An intent alone is not provenance.
    assert not ledger.can_remove_album(U1, TRIPS)


@pytest.mark.parametrize(
    ("runner", "error"),
    [
        (_proc(returncode=1, stderr="not authorized (-1743)"), TCCPermissionError),
        (MagicMock(side_effect=FileNotFoundError("osascript")), MetadataBridgeError),
    ],
    ids=["automation-denied", "launch-failure"],
)
def test_jxa_intents_cleared_when_nothing_ran(
    tmp_path: Path, runner: MagicMock, error: type[Exception]
) -> None:
    cfg = _cfg(tmp_path.resolve())
    with pytest.raises(error):
        _apply(cfg, [TWO_ALBUMS], runner)
    assert _intent_keys(cfg) == set()


def test_jxa_timeout_keeps_earlier_batches_and_never_starts_later_ones(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())  # batch_size=2
    ops = [
        WritebackOperation(uuid=f"{n}" * 8 + U1[8:], op_hash=f"h{n}", favorite=True)
        for n in range(1, 7)
    ]
    first = json.dumps([{"uuid": op.uuid, "status": "ok"} for op in ops[:2]])
    runner = MagicMock(
        side_effect=[
            subprocess.CompletedProcess([], 0, first, ""),
            subprocess.TimeoutExpired(cmd="osascript", timeout=300),
        ]
    )
    with pytest.raises(MetadataBridgeError, match="did not finish"):
        _apply(cfg, ops, runner)
    assert runner.call_count == 2
    assert [e.op_hash for e in ProvenanceLedger(cfg.state_dir).read_entries()] == ["h1", "h2"]
    assert {op_hash for _, op_hash in _intent_keys(cfg)} == {"h3", "h4"}


def test_jxa_operation_without_a_result_row_keeps_its_intent(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    # A stale `applied_state` value for the same operation is not a result of this batch.
    ProvenanceLedger(cfg.state_dir).save_json_state("applied_state.json", {U2: "h2"})
    out = json.dumps([{"uuid": U1, "op_hash": h, "status": "ok"} for h in (FOOD_HASH, TRIPS_HASH)])
    assert _apply(cfg, [TWO_ALBUMS, NOTE], _proc(out)) == (1, 0)
    assert _intent_keys(cfg) == {(U2, "h2")}


def test_jxa_partial_album_add_is_removable_after_next_snapshot(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    # Photos added the album, but the readback after it failed.
    failed = {"uuid": U1, "status": "error", "error": "album B failed"}
    rows = [
        {**failed, "op_hash": FOOD_HASH, "album_ids": {}},
        {**failed, "op_hash": TRIPS_HASH, "album_ids": {TRIPS: "ID-1"}},
        {"uuid": U2, "op_hash": "h2", "status": "ok"},
    ]
    with pytest.raises(MetadataBridgeError, match="album B failed"):
        _apply(cfg, [TWO_ALBUMS, NOTE], _proc(json.dumps(rows)))
    assert _intent_keys(cfg) == {(U1, FOOD_HASH), (U1, TRIPS_HASH)}

    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.reconcile_snapshot_confirmation(_seen(U1, TRIPS), watermark=2.0, now_ts=20.0)
    assert ledger.can_remove_album(U1, TRIPS)
    assert not ledger.can_remove_album(U1, FOOD)
    # Nested albums can only be removed by their recorded id.
    assert ledger.bridge_written_albums()[U1] == {TRIPS: "ID-1"}


def test_jxa_kept_intent_blocks_resend_until_newer_snapshot(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    timeout = MagicMock(side_effect=subprocess.TimeoutExpired(cmd="osascript", timeout=300))
    with pytest.raises(MetadataBridgeError):
        _apply(cfg, [TWO_ALBUMS], timeout)

    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.reconcile_snapshot_confirmation(_seen(U1), watermark=1.0, now_ts=11.0)
    blocked = _proc("[]")
    assert _apply(cfg, [TWO_ALBUMS], blocked) == (0, 0)
    blocked.assert_not_called()

    ledger.reconcile_snapshot_confirmation(_seen(U1), watermark=2.0, now_ts=12.0)
    out = json.dumps([{"uuid": U1, "op_hash": h, "status": "ok"} for h in (FOOD_HASH, TRIPS_HASH)])
    assert _apply(cfg, [TWO_ALBUMS], _proc(out), 2.0) == (1, 0)
    assert _intent_keys(cfg) == set()


def _removal_setup(root: Path) -> tuple[AppConfig, ProvenanceLedger, WritebackOperation]:
    cfg = _cfg(root)
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=(FOOD, TRIPS),
            )
        ]
    )
    ledger.reconcile_snapshot_confirmation(_seen(U1, FOOD, TRIPS), watermark=1.0, now_ts=1.0)
    op = WritebackOperation(uuid=U1, op_hash="rem1", albums_to_remove=(FOOD, TRIPS))
    return cfg, ledger, op


@pytest.mark.parametrize(
    "runner",
    [
        _proc(returncode=-11),
        _proc(returncode=1),
        _proc(returncode=133),
        _proc(""),
        _proc('{"removed_count": 1, "rem'),
        _proc("[]"),
        _proc("{}"),
        _proc('{"removed_count": "x"}'),
        _proc('{"removed_count": 1}'),
        _proc('{"removed_count": 0, "skipped_count": 0, "removed": [], "failures": []}'),
    ],
    ids=[
        "signal",
        "exit-1",
        "exit-133",
        "empty",
        "truncated",
        "array",
        "no-fields",
        "bad-count",
        "count-mismatch",
        "unreported",
    ],
)
def test_removal_helper_crash_keeps_intents_and_creates_no_tombstone(
    tmp_path: Path, runner: MagicMock
) -> None:
    cfg, ledger, op = _removal_setup(tmp_path.resolve())
    with pytest.raises(MetadataBridgeError):
        run_photokit_removals(
            [op], config=cfg, ledger=ledger, runner=runner, helper_path=tmp_path / "helper"
        )
    removals = ledger._load_bridge_removals()
    assert {pair: meta["status"] for pair, meta in removals.items()} == {
        (U1, FOOD): "intent",
        (U1, TRIPS): "intent",
    }
    # The helper had already removed one album before it stopped.
    added, _ = ledger.reconcile_snapshot_confirmation(_seen(U1, FOOD), watermark=2.0, now_ts=2.0)
    assert added == 0
    assert ledger.load_tombstones() == set()


@pytest.mark.parametrize(
    "runner",
    [
        _proc(returncode=2),
        _proc(returncode=3),
        _proc('{"removed_count": 0, "skipped_count": 2}'),
        MagicMock(side_effect=PermissionError("helper")),
    ],
    ids=["bad-request", "no-permission", "all-skipped", "launch-failure"],
)
def test_removal_intents_cleared_when_nothing_changed(tmp_path: Path, runner: MagicMock) -> None:
    cfg, ledger, op = _removal_setup(tmp_path.resolve())
    with pytest.raises(MetadataBridgeError):
        run_photokit_removals(
            [op], config=cfg, ledger=ledger, runner=runner, helper_path=tmp_path / "helper"
        )
    assert ledger._load_bridge_removals() == {}


@pytest.mark.parametrize(
    "second",
    [
        _proc(returncode=3),
        _proc('{"removed_count": 0, "skipped_count": 2}'),
        MagicMock(side_effect=PermissionError("helper")),
    ],
    ids=["no-permission", "all-skipped", "launch-failure"],
)
def test_harmless_failure_does_not_clear_intents_of_an_earlier_crash(
    tmp_path: Path, second: MagicMock
) -> None:
    cfg, ledger, op = _removal_setup(tmp_path.resolve())
    # Both runs use the same cached snapshot, so the second plans the same removals again.
    for runner in (_proc(returncode=-11), second):
        with pytest.raises(MetadataBridgeError):
            run_photokit_removals(
                [op], config=cfg, ledger=ledger, runner=runner, helper_path=tmp_path / "helper"
            )
    added, _ = ledger.reconcile_snapshot_confirmation(_seen(U1, FOOD), watermark=2.0, now_ts=2.0)
    assert added == 0
    assert ledger.load_tombstones() == set()


class _StubAlbumInfo:
    def __init__(
        self, title: str | None, folder_names: list[str], uuid: str = "ALBUM", shared: bool = False
    ) -> None:
        self.title = title
        self.folder_names = folder_names
        self.uuid = uuid
        self.shared = shared


class _StubPhoto:
    def __init__(
        self, uuid: str, album_info: list[_StubAlbumInfo], *, hidden: bool = False
    ) -> None:
        self.uuid = uuid.lower()
        self.hidden = hidden
        self.original_filename = "a.heic"
        self.date = datetime(2026, 12, 23, tzinfo=UTC)
        self.date_modified = None
        self.album_info = album_info
        self.albums = [a.title for a in album_info]
        self.keywords = ["immich:trip"]
        self.favorite = True
        self.persons: list[str | None] | None = []


def _run_snapshot_snippet(
    monkeypatch: pytest.MonkeyPatch, photos: list[_StubPhoto]
) -> dict[str, dict[str, object]]:
    stub = types.ModuleType("osxphotos")
    seen: dict[str, str] = {}
    shared_reads: list[int] = []

    class PhotosDB:
        def __init__(self, dbfile: str) -> None:
            seen["dbfile"] = dbfile

        def photos(self) -> list[_StubPhoto]:
            return photos

        @property
        def album_info_shared(self) -> list[_StubAlbumInfo]:
            shared_reads.append(1)
            return [a for p in photos for a in p.album_info or [] if a.shared]

    stub.PhotosDB = PhotosDB  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "osxphotos", stub)
    monkeypatch.setattr(sys, "argv", ["-c", "/tmp/Library.photoslibrary"])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(SNAPSHOT_PY_SNIPPET, "<snapshot>", "exec"), {"__name__": "__main__"})
    assert seen["dbfile"] == "/tmp/Library.photoslibrary"
    assert len(shared_reads) == 1  # once per run, not once per photo
    result: dict[str, dict[str, object]] = json.loads(out.getvalue())
    return result


def test_snapshot_snippet_adds_joined_folder_paths_and_keeps_plain_titles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photos = [
        _StubPhoto(
            U1,
            [
                _StubAlbumInfo("2026-Alps", ["Immich", "Travel"]),
                _StubAlbumInfo("Flat", []),
                _StubAlbumInfo("Immich/Mine", ["Personal"]),
                _StubAlbumInfo("Leaf", ["Bad/Folder"]),
                _StubAlbumInfo("Orphan", ["", "Immich"]),
            ],
        ),
        _StubPhoto(U2, [_StubAlbumInfo("Immich/Trips", [])]),
    ]
    items = _run_snapshot_snippet(monkeypatch, photos)
    assert items[U1]["albums"] == [
        "2026-Alps",
        "Flat",
        "Immich/Mine",
        "Immich/Travel/2026-Alps",
        "Leaf",
        "Orphan",
    ]
    # Albums outside folders are unchanged.
    assert items[U2]["albums"] == ["Immich/Trips"]
    assert items[U2]["uuid"] == U2
    assert items[U2]["keywords"] == ["immich:trip"]
    assert items[U2]["mod_ts"] == 0.0


def test_snapshot_snippet_lists_exact_album_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    photos = [
        _StubPhoto(
            U1,
            [
                _StubAlbumInfo("Trips", ["Work"]),
                _StubAlbumInfo("Trips", ["Family", "2026"]),
                _StubAlbumInfo("Trips", ["Work"]),
                _StubAlbumInfo("Flat", []),
                _StubAlbumInfo("Work/Trips", []),
                _StubAlbumInfo("Leaf", ["Bad/Folder"]),
            ],
        ),
        _StubPhoto(U2, []),
    ]
    items = _run_snapshot_snippet(monkeypatch, photos)
    # Albums with the same folders and title count as one.
    assert items[U1]["album_paths"] == [
        ["Bad/Folder", "Leaf"],
        ["Family", "2026", "Trips"],
        ["Flat"],
        ["Work", "Trips"],
        ["Work/Trips"],
    ]
    assert items[U1]["albums"] == ["Family/2026/Trips", "Flat", "Leaf", "Trips", "Work/Trips"]
    assert items[U2]["album_paths"] == []


def test_snapshot_snippet_tolerates_missing_album_info(monkeypatch: pytest.MonkeyPatch) -> None:
    photo = _StubPhoto(U1, [])
    photo.albums = ["Immich/Trips"]
    photo.album_info = None  # type: ignore[assignment]
    items = _run_snapshot_snippet(monkeypatch, [photo])
    assert items[U1]["albums"] == ["Immich/Trips"]
    assert items[U1]["album_paths"] is None  # unknown, not "in no album"
    assert items[U1]["user_albums"] is None


def test_snapshot_snippet_lists_named_people_only(monkeypatch: pytest.MonkeyPatch) -> None:
    named, unnamed, unknown = _StubPhoto(U1, []), _StubPhoto(U2, []), _StubPhoto(U3, [])
    named.persons = ["Robin Sample", "_UNKNOWN_", "Avery Example", "", None, "Robin Sample"]
    unnamed.persons = ["_UNKNOWN_"]
    unknown.persons = None
    items = _run_snapshot_snippet(monkeypatch, [named, unnamed, unknown])
    assert items[U1]["persons"] == ["Avery Example", "Robin Sample"]
    assert items[U2]["persons"] == []
    assert items[U3]["persons"] is None


def test_snapshot_snippet_tells_an_unknown_shared_library_flag_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared, personal, unknown = _StubPhoto(U1, []), _StubPhoto(U2, []), _StubPhoto(U3, [])
    shared.shared_library = True  # type: ignore[attr-defined]
    personal.shared_library = False  # type: ignore[attr-defined]
    items = _run_snapshot_snippet(monkeypatch, [shared, personal, unknown])
    assert [items[uid]["shared_library"] for uid in (U1, U2, U3)] == [True, False, None]


def test_snapshot_saved_by_an_earlier_version_has_unknown_names(tmp_path: Path) -> None:
    rows = {U1: {"albums": ["Trips"]}, U2: {"persons": []}, U3: {"persons": ["Avery Example"]}}
    items = _load_snapshot_file(_save_rows(tmp_path.resolve(), rows))
    assert items[U1].albums == ("Trips",)
    assert [items[uid].persons for uid in (U1, U2, U3)] == [None, (), ("Avery Example",)]


def test_names_are_not_copied_into_the_confirmed_snapshot(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    item = PhotoSnapshotItem(U1, "a.heic", "2026-12-23", persons=("Avery Example",))
    ledger.save_confirmed_snapshot({U1: item})
    saved = (tmp_path / "state" / "confirmed_snapshot.json").read_text("utf-8")
    assert "a.heic" in saved
    assert "Avery Example" not in saved


def _user_album(
    album_id: str, folders: list[str], title: str, *, shared: bool = False
) -> dict[str, object]:
    return {"id": album_id, "folders": folders, "title": title, "shared": shared}


def _mirror_library() -> list[_StubPhoto]:
    return [
        _StubPhoto(
            U1,
            [
                _StubAlbumInfo("Trips", ["Work"], "A2"),
                _StubAlbumInfo("Trips", ["Family", "2026"], "A1"),
                _StubAlbumInfo("Trips", ["Work"], "A3"),
                _StubAlbumInfo("Work/Trips", [], "A4"),
                _StubAlbumInfo("Leaf", ["Bad/Folder"], "A5"),
                _StubAlbumInfo("", ["Work"], "A6"),
                _StubAlbumInfo("Stream", [], "S1", shared=True),
            ],
        ),
        _StubPhoto(U2, [], hidden=True),
    ]


def test_snapshot_snippet_lists_user_albums_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    items = _run_snapshot_snippet(monkeypatch, _mirror_library())
    # Unlike `album_paths`, albums with the same folders and title stay apart.
    assert items[U1]["user_albums"] == [
        _user_album("A1", ["Family", "2026"], "Trips"),
        _user_album("A2", ["Work"], "Trips"),
        _user_album("A3", ["Work"], "Trips"),
        _user_album("A4", [], "Work/Trips"),
        _user_album("A5", ["Bad/Folder"], "Leaf"),
        _user_album("A6", ["Work"], ""),
        _user_album("S1", [], "Stream", shared=True),
    ]
    assert items[U1]["hidden"] is False
    assert items[U2]["user_albums"] == []
    assert items[U2]["hidden"] is True


def test_snapshot_snippet_keeps_the_double_listing_in_albums(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    photo = _StubPhoto(U1, [_StubAlbumInfo("2026-Alps", ["Immich", "Travel"], "A1")])
    items = _run_snapshot_snippet(monkeypatch, [photo])
    new_fields = {"user_albums", "hidden", "persons", "shared_library"}
    assert {key: value for key, value in items[U1].items() if key not in new_fields} == {
        "uuid": U1,
        "original_filename": "a.heic",
        "date": "2026-12-23T00:00:00+00:00",
        "albums": ["2026-Alps", "Immich/Travel/2026-Alps"],
        "album_paths": [["Immich", "Travel", "2026-Alps"]],
        "keywords": ["immich:trip"],
        "favorite": True,
        "mod_ts": 0.0,
    }
    assert items[U1]["user_albums"] == [_user_album("A1", ["Immich", "Travel"], "2026-Alps")]


def test_snapshot_snippet_reads_an_album_without_a_title(monkeypatch: pytest.MonkeyPatch) -> None:
    # osxphotos lists the missing title as None in `albums` too, which cannot be sorted with names.
    photo = _StubPhoto(U1, [_StubAlbumInfo(None, [], "A1"), _StubAlbumInfo("Trips", [], "A2")])
    items = _run_snapshot_snippet(monkeypatch, [photo])
    assert items[U1]["user_albums"] == [_user_album("A1", [], ""), _user_album("A2", [], "Trips")]
    assert items[U1]["albums"] == [None, "Trips"]


def _save_rows(state_dir: Path, rows: dict[str, Any]) -> Path:
    (state_dir / SNAPSHOT_FILE).write_text(json.dumps(rows), encoding="utf-8")
    return state_dir


def test_mirror_loader_returns_photos_and_albums(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _run_snapshot_snippet(monkeypatch, _mirror_library())
    snapshot = load_mirror_snapshot(_save_rows(tmp_path.resolve(), rows))
    assert snapshot == MirrorSnapshot(
        albums=(
            MirrorAlbum("A1", ("Family", "2026"), "Trips"),
            MirrorAlbum("A2", ("Work",), "Trips"),
            MirrorAlbum("A3", ("Work",), "Trips"),
            MirrorAlbum("A4", (), "Work/Trips"),
            MirrorAlbum("A5", ("Bad/Folder",), "Leaf"),
            MirrorAlbum("A6", ("Work",), ""),
            MirrorAlbum("S1", (), "Stream", shared=True),
        ),
        photos=(
            MirrorPhoto(U1, ("A1", "A2", "A3", "A4", "A5", "A6", "S1")),
            MirrorPhoto(U2, (), hidden=True),
        ),
    )


def test_mirror_loader_lists_an_album_of_several_photos_once(tmp_path: Path) -> None:
    row = {"user_albums": [_user_album("A1", [], "Trips")], "hidden": False}
    snapshot = load_mirror_snapshot(_save_rows(tmp_path.resolve(), {U1: row, U2: row}))
    assert snapshot is not None
    assert snapshot.albums == (MirrorAlbum("A1", (), "Trips"),)
    assert [photo.album_ids for photo in snapshot.photos] == [("A1",), ("A1",)]


def test_mirror_loader_tells_an_old_snapshot_from_a_library_without_albums(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path.resolve()
    old_row = {"uuid": U1, "albums": ["Trips"], "album_paths": [["Trips"]]}
    new_row = {"uuid": U2, "albums": [], "user_albums": [], "hidden": False}
    assert load_mirror_snapshot(_save_rows(state_dir, {U1: old_row})) is None
    assert load_mirror_snapshot(_save_rows(state_dir, {U1: old_row, U2: new_row})) is None
    assert load_mirror_snapshot(_save_rows(state_dir, {U2: new_row})) == MirrorSnapshot(
        albums=(), photos=(MirrorPhoto(U2, ()),)
    )
    assert load_mirror_snapshot(_save_rows(state_dir, {})) == MirrorSnapshot(albums=(), photos=())


def test_mirror_loader_keeps_unknown_albums_apart_from_no_album(tmp_path: Path) -> None:
    rows = {U1: {"user_albums": None, "hidden": False}, U2: {"user_albums": [], "hidden": False}}
    snapshot = load_mirror_snapshot(_save_rows(tmp_path.resolve(), rows))
    assert snapshot is not None
    assert [photo.album_ids for photo in snapshot.photos] == [None, ()]


def test_snapshot_snippet_keeps_nfd_folder_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    nfd_folder = unicodedata.normalize("NFD", "Caf\u00e9")
    photos = [_StubPhoto(U1, [_StubAlbumInfo("Alps", ["Immich", nfd_folder])])]
    items = _run_snapshot_snippet(monkeypatch, photos)
    assert f"Immich/{nfd_folder}/Alps" in items[U1]["albums"]  # type: ignore[operator]


def test_snapshot_snippet_is_self_contained() -> None:
    imported: set[str] = set()
    for node in ast.walk(ast.parse(SNAPSHOT_PY_SNIPPET)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"json", "sys", "osxphotos"}


# --- JXA lookups against a stub Photos object ---------------------------------------------------

NODE = shutil.which("node")

# Replaces `run` (the later declaration wins), so `Application("Photos")` is never called and no
# Automation permission is needed. An album `whose` match re-runs its filter on every use, like a
# real JXA specifier, so the counters also catch a cached match that still scans.
JXA_STUB_HARNESS = r"""
function run(argv) {
  var state = JSON.parse(argv[0]);
  var calls = {
    item_by_id: [], item_whose: [], item_scans: [], album_whose: [], album_names: 0, made: []
  };
  function fail(number) {
    var e = new Error("stub error " + number);
    e.errorNumber = number;
    throw e;
  }
  function mediaItem(row, onUse) {
    var item = {
      id: function () { onUse(); return row.id; },
      exists: function () { onUse(); return true; }
    };
    ["keywords", "favorite"].forEach(function (key) {
      Object.defineProperty(item, key, {
        get: function () { return function () { onUse(); return row[key]; }; },
        set: function (v) { onUse(); row[key] = v; }
      });
    });
    return item;
  }
  function album(row, onUse) {
    return {
      row: row,
      id: function () { onUse(); return row.id; },
      name: function () { onUse(); return row.name; },
      exists: function () { onUse(); return true; }
    };
  }
  function noUse() {}
  function gone() {
    return {exists: function () {
      if (state.exists_error) { fail(state.exists_error); }
      return false;
    }};
  }
  function byId(rows, id, wrap) {
    var row = rows.find(function (r) { return r.id === id; });
    return row ? wrap(row, noUse) : gone();
  }
  var photos = {
    mediaItems: {
      byId: function (id) { calls.item_by_id.push(id); return byId(state.items, id, mediaItem); },
      whose: function (q) {
        calls.item_whose.push(q.id._beginsWith);
        var scan = function () { calls.item_scans.push(q.id._beginsWith); };
        return state.items.filter(function (r) { return r.id.startsWith(q.id._beginsWith); })
          .map(function (r) { return mediaItem(r, scan); });
      }
    },
    albums: {
      id: function () { return state.albums.map(function (r) { return r.id; }); },
      name: function () {
        calls.album_names++;
        return state.albums.map(function (r) { return r.name; });
      },
      byId: function (id) { return byId(state.albums, id, album); },
      whose: function (q) {
        var scan = function () { calls.album_whose.push(q.name); };
        scan();
        return state.albums.filter(function (r) { return r.name === q.name; })
          .map(function (r) { return album(r, scan); });
      }
    },
    make: function (args) {
      var name = args.withProperties.name;
      if (state.fail_make_once) { state.fail_make_once = false; fail(-1712); }
      calls.made.push(name);
      var row = {id: "NEW-" + calls.made.length, name: name, members: []};
      state.albums.push(row);
      return album(row, noUse);
    },
    add: function (items, opts) {
      items.forEach(function (i) { opts.to.row.members.push(i.id()); });
    }
  };
  var rows = JSON.parse(JSON.stringify(applyOperations(photos, state.ops)));
  return JSON.stringify({rows: rows, calls: calls, state: state});
}
"""


@pytest.fixture(
    params=[
        pytest.param(
            "osascript",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS osascript"),
        ),
        pytest.param("node", marks=pytest.mark.skipif(NODE is None, reason="needs node")),
    ]
)
def js_engine(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _item(uuid: str, suffix: str = "/L0/001") -> dict[str, Any]:
    return {"id": uuid + suffix, "keywords": ["old"], "favorite": False}


def _album(cid: str, name: str) -> dict[str, Any]:
    return {"id": cid, "name": name, "members": []}


def _op(uuid: str, *albums: str, **fields: Any) -> dict[str, Any]:
    op = WritebackOperation(uuid=uuid, op_hash=f"h-{uuid[:1]}", albums_to_add=albums)
    return {**op.to_dict(), **fields}


def _run_stubbed(engine: str, **state: Any) -> dict[str, Any]:
    argument = json.dumps(state)
    if engine == "osascript":
        cmd = ["/usr/bin/osascript", "-l", "JavaScript", "-", argument]
        script = JXA_APPLY_SCRIPT + JXA_STUB_HARNESS
    else:
        assert NODE is not None
        cmd = [NODE, "-", argument]
        script = (
            "var ObjC = {import: function () {}};\n"
            + JXA_APPLY_SCRIPT
            + JXA_STUB_HARNESS
            + "\nconsole.log(run(process.argv.slice(2)));\n"
        )
    proc = subprocess.run(
        cmd, input=script, capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 0, proc.stderr
    result: dict[str, Any] = json.loads(proc.stdout)
    for row in result["rows"]:
        elapsed = row.pop("elapsed_ms")
        assert isinstance(elapsed, int) and elapsed >= 0
    return result


def test_jxa_finds_asset_by_id_without_scanning(js_engine: str) -> None:
    op = _op(U1, keywords_to_add=["old", "new"], favorite=True)
    result = _run_stubbed(js_engine, items=[_item(U2), _item(U1)], albums=[], ops=[op])
    assert result["calls"]["item_by_id"] == [f"{U1}/L0/001"]
    assert result["calls"]["item_whose"] == []
    assert result["rows"] == [
        {
            "uuid": U1,
            "op_hash": "h-1",
            "status": "ok",
            "album_ids": {},
            "readback": {"keywords": ["old", "new"], "favorite": True},
        }
    ]
    assert result["state"]["items"][0] == _item(U2)


@pytest.mark.parametrize("exists_error", [0, -1728, -1719])
def test_jxa_falls_back_to_prefix_search_before_reporting_missing(
    js_engine: str, exists_error: int
) -> None:
    result = _run_stubbed(
        js_engine,
        items=[_item(U1, "/L0/other")],
        albums=[],
        ops=[_op(U1, favorite=True), _op(U2, favorite=True)],
        exists_error=exists_error,
    )
    assert result["calls"]["item_whose"] == [U1, U2]
    assert [row["status"] for row in result["rows"]] == ["ok", "missing"]
    assert result["state"]["items"][0]["favorite"] is True


def test_jxa_fallback_match_is_pinned_by_id_after_one_scan(js_engine: str) -> None:
    op = _op(U1, "Immich/A", keywords_to_add=["new"], favorite=True)
    result = _run_stubbed(
        js_engine, items=[_item(U1, "/L0/other")], albums=[], ops=[op], exists_error=0
    )
    assert result["rows"][0]["status"] == "ok"
    # Only the single read of the match's id may re-run the whole-library search.
    assert result["calls"]["item_scans"] == [U1]


def test_jxa_lookup_error_is_not_reported_as_missing(js_engine: str) -> None:
    result = _run_stubbed(
        js_engine, items=[], albums=[], ops=[_op(U1, favorite=True)], exists_error=-1712
    )
    assert result["calls"]["item_whose"] == []
    assert result["rows"][0]["status"] == "error"
    assert "-1712" in result["rows"][0]["error"]


def test_jxa_looks_up_each_album_once_per_batch(js_engine: str) -> None:
    names = ["Immich/Old", "Immich/New", "Immich/Other"]
    result = _run_stubbed(
        js_engine,
        items=[_item(U1), _item(U2)],
        albums=[_album("FIRST", "Immich/Old"), _album("SECOND", "Immich/Old")],
        ops=[_op(U1, *names), _op(U2, *names)],
    )
    assert result["calls"]["made"] == ["Immich/New", "Immich/Other"]
    # One search plus one read of the match's id; no search for the second asset.
    assert result["calls"]["album_whose"] == [
        "Immich/Old",
        "Immich/Old",
        "Immich/New",
        "Immich/Other",
    ]
    both = [f"{U1}/L0/001", f"{U2}/L0/001"]
    members = {row["id"]: row["members"] for row in result["state"]["albums"]}
    assert members == {"FIRST": both, "SECOND": [], "NEW-1": both, "NEW-2": both}
    for row in result["rows"]:
        assert row["album_ids"]["Immich/Old"] == "FIRST"
        assert row["album_ids"]["Immich/New"] == "NEW-1"


def test_jxa_looks_up_targeted_album_once_per_batch(js_engine: str) -> None:
    target = {"folders": [], "title": "Trips", "album_ids": [], "create_nested": True}
    ops = [_op(uid, "Trips", album_targets={"Trips": target}) for uid in (U1, U2)]
    result = _run_stubbed(js_engine, items=[_item(U1), _item(U2)], albums=[], ops=ops)
    assert result["calls"]["album_names"] == 1
    assert result["calls"]["made"] == ["Trips"]
    assert [row["album_ids"] for row in result["rows"]] == [{"Trips": "NEW-1"}] * 2


def test_jxa_failed_album_creation_is_not_cached(js_engine: str) -> None:
    result = _run_stubbed(
        js_engine,
        items=[_item(U1), _item(U2)],
        albums=[],
        ops=[_op(U1, "Immich/New"), _op(U2, "Immich/New")],
        fail_make_once=True,
    )
    assert [row["status"] for row in result["rows"]] == ["error", "ok"]
    assert result["calls"]["made"] == ["Immich/New"]


def test_apply_jxa_batches_accepts_rows_with_and_without_elapsed_ms(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ops = [WritebackOperation(uuid=uid, op_hash="h", favorite=True) for uid in (U1, U2)]
    rows = [
        {"uuid": U1, "op_hash": "h", "status": "ok", "elapsed_ms": 12},
        {"uuid": U2, "op_hash": "h", "status": "ok"},
    ]
    done = subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(rows), stderr="")
    with patch(
        "cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/osascript"
    ):
        result = apply_jxa_batches(
            ops, config=cfg, ledger=ledger, runner=MagicMock(return_value=done)
        )
    assert result == (2, 0)
    assert [entry.uuid for entry in ledger.read_entries()] == [U1, U2]


def test_jxa_finds_each_asset_once_for_all_its_writes(js_engine: str) -> None:
    ops = [
        _op(U1, "Immich/A"),
        _op(U1, favorite=True),
        _op(U1, keywords_to_add=["new"]),
        _op(U2, "Immich/A"),
        _op(U2, favorite=True),
    ]
    result = _run_stubbed(
        js_engine, items=[_item(U1, "/L0/other")], albums=[], ops=ops, exists_error=0
    )
    assert [row["status"] for row in result["rows"]] == ["ok"] * 3 + ["missing"] * 2
    # A search scans the whole library, so it must not be repeated for every write.
    assert result["calls"]["item_whose"] == [U1, U2]
    item = result["state"]["items"][0]
    assert (item["favorite"], item["keywords"]) == (True, ["old", "new"])


# --- One write per album, favorite and keyword set (#64) ----------------------------------------

FIXTURES = Path(__file__).parent / "fixtures"
FAIL = "error"


class _Photos:
    """Answers each write by its field: `fields` maps an album, "fav" or "kw" to a status."""

    def __init__(self, **fields: str) -> None:
        self.fields = fields
        self.batches: list[list[tuple[str, str]]] = []

    def __call__(self, cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        ops = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        names = [self._field(op) for op in ops]
        self.batches.append([(op["uuid"], name) for op, name in zip(ops, names, strict=True)])
        rows = [
            {
                "uuid": op["uuid"],
                "op_hash": op["op_hash"],
                "status": self.fields.get(name.rsplit("/", 1)[-1], "ok"),
                "album_ids": {name: f"ID-{name}"} if op["albums_to_add"] else {},
            }
            for op, name in zip(ops, names, strict=True)
        ]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), "")

    @staticmethod
    def _field(op: dict[str, Any]) -> str:
        fields = [*op["albums_to_add"]]
        fields += ["fav"] if op["favorite"] is not None else []
        fields += ["kw"] if op["keywords_to_add"] else []
        assert len(fields) == 1, "every payload row must hold one field"
        return str(fields[0])

    @property
    def sent(self) -> list[tuple[str, str]]:
        return [write for batch in self.batches for write in batch]


def _record(uid: str, *albums: str, **fields: Any) -> dict[str, Any]:
    return {"uuid": uid, "albums": list(albums), **fields}


def _full(uid: str, *albums: str) -> dict[str, Any]:
    return _record(uid, *(albums or (FOOD, TRIPS)), favorite=True, keywords=["immich:note"])


def _plan(
    cfg: AppConfig,
    *records: dict[str, Any],
    snapshot: dict[str, PhotoSnapshotItem] | None = None,
    quarantined: set[str] | None = None,
) -> list[WritebackOperation]:
    return reconcile_operations(
        list(records),
        ledger=ProvenanceLedger(cfg.state_dir),
        snapshot=snapshot or {},
        quarantined_ops=quarantined,
    )


def _send(
    cfg: AppConfig, ops: list[WritebackOperation], photos: _Photos, watermark: float = 1.0
) -> tuple[int, int]:
    return _apply(cfg, ops, MagicMock(side_effect=photos), watermark)


def test_each_write_of_an_asset_gets_its_own_ledger_row(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    photos = _Photos()
    assert _send(cfg, _plan(cfg, _full(U1)), photos) == (1, 0)
    assert photos.sent == [(U1, FOOD), (U1, TRIPS), (U1, "fav"), (U1, "kw")]
    entries = ProvenanceLedger(cfg.state_dir).read_entries()
    assert [(e.albums_added, e.album_ids, e.favorite, e.keywords_added) for e in entries] == [
        ((FOOD,), {FOOD: f"ID-{FOOD}"}, None, ()),
        ((TRIPS,), {TRIPS: f"ID-{TRIPS}"}, None, ()),
        ((), {}, True, ()),
        ((), {}, None, ("immich:note",)),
    ]
    assert len({e.op_hash for e in entries}) == 4
    assert _intent_keys(cfg) == set()


def test_failed_write_is_the_only_one_sent_again(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ops = _plan(cfg, _full(U1))
    with pytest.raises(MetadataBridgeError, match=r"JXA failed for 1 operation"):
        _send(cfg, ops, _Photos(Trips=FAIL))
    ledger = ProvenanceLedger(cfg.state_dir)
    assert len(ledger.read_entries()) == 3
    assert _intent_keys(cfg) == {(U1, TRIPS_HASH)}
    assert not ledger.can_remove_album(U1, TRIPS)

    # The next snapshot shows the other writes; the failed one was never applied.
    seen = {
        U1: PhotoSnapshotItem(
            U1, "a.heic", "2026-12-23", albums=(FOOD,), keywords=("immich:note",), favorite=True
        )
    }
    assert ledger.reconcile_snapshot_confirmation(seen, watermark=2.0, now_ts=2.0) == (0, set())
    assert ledger.load_tombstones() == set()
    # Even the unchanged, combined operation sends only the write that failed.
    photos = _Photos()
    assert _send(cfg, _plan(cfg, _full(U1), snapshot=seen), photos, 2.0) == (1, 0)
    assert photos.sent == [(U1, TRIPS)]


def test_pending_writes_are_not_sent_again_after_an_unrelated_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _send(cfg, _plan(cfg, _full(U1, TRIPS)), _Photos())
    photos = _Photos()
    assert _send(cfg, _plan(cfg, _full(U1, TRIPS, FOOD)), photos) == (1, 0)
    assert photos.sent == [(U1, FOOD)]


def test_quarantined_write_is_not_sent_again_after_an_unrelated_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _send(cfg, _plan(cfg, _record(U1, TRIPS)), _Photos())
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.reconcile_snapshot_confirmation(_seen(U1), watermark=2.0, now_ts=2.0)
    _, quarantined = ledger.reconcile_snapshot_confirmation(_seen(U1), watermark=3.0, now_ts=3.0)
    assert quarantined == {f"{U1}:{TRIPS_HASH}"}
    photos = _Photos()
    ops = _plan(cfg, _full(U1), quarantined=quarantined)
    assert _send(cfg, ops, photos, 3.0) == (1, 0)
    assert photos.sent == [(U1, FOOD), (U1, "fav"), (U1, "kw")]


def test_one_unwritable_field_does_not_quarantine_the_others(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _send(cfg, _plan(cfg, _record(U1, FOOD, TRIPS)), _Photos())
    ledger = ProvenanceLedger(cfg.state_dir)
    for watermark in (2.0, 3.0):
        added, quarantined = ledger.reconcile_snapshot_confirmation(
            _seen(U1, FOOD), watermark=watermark, now_ts=watermark
        )
        assert added == 0
    assert quarantined == {f"{U1}:{TRIPS_HASH}"}
    assert ledger.can_remove_album(U1, FOOD)
    assert not ledger.can_remove_album(U1, TRIPS)


def test_counts_are_per_asset_and_need_every_sent_write(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ops = _plan(cfg, _full(U1), _record(U2, TRIPS))
    # Photos returned no usable answer for one write of the first asset.
    photos = _Photos()

    def _drop_last(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        rows = json.loads(photos(cmd, **kw).stdout)
        dropped = [r for r in rows if r["op_hash"] != FOOD_HASH]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(dropped), "")

    assert _apply(cfg, ops, MagicMock(side_effect=_drop_last)) == (1, 0)
    assert _intent_keys(cfg) == {(U1, FOOD_HASH)}
    assert len(ProvenanceLedger(cfg.state_dir).read_entries()) == 4


def test_missing_asset_parks_every_write_and_counts_once(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ops = _plan(cfg, _full(U1))
    gone = _Photos(Food="missing", Trips="missing", fav="missing", kw="missing")
    assert _send(cfg, ops, gone) == (0, 1)
    parked = ProvenanceLedger(cfg.state_dir).load_parked_writes()
    assert len(parked[U1]) == 4
    assert _intent_keys(cfg) == set()
    again = _Photos()
    assert _send(cfg, ops, again) == (0, 0)
    assert again.batches == []


def test_missing_and_applied_write_of_one_asset_are_both_kept(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ProvenanceLedger(cfg.state_dir).save_parked_writes({U1: {"parked-earlier"}})
    ops = _plan(cfg, _record(U1, FOOD, TRIPS))
    assert _send(cfg, ops, _Photos(Food="missing")) == (0, 1)
    ledger = ProvenanceLedger(cfg.state_dir)
    assert [e.op_hash for e in ledger.read_entries()] == [TRIPS_HASH]
    # The applied write proves the asset is back, so the older parked write is dropped.
    assert ledger.load_parked_writes() == {U1: {FOOD_HASH}}


def test_batch_size_counts_assets_and_keeps_their_writes_together(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())  # batch_size=2
    uids = [f"{n}" * 8 + U1[8:] for n in (1, 2, 3)]
    photos = _Photos()
    assert _send(cfg, _plan(cfg, *(_full(uid) for uid in uids)), photos) == (3, 0)
    assert [{uid for uid, _ in batch} for batch in photos.batches] == [set(uids[:2]), {uids[2]}]
    assert [len(batch) for batch in photos.batches] == [8, 4]


def test_result_rows_with_an_unclear_hash_are_ignored(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    rows = [
        {"uuid": U1, "status": "ok"},  # two writes were sent, so this could be either
        {"uuid": U2, "op_hash": "other", "status": "ok"},
    ]
    assert _apply(cfg, [TWO_ALBUMS, NOTE], _proc(json.dumps(rows))) == (0, 0)
    assert ProvenanceLedger(cfg.state_dir).read_entries() == []
    assert _intent_keys(cfg) == {(U1, FOOD_HASH), (U1, TRIPS_HASH), (U2, "h2")}


def test_removal_run_reads_the_ledger_once(tmp_path: Path) -> None:
    cfg, ledger, op = _removal_setup(tmp_path.resolve())
    done = _proc('{"removed_count": 2, "skipped_count": 0}')
    with patch.object(ledger, "read_entries", wraps=ledger.read_entries) as read:
        removed = run_photokit_removals(
            [op], config=cfg, ledger=ledger, runner=done, helper_path=tmp_path / "helper"
        )
    assert removed == 2
    assert read.call_count == 1


# `ledger_v0_1_0_*` were written by the v0.1.0 tag: the same two albums, favorite and keyword under
# one hash, for one asset that is quarantined, one that is pending and one that is parked.
OLD_QUARANTINED, OLD_PENDING, OLD_PARKED = (f"{n}" * 8 + U1[8:] for n in (1, 2, 3))


def _upgraded(root: Path) -> AppConfig:
    cfg = _cfg(root)
    cfg.state_dir.mkdir(parents=True)
    for name in ("bridge_writes.jsonl", MISSING_STATE_FILE):
        shutil.copyfile(FIXTURES / f"ledger_v0_1_0_{name}", cfg.state_dir / name)
    return cfg


@pytest.mark.parametrize("uid", [OLD_QUARANTINED, OLD_PENDING, OLD_PARKED])
def test_upgrade_does_not_resend_a_combined_operation(tmp_path: Path, uid: str) -> None:
    cfg = _upgraded(tmp_path.resolve())
    photos = _Photos()
    assert _send(cfg, _plan(cfg, _full(uid)), photos, 3.0) == (0, 0)
    assert photos.batches == []


@pytest.mark.parametrize("uid", [OLD_QUARANTINED, OLD_PENDING])
def test_upgrade_sends_only_the_new_album_of_a_combined_operation(tmp_path: Path, uid: str) -> None:
    cfg = _upgraded(tmp_path.resolve())
    photos = _Photos()
    # The extra album changes the combined hash, so the old row's fields must be compared too.
    assert _send(cfg, _plan(cfg, _full(uid, FOOD, TRIPS, "Immich/New")), photos, 3.0) == (1, 0)
    assert photos.sent == [(uid, "Immich/New")]


def test_upgrade_keeps_combined_rows_as_provenance(tmp_path: Path) -> None:
    cfg = _upgraded(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ids = {FOOD: "ID-Food", TRIPS: "ID-Trips"}
    assert ledger.bridge_written_albums() == {OLD_PENDING: ids}
    _send(cfg, _plan(cfg, _full(OLD_PENDING, FOOD, TRIPS, "Immich/New")), _Photos(), 3.0)
    written = ledger.bridge_written_albums()[OLD_PENDING]
    assert written == {**ids, "Immich/New": "ID-Immich/New"}

    seen = {
        OLD_PENDING: PhotoSnapshotItem(
            OLD_PENDING,
            "a.heic",
            "",
            albums=tuple(written),
            keywords=("immich:note",),
            favorite=True,
        )
    }
    added, _ = ledger.reconcile_snapshot_confirmation(seen, watermark=4.0, now_ts=4.0)
    assert added == 0
    assert {
        e.status for e in ledger.read_entries() if e.uuid == OLD_PENDING and e.watermark == 4
    } == {"confirmed_in_sqlite"}
    assert all(ledger.can_remove_album(OLD_PENDING, album) for album in written)


def test_upgrade_blocks_writes_of_a_combined_intent(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    ProvenanceLedger(cfg.state_dir).record_add_intents(
        [LedgerEntry(U1, "old-combined", "intent", 1.0, albums_added=(FOOD, TRIPS), watermark=1.0)]
    )
    photos = _Photos()
    assert _send(cfg, _plan(cfg, _full(U1)), photos) == (1, 0)
    assert photos.sent == [(U1, "fav"), (U1, "kw")]
