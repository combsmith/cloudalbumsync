"""Regression tests for round-3 PR #1 review hardening."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.credentials import _run_credential_helper
from cloudalbumsync.exceptions import CredentialError, UnsafePathError
from cloudalbumsync.launchd import _resolve_cas_binary
from cloudalbumsync.ledger import MISSING_STATE_FILE, ProvenanceLedger
from cloudalbumsync.lock import owner_identity_stale
from cloudalbumsync.mcp_server import _clean_payload, get_problem_assets, get_recent_ledger_entries
from cloudalbumsync.models import (
    AppConfig,
    FileStatStamp,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.sandbox import SANDBOX_LEDGER, SANDBOX_PROBLEMS
from cloudalbumsync.sync_db import SNAPSHOT_FILE_NAME, SyncStateStore, load_current_signatures
from cloudalbumsync.transfer import prune_verified_spool_files

U1 = "11111111-1111-4111-8111-111111111111"


def test_mcp_clean_payload_preserves_colliding_keys() -> None:
    cleaned = _clean_payload(
        {
            "Immich/a@example.invalid": "first",
            "Immich/b@example.invalid": "second",
        }
    )
    assert len(cleaned) == 2
    assert set(cleaned.values()) == {"first", "second"}
    assert "example.invalid" not in json.dumps(cleaned)


def test_sandbox_records_match_live_model_schemas() -> None:
    assert set(SANDBOX_PROBLEMS[0]) == {
        "uuid",
        "strikes",
        "first_failed_at",
        "next_retry_at",
        "quarantined",
        "last_error",
    }
    assert set(SANDBOX_LEDGER[0]) == {
        "uuid",
        "op_hash",
        "status",
        "timestamp",
        "albums_added",
        "album_ids",
        "keywords_added",
        "favorite",
        "watermark",
        "missed_cycles",
    }


def test_read_only_store_and_ledger_do_not_create_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    missing_state = root / "never-created"
    cfg = AppConfig(
        state_dir=missing_state,
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/x"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Lib.photoslibrary"),
    )
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with patch("cloudalbumsync.mcp_server.load_config", return_value=cfg):
        assert get_problem_assets() == []
        assert get_recent_ledger_entries(limit=5) == []
    assert not missing_state.exists()
    store = SyncStateStore(missing_state, read_only=True)
    assert store.synced_count() == 0
    assert store.list_synced() == {}
    assert store.active_problem_uuids() == []
    assert not missing_state.exists()


def test_ledger_recent_tail_mod_ts_roundtrip_and_missing_retry(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state")
    entries = [
        LedgerEntry(uuid=U1, op_hash=f"h{i}", status="confirmed_in_sqlite", timestamp=float(i))
        for i in range(5)
    ]
    ledger.append_entries(entries)
    tail = ledger.read_recent_entries(2)
    assert [e.op_hash for e in tail] == ["h3", "h4"]

    snap = {
        U1: PhotoSnapshotItem(
            uuid=U1,
            original_filename="a.heic",
            date="2026-01-01",
            albums=("Immich/Trips",),
            mod_ts=123.5,
        )
    }
    ledger.save_confirmed_snapshot(snap)
    loaded = ledger.load_confirmed_snapshot()
    assert loaded[U1].mod_ts == 123.5

    ledger.save_json_state(MISSING_STATE_FILE, {U1: "h-parked"})
    ledger.reconcile_snapshot_confirmation(snap, watermark=2.0, now_ts=10.0)
    assert ledger.load_json_state(MISSING_STATE_FILE, {}) == {}


def test_load_current_signatures_skips_malformed_mod_ts(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    (state / SNAPSHOT_FILE_NAME).write_text(
        json.dumps(
            {
                U1: {"original_filename": "bad.heic", "date": "2026-01-01", "mod_ts": "oops"},
                "22222222-2222-4222-8222-222222222222": {
                    "original_filename": "ok.heic",
                    "date": "2026-01-01",
                    "mod_ts": 42.0,
                },
            }
        ),
        encoding="utf-8",
    )
    sigs = load_current_signatures(state)
    assert U1 not in sigs
    assert sigs["22222222-2222-4222-8222-222222222222"][0] == 42.0


def test_unknown_boot_id_not_treated_as_reboot() -> None:
    with patch("cloudalbumsync.lock._pid_alive", return_value=True):
        stale, _ = owner_identity_stale({"pid": os.getpid(), "boot_time": "unknown"}, "b-now")
    assert stale is False


def test_credential_helper_symlink_loop_raises_credential_error(tmp_path: Path) -> None:
    loop_a = tmp_path.resolve() / "loop-a"
    loop_b = tmp_path.resolve() / "loop-b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)
    with pytest.raises(CredentialError, match="not usable"):
        _run_credential_helper(str(loop_a))


def test_writeback_operation_album_ids_immutable() -> None:
    raw = {"Immich/Trips": "ID-1"}
    op = WritebackOperation(
        uuid=U1, op_hash="h1", albums_to_remove=("Immich/Trips",), album_ids_to_remove=raw
    )
    raw["Immich/Trips"] = "MUTATED"
    assert op.album_ids_to_remove["Immich/Trips"] == "ID-1"
    with pytest.raises(TypeError):
        op.album_ids_to_remove["Immich/Other"] = "X"  # type: ignore[index]
    assert op.to_dict()["album_ids_to_remove"] == {"Immich/Trips": "ID-1"}


def test_launchd_resolve_cas_binary_uses_trusted_resolver() -> None:
    with patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/usr/local/bin/cas"):
        assert _resolve_cas_binary() == "/usr/local/bin/cas"
    with patch(
        "cloudalbumsync.launchd.resolve_trusted_binary", side_effect=UnsafePathError("untrusted")
    ):
        assert _resolve_cas_binary().endswith("python") or "python" in _resolve_cas_binary().lower()


def test_disabled_bridge_skips_photos_schema_canary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    spool_dir = root / "spool"
    missing_lib = root / "Missing.photoslibrary"
    cfg_path = root / "cfg.yaml"
    cfg_path.write_text(
        f'state_dir: "{state_dir}"\n'
        f'spool:\n  dir: "{spool_dir}"\n'
        'nas:\n  host: "nas.example.invalid"\n  user: "sync"\n  remote_path: "/volume1/p"\n'
        'immich:\n  mode: "disabled"\n'
        f'photos:\n  library_path: "{missing_lib}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)
    assert main(["--config", str(cfg_path), "bridge"]) == 0
    assert json.loads(capsys.readouterr().out)["bridge"]["status"] == "disabled"


def test_cli_notifies_on_bridge_error(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    spool_dir = root / "spool"
    missing_lib = root / "Missing.photoslibrary"
    cfg_path = root / "cfg.yaml"
    cfg_path.write_text(
        f'state_dir: "{state_dir}"\n'
        f'spool:\n  dir: "{spool_dir}"\n'
        'nas:\n  host: "nas.example.invalid"\n  user: "sync"\n  remote_path: "/volume1/p"\n'
        'immich:\n  mode: "immich_api"\n  url: "https://i.invalid"\n  external_root: "/ext"\n'
        f'photos:\n  library_path: "{missing_lib}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)
    with patch("cloudalbumsync.cli.send_notification") as notify_mock:
        assert main(["--config", str(cfg_path), "bridge"]) == 1
    notify_mock.assert_called_once()


def test_prune_refuses_swapped_parent_symlink(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    spool = root / "spool"
    outside = root / "outside"
    outside.mkdir()
    victim = outside / "keep.heic"
    victim.write_bytes(b"important")
    real_dir = spool / "2026"
    real_dir.mkdir(parents=True)
    target = real_dir / "keep.heic"
    target.write_bytes(b"important")
    st = os.lstat(target)
    manifest = {
        "2026/keep.heic": FileStatStamp("2026/keep.heic", st.st_ino, st.st_size, st.st_mtime_ns)
    }
    target.unlink()
    real_dir.rmdir()
    real_dir.symlink_to(outside)

    pruned, kept = prune_verified_spool_files(spool, manifest)
    assert pruned == 0
    assert kept == 1
    assert victim.exists()


def test_compile_helper_embeds_info_plist_on_darwin(tmp_path: Path) -> None:
    from cloudalbumsync.photos_jxa import compile_album_remove_helper

    def fake_run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        assert "__info_plist" in cmd
        Path(cmd[-1]).write_bytes(b"bin")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with (
        patch("cloudalbumsync.photos_jxa.sys.platform", "darwin"),
        patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/swiftc"),
        patch("cloudalbumsync.photos_jxa.subprocess.run", side_effect=fake_run),
    ):
        binary = compile_album_remove_helper(tmp_path.resolve() / "state")
    assert binary.is_file()


def test_ledger_removal_intent_lifecycle_and_snapshot_cleanup(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path.resolve() / "state", managed_album_prefixes=("Immich/",))
    pair = (U1, "Immich/Trips")
    ledger.record_bridge_removals([pair], status="completed", now_ts=10.0)
    ledger.record_bridge_removals([pair], status="intent", now_ts=11.0)
    assert ledger._load_bridge_removals()[pair]["status"] == "completed"
    ledger.clear_bridge_removal_intents([pair])
    assert ledger._load_bridge_removals()[pair]["status"] == "completed"

    pair2 = (U1, "Immich/Temp")
    ledger.record_bridge_removals([pair2], status="intent", now_ts=12.0)
    ledger.clear_bridge_removal_intents([pair2])
    assert pair2 not in ledger._load_bridge_removals()

    snap = {U1: PhotoSnapshotItem(uuid=U1, original_filename="a.heic", date="2026-01-01")}
    ledger.reconcile_snapshot_confirmation(snap, watermark=20.0, now_ts=20.0)
    assert pair not in ledger._load_bridge_removals()

    ledger.save_json_state("confirmed_snapshot.json", {U1: {"mod_ts": "bad"}})
    assert ledger.load_confirmed_snapshot()[U1].mod_ts == 0.0


def test_photokit_removal_error_paths_clear_intents(tmp_path: Path) -> None:
    from cloudalbumsync.exceptions import MetadataBridgeError
    from cloudalbumsync.photos_jxa import run_photokit_removals

    root = tmp_path.resolve()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/p"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Lib.photoslibrary"),
    )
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
    helper = root / "fake-helper"
    helper.write_text("", encoding="utf-8")

    pair = (U1, "Immich/Trips")
    for proc, kept in (
        (subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="bad"), set()),
        # Exit 0 with unreadable output: a removal may have been committed.
        (subprocess.CompletedProcess(args=[], returncode=0, stdout="{bad", stderr=""), {pair}),
        (subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr=""), {pair}),
    ):
        with pytest.raises(MetadataBridgeError):
            run_photokit_removals(
                ops,
                config=cfg,
                ledger=ledger,
                runner=lambda *_, p=proc, **__: p,
                helper_path=helper,
            )
        assert set(ledger._load_bridge_removals()) == kept

    legacy_ok = subprocess.CompletedProcess(
        args=[], returncode=0, stdout='{"removed_count": 1}', stderr=""
    )
    assert (
        run_photokit_removals(
            ops,
            config=cfg,
            ledger=ledger,
            runner=lambda *_, **__: legacy_ok,
            helper_path=helper,
        )
        == 1
    )
    assert ledger._load_bridge_removals()[(U1, "Immich/Trips")]["status"] == "completed"


def test_bound_signature_and_spool_preserve_existing_entry(tmp_path: Path) -> None:
    import sqlite3

    from cloudalbumsync.spool import record_export_signatures
    from cloudalbumsync.transfer import _resolve_bound_signature, capture_spool_manifest

    root = tmp_path.resolve()
    state = root / "state"
    spool = root / "spool"
    state.mkdir()
    spool.mkdir()
    media = spool / "a.heic"
    media.write_bytes(b"v1")
    db = state / "export.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.execute("INSERT INTO export_data VALUES (?, ?)", (U1, str(media)))
    conn.commit()
    conn.close()

    saved = record_export_signatures(
        state, spool, pre_manifest={}, pre_signatures={U1: (10.0, "s1")}
    )
    pre = capture_spool_manifest(spool)
    # Re-running with newer snapshot must preserve the older signature for an unchanged file.
    kept = record_export_signatures(
        state, spool, pre_manifest=pre, pre_signatures={U1: (99.0, "s2")}
    )
    assert kept["a.heic"]["apple_mod_ts"] == 10.0
    assert _resolve_bound_signature(U1, {"a.heic"}, pre_manifest=pre, export_signatures=saved) == (
        10.0,
        "s1",
    )
    # Wrong UUID or missing entry fails closed to unbound (-1.0, "").
    assert _resolve_bound_signature(
        "22222222-2222-4222-8222-222222222222",
        {"a.heic"},
        pre_manifest=pre,
        export_signatures=saved,
    ) == (-1.0, "")
    assert _resolve_bound_signature(
        U1, {"missing.heic"}, pre_manifest=pre, export_signatures=saved
    ) == (
        -1.0,
        "",
    )
