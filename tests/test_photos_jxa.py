from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.exceptions import TCCPermissionError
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
    runner = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr="")
    )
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
    runner = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"removed_count": 1}', stderr=""
        )
    )
    removed = run_photokit_removals(
        ops, config=cfg, ledger=ledger, runner=runner, helper_path=helper
    )
    assert removed == 1


def test_refresh_photos_snapshot_tracks_sha_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    payload = json.dumps(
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
    runner = MagicMock(
        return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout=payload, stderr="")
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
    assert U1 in snap1 and ref1 is True and chg1 is True
    assert U1 in snap2 and ref2 is False and chg2 is False
