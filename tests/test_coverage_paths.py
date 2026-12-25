"""Additional branch coverage tests across CLI, spool watchdog, immich, launchd, and notify."""

from __future__ import annotations

import os
import plistlib
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.canary import (
    detect_system_photo_library,
    verify_photos_library_schema,
)
from cloudalbumsync.cli import _fetch_bridge_records, _run_bridge_phase, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import _run_credential_helper, resolve_immich_api_key
from cloudalbumsync.exceptions import (
    CanaryFailedError,
    ConfigError,
    CredentialError,
    ImmichApiError,
    MetadataBridgeError,
    SkipListAbortError,
    SpoolError,
    TransferError,
)
from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient, read_jsonl_queue
from cloudalbumsync.launchd import install_launchd_agents, uninstall_launchd_agents
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.lock import get_boot_time, get_proc_start, inspect_lock
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    SyncedAssetRecord,
    WritebackOperation,
)
from cloudalbumsync.notify import send_notification
from cloudalbumsync.photos_jxa import (
    compile_album_remove_helper,
    refresh_photos_snapshot,
    resolve_osxphotos_python,
)
from cloudalbumsync.reconciler import reconcile_operations, serialize_operations_payload
from cloudalbumsync.spool import (
    _adaptive_stall_timeout,
    _run_watched_attempt,
    default_network_probe,
    dir_size_bytes,
    run_spool_export,
)
from cloudalbumsync.sync_db import SyncStateStore
from cloudalbumsync.transfer import (
    LAST_BACKUP_STAMP,
    load_completed_export_records,
    maybe_backup_export_db,
    run_transfer,
    verify_remote_library_marker,
)

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"


def _make_cfg(root: Path, *, immich_mode: str = "disabled") -> AppConfig:
    state = root / "state"
    spool = root / "spool"
    state.mkdir(parents=True, exist_ok=True)
    spool.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(
            dir=spool,
            free_min_gb=0.0,
            stall_timeout_seconds=1,
            max_attempts=2,
        ),
        nas=NasConfig(
            host="nas.example.invalid",
            user="sync",
            remote_path="/volume1/photos/cas",
            min_free_backup_bytes=1,
            db_backup_retry_delay_seconds=0,
        ),
        immich=ImmichConfig(
            mode=immich_mode,
            url="https://immich.example.invalid",
            external_root="/ext",
            queue_path=state / "queue.jsonl",
        ),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
        secrets_file=root / "secrets.env",
    )


def _write_cfg_yaml(cfg: AppConfig, path: Path) -> Path:
    body = f"""
state_dir: "{cfg.state_dir}"
secrets_file: "{cfg.secrets_file}"
spool:
  dir: "{cfg.spool.dir}"
nas:
  host: "{cfg.nas.host}"
  user: "{cfg.nas.user}"
  remote_path: "{cfg.nas.remote_path}"
immich:
  mode: "{cfg.immich.mode}"
  url: "{cfg.immich.url}"
  external_root: "{cfg.immich.external_root}"
  queue_path: "{cfg.immich.queue_path}"
photos:
  library_path: "{cfg.photos.library_path}"
"""
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _make_photos_sqlite(lib: Path) -> None:
    db_dir = lib / "database"
    db_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_dir / "Photos.sqlite")
    conn.executescript(
        """
        CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT);
        CREATE TABLE ZADDITIONALASSETATTRIBUTES (Z_PK INTEGER PRIMARY KEY);
        CREATE TABLE Z_METADATA (Z_UUID TEXT);
        """
    )
    conn.execute("INSERT INTO Z_METADATA (Z_UUID) VALUES (?)", (LIB_UUID,))
    conn.commit()
    conn.close()


def test_spool_watched_attempt_ok_stall_and_cap(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg = _make_cfg(root)
    log_path = root / "export.log"

    ok, info = _run_watched_attempt(
        [sys.executable, "-c", f"print('{U1} size=100')"],
        log_path,
        config=cfg,
        deadline=1e12,
        poll_interval=0.01,
        network_probe=lambda: True,
    )
    assert ok == "ok" and info == ""
    assert dir_size_bytes(root) > 0
    assert _adaptive_stall_timeout("size=5000000000", cfg) == cfg.spool.large_video_stall_seconds
    assert _adaptive_stall_timeout("plain", cfg) == cfg.spool.stall_timeout_seconds

    stalled_cfg = AppConfig(
        state_dir=cfg.state_dir,
        spool=SpoolConfig(
            dir=cfg.spool.dir,
            stall_timeout_seconds=0,
            max_runtime_seconds=60,
        ),
        nas=cfg.nas,
        immich=cfg.immich,
        photos=cfg.photos,
    )
    outcome, reason = _run_watched_attempt(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        log_path,
        config=stalled_cfg,
        deadline=1e12,
        poll_interval=0.01,
        network_probe=lambda: False,
    )
    assert outcome == "stalled_offline" and "offline" in reason

    capped, _ = _run_watched_attempt(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        log_path,
        config=cfg,
        deadline=0.0,
        poll_interval=0.01,
        network_probe=lambda: True,
    )
    assert capped == "timeout_cap"

    fail_out, _ = _run_watched_attempt(
        [sys.executable, "-c", "raise SystemExit(2)"],
        log_path,
        config=cfg,
        deadline=1e12,
        poll_interval=0.01,
        network_probe=lambda: True,
    )
    assert fail_out == "failed"

    with patch("cloudalbumsync.spool.socket.create_connection", side_effect=OSError("no net")):
        assert default_network_probe() is False


def test_spool_run_capped_failed_and_exhausted(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch("cloudalbumsync.spool._run_watched_attempt", return_value=("timeout_cap", "cap")),
    ):
        assert run_spool_export(cfg, store).status == "capped_runtime"
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch("cloudalbumsync.spool._run_watched_attempt", return_value=("failed", "exit=2")),
        pytest.raises(SpoolError),
    ):
        run_spool_export(cfg, store)
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch("cloudalbumsync.spool._run_watched_attempt", return_value=("stalled_online", U1)),
    ):
        assert (
            run_spool_export(cfg, store, network_probe=lambda: True).status == "exhausted_attempts"
        )


def test_immich_export_db_index_and_errors(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    export_db = root / "export.db"
    spool = root / "spool"
    spool.mkdir()
    conn = sqlite3.connect(export_db)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.execute(
        "INSERT INTO export_data VALUES (?, ?)", (U1, str(spool / "2026/IMG_11111111.heic"))
    )
    conn.execute("INSERT INTO export_data VALUES (?, ?)", ("bad-uuid", "2026/skip.heic"))
    conn.commit()
    conn.close()

    idx = ExportDbPathIndex.from_export_db(export_db, spool)
    assert idx.resolve("/ext/2026/IMG_11111111.heic", "/ext") == U1
    assert idx.resolve("/ext/2026/renamed_11111111.heic", "/ext") == U1
    assert idx.resolve("/other/2026/IMG_11111111.heic", "/ext") is None

    queue = root / "queue.jsonl"
    queue.write_text(f'{{"uuid": "{U1}"}}\n', encoding="utf-8")
    assert len(read_jsonl_queue(queue)) == 1
    assert read_jsonl_queue(root / "none.jsonl") == []

    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    with (
        ImmichClient(
            "https://immich.example.invalid", "k", transport=httpx.MockTransport(err_handler)
        ) as client,
        pytest.raises(ImmichApiError),
    ):
        client.list_albums()

    def net_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with (
        patch("cloudalbumsync.immich.time.sleep", return_value=None),
        ImmichClient(
            "https://immich.example.invalid", "k", transport=httpx.MockTransport(net_handler)
        ) as client,
        pytest.raises(ImmichApiError),
    ):
        client.get_album("a1")


def test_transfer_extra_error_and_backup_branches(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path.resolve())
    store = SyncStateStore(cfg.state_dir)
    media = cfg.spool.dir / "2026" / "a.heic"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"img")
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    fail = subprocess.CompletedProcess(args=[], returncode=23, stdout="", stderr="err")
    missing = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")

    def rsync_fails(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("rsync"):
            return fail
        return missing if cmd[-1].startswith("cat ") else ok

    def rsync_never_runs(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        assert not cmd[0].endswith("rsync")
        return missing if cmd[-1].startswith("cat ") else ok

    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        pytest.raises(TransferError, match="rsync failed"),
    ):
        run_transfer(
            cfg,
            store,
            library_uuid=LIB_UUID,
            runner=rsync_fails,
        )

    assert (
        run_transfer(
            cfg,
            store,
            library_uuid=LIB_UUID,
            dry_run=True,
            runner=rsync_never_runs,
        ).status
        == "dry_run"
    )

    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
        ),
        pytest.raises(TransferError),
    ):
        verify_remote_library_marker(cfg, LIB_UUID, runner=MagicMock(return_value=fail))

    export_db = cfg.state_dir / "export.db"
    conn = sqlite3.connect(export_db)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT, export_info TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(SkipListAbortError):
        load_completed_export_records(export_db, cfg.spool.dir, set())

    conn = sqlite3.connect(export_db)
    conn.execute(
        "INSERT INTO export_data VALUES (?, ?, ?)",
        (U1, "2026/a.heic", "not-json"),
    )
    conn.commit()
    conn.close()
    (cfg.state_dir / LAST_BACKUP_STAMP).write_text("9999999999.0\n", encoding="utf-8")
    assert maybe_backup_export_db(cfg, LIB_UUID, now_ts=100.0) == "skipped_fresh"
    (cfg.state_dir / LAST_BACKUP_STAMP).unlink()
    with patch(
        "cloudalbumsync.transfer.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"
    ):
        assert (
            maybe_backup_export_db(
                cfg,
                LIB_UUID,
                runner=MagicMock(return_value=fail),
                sleeper=lambda _: None,
            )
            == "failed_retries"
        )


def test_credentials_notify_launchd_lock_canary_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    with pytest.raises(CredentialError):
        _run_credential_helper("")
    with pytest.raises(CredentialError):
        _run_credential_helper("'unterminated")
    monkeypatch.delenv("CLOUDALBUMSYNC_IMMICH_API_KEY", raising=False)
    assert resolve_immich_api_key(secrets_file=root / "missing.env", use_keyring=False) is None

    assert get_boot_time() != ""
    assert get_proc_start(os.getpid()) != ""
    assert get_proc_start(0) == ""
    corrupt_lock = root / "run.lock"
    corrupt_lock.mkdir()
    assert inspect_lock(root)["stale"] is True

    fake_ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    with (
        patch("cloudalbumsync.notify.sys.platform", "darwin"),
        patch("cloudalbumsync.notify.resolve_trusted_binary", return_value="/usr/bin/osascript"),
        patch("cloudalbumsync.notify.subprocess.run", return_value=fake_ok),
    ):
        assert send_notification("Hello", "World") is True

    agents = root / "agents"
    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", return_value=fake_ok),
    ):
        install_launchd_agents(root / "state", agents_dir=agents, load=True)

    def _launchctl(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        # `launchctl list <label>` failing means the agent is no longer loaded.
        rc = 1 if cmd[1] == "list" else 0
        return subprocess.CompletedProcess(args=cmd, returncode=rc, stdout="", stderr="")

    with (
        patch("cloudalbumsync.launchd.sys.platform", "darwin"),
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=_launchctl),
    ):
        assert uninstall_launchd_agents(agents_dir=agents)

    prefs = root / "Library/Preferences/com.apple.photolibraryd.plist"
    prefs.parent.mkdir(parents=True)
    prefs.write_bytes(plistlib.dumps({"PLSystemLibraryPath": "/tmp/Sys.photoslibrary"}))
    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch("cloudalbumsync.canary.Path.home", return_value=root),
    ):
        assert detect_system_photo_library() == Path("/tmp/Sys.photoslibrary")

    bad_lib = root / "Bad.photoslibrary"
    (bad_lib / "database").mkdir(parents=True)
    conn = sqlite3.connect(bad_lib / "database/Photos.sqlite")
    conn.execute("CREATE TABLE ONLY_ONE (x INT)")
    conn.commit()
    conn.close()
    with pytest.raises(CanaryFailedError, match=r"missing required tables:.*Z_METADATA"):
        verify_photos_library_schema(bad_lib)


def test_photos_jxa_reconciler_config_and_sync_db_extras(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg = _make_cfg(root)
    fake_ox = root / "osxphotos"
    fake_ox.write_text(f"#!{sys.executable}\n", encoding="utf-8")
    assert resolve_osxphotos_python(str(fake_ox)) == sys.executable

    def fake_swiftc(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-o") + 1]).write_text("bin", encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with (
        patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/swiftc"),
        patch("cloudalbumsync.photos_jxa.subprocess.run", side_effect=fake_swiftc),
    ):
        helper = compile_album_remove_helper(cfg.state_dir)
        assert helper.name.startswith("cas-album-remove-")
        # Second call hits cached binary.
        assert compile_album_remove_helper(cfg.state_dir) == helper

    with (
        patch(
            "cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/osxphotos"
        ),
        patch("cloudalbumsync.photos_jxa.resolve_osxphotos_python", return_value=sys.executable),
        pytest.raises(MetadataBridgeError),
    ):
        refresh_photos_snapshot(
            cfg,
            force=True,
            runner=MagicMock(
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="", stderr="err"
                )
            ),
        )

    assert "uuid" in serialize_operations_payload([WritebackOperation(uuid=U1, op_hash="h")])
    ledger = ProvenanceLedger(cfg.state_dir)
    ledger.append_entries(
        [
            LedgerEntry(
                uuid=U1,
                op_hash="h1",
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=("Immich/A",),
                album_ids={"Immich/A": "ID-A"},
            )
        ]
    )
    snap = {
        U1: PhotoSnapshotItem(
            uuid=U1,
            original_filename="a.heic",
            date="2026-12-23",
            albums=("Immich/A",),
            favorite=True,
        )
    }
    ops = reconcile_operations(
        [{"uuid": U1, "albums": [], "favorite": False}],
        ledger=ledger,
        snapshot=snap,
        conflict_policy="fill_empty_only",
    )
    assert ops[0].albums_to_remove == ("Immich/A",)
    assert ops[0].favorite is None

    store = SyncStateStore(cfg.state_dir)
    store.upsert_synced_assets([SyncedAssetRecord(U1, 1.0, "s", ("2026/a.heic",), 2.0)])
    assert store.summary()["synced_count"] == 1
    with pytest.raises(SkipListAbortError):
        store.compute_skip_uuids(min_floor=5)
    assert store.clear_problem_assets(clear_all=True) == 0

    bad_yaml = root / "bad.yaml"
    bad_yaml.write_text("- not-a-dict\n", encoding="utf-8")
    os.chmod(bad_yaml, 0o600)
    with pytest.raises(ConfigError):
        load_config(bad_yaml)


def test_cli_sync_bridge_doctor_and_mcp_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    cfg = _make_cfg(root, immich_mode="jsonl_queue")
    _make_photos_sqlite(cfg.photos.library_path)
    assert cfg.immich.queue_path is not None
    cfg.immich.queue_path.write_text(
        f'{{"uuid": "{U1}", "albums": ["Immich/Trips"]}}\n', encoding="utf-8"
    )
    cfg_path = _write_cfg_yaml(cfg, root / "config.yaml")

    assert _fetch_bridge_records(cfg)[0]
    with (
        patch("cloudalbumsync.cli.verify_system_photo_library", return_value=None),
        patch("cloudalbumsync.cli.check_photos_automation_tcc", return_value=None),
        patch("cloudalbumsync.cli.refresh_photos_snapshot", return_value=({}, True, True)),
    ):
        assert _run_bridge_phase(cfg, dry_run=True).status == "dry_run"

    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with patch("cloudalbumsync.mcp_server.load_config", return_value=cfg):
        assert mcp_server.get_spool_summary()["layer"] == "spool"
        assert mcp_server.get_problem_assets() == []
        assert mcp_server.get_recent_ledger_entries() == []
        assert "checks" in mcp_server.get_doctor_report()

    with (
        patch("cloudalbumsync.cli.check_osxphotos_cli", return_value="0.70.1"),
        patch(
            "cloudalbumsync.cli.run_spool_export",
            return_value=MagicMock(to_dict=lambda: {"status": "ok"}),
        ),
        patch(
            "cloudalbumsync.cli.run_transfer",
            return_value=MagicMock(to_dict=lambda: {"status": "ok"}),
        ),
        patch(
            "cloudalbumsync.cli._run_bridge_phase",
            return_value=MagicMock(to_dict=lambda: {"status": "ok"}),
        ),
    ):
        assert main(["--config", str(cfg_path), "sync", "--dry-run"]) == 0
        assert main(["--config", str(cfg_path), "export", "--dry-run"]) == 0
        assert main(["--config", str(cfg_path), "transfer", "--dry-run"]) == 0
        assert main(["--config", str(cfg_path), "bridge", "--dry-run"]) == 0
        assert main(["--config", str(cfg_path), "doctor", "--redact"]) == 0
        assert main(["--config", str(cfg_path), "problems", "retry", "--all"]) == 0
        capsys.readouterr()
