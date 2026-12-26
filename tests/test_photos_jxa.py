from __future__ import annotations

import ast
import contextlib
import io
import json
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
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.photos_jxa import (
    JXA_APPLY_SCRIPT,
    SNAPSHOT_PY_SNIPPET,
    apply_jxa_batches,
    refresh_photos_snapshot,
    run_photokit_removals,
)

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"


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
        rows = [{"uuid": U1, "status": "ok"}, {"uuid": U2, "status": "missing"}]
        return subprocess.CompletedProcess(cmd, 0, json.dumps(rows), "")

    assert _apply(cfg, [TWO_ALBUMS, NOTE], MagicMock(side_effect=_runner), 7.0) == (1, 1)
    assert [(i["uuid"], i["op_hash"], i["watermark"]) for i in seen] == [
        (U1, "h1", 7.0),
        (U2, "h2", 7.0),
    ]
    assert seen[0]["albums_added"] == [FOOD, TRIPS]
    assert seen[1]["keywords_added"] == ["immich:note"]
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
    assert _intent_keys(cfg) == {(U1, "h1")}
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
    out = json.dumps([{"uuid": U1, "status": "ok"}])
    assert _apply(cfg, [TWO_ALBUMS, NOTE], _proc(out)) == (1, 0)
    assert _intent_keys(cfg) == {(U2, "h2")}


def test_jxa_partial_album_add_is_removable_after_next_snapshot(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    rows = [
        {"uuid": U1, "status": "error", "error": "album B failed", "album_ids": {TRIPS: "ID-1"}},
        {"uuid": U2, "status": "ok"},
    ]
    with pytest.raises(MetadataBridgeError, match="album B failed"):
        _apply(cfg, [TWO_ALBUMS, NOTE], _proc(json.dumps(rows)))
    assert _intent_keys(cfg) == {(U1, "h1")}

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
    out = json.dumps([{"uuid": U1, "status": "ok"}])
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
    def __init__(self, title: str, folder_names: list[str]) -> None:
        self.title = title
        self.folder_names = folder_names


class _StubPhoto:
    def __init__(self, uuid: str, album_info: list[_StubAlbumInfo]) -> None:
        self.uuid = uuid.lower()
        self.original_filename = "a.heic"
        self.date = datetime(2026, 12, 23, tzinfo=UTC)
        self.date_modified = None
        self.album_info = album_info
        self.albums = [a.title for a in album_info]
        self.keywords = ["immich:trip"]
        self.favorite = True


def _run_snapshot_snippet(
    monkeypatch: pytest.MonkeyPatch, photos: list[_StubPhoto]
) -> dict[str, dict[str, object]]:
    stub = types.ModuleType("osxphotos")
    seen: dict[str, str] = {}

    class PhotosDB:
        def __init__(self, dbfile: str) -> None:
            seen["dbfile"] = dbfile

        def photos(self) -> list[_StubPhoto]:
            return photos

    stub.PhotosDB = PhotosDB  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "osxphotos", stub)
    monkeypatch.setattr(sys, "argv", ["-c", "/tmp/Library.photoslibrary"])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(SNAPSHOT_PY_SNIPPET, "<snapshot>", "exec"), {"__name__": "__main__"})
    assert seen["dbfile"] == "/tmp/Library.photoslibrary"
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


def test_snapshot_snippet_tolerates_missing_album_info(monkeypatch: pytest.MonkeyPatch) -> None:
    photo = _StubPhoto(U1, [])
    photo.albums = ["Immich/Trips"]
    photo.album_info = None  # type: ignore[assignment]
    items = _run_snapshot_snippet(monkeypatch, [photo])
    assert items[U1]["albums"] == ["Immich/Trips"]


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
