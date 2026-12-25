from __future__ import annotations

import ast
import contextlib
import io
import json
import subprocess
import sys
import types
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import MetadataBridgeError, TCCPermissionError
from cloudalbumsync.ledger import MISSING_STATE_FILE, ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.photos_jxa import (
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
