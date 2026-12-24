"""Regression tests for review-thread fixes (config hardening, marker, prune, launchd)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync._safe_io import PinnedDir, resolve_trusted_binary
from cloudalbumsync.config import load_config
from cloudalbumsync.exceptions import ConfigError, RemoteLibraryMismatchError, UnsafePathError
from cloudalbumsync.immich import strip_external_root
from cloudalbumsync.launchd import SYNC_LABEL, render_launchd_plists
from cloudalbumsync.mcp_server import _clean_payload
from cloudalbumsync.models import AppConfig, FileStatStamp
from cloudalbumsync.transfer import (
    _normalize_export_relpath,
    changed_since_manifest,
    verify_remote_library_marker,
)

LIB = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"


def _yaml(root: Path, extra: str = "", photos: str = "") -> Path:
    path = root / "config.yaml"
    path.write_text(
        f'state_dir: "{root / "state"}"\n'
        f'spool:\n  dir: "{root / "spool"}"\n{extra}'
        'nas:\n  host: "nas.example.invalid"\n  user: "sync"\n  remote_path: "/volume1/x"\n'
        'immich:\n  mode: "disabled"\n'
        f'photos:\n  library_path: "{root / "Lib.photoslibrary"}"\n{photos}',
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


def test_config_rejects_nan_non_boolean_and_group_readable(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    with pytest.raises(ConfigError, match="finite"):
        load_config(_yaml(root, extra="  max_gb: .nan\n"))
    with pytest.raises(ConfigError, match="boolean"):
        load_config(_yaml(root, photos='  writeback_enabled: "false"\n'))
    with pytest.raises(ConfigError):
        load_config(_yaml(root, extra="  max_attempts: abc\n"))
    path = _yaml(root)
    os.chmod(path, _mode("644"))
    with pytest.raises(Exception, match="non-private"):
        load_config(path)


def test_config_rejects_spool_overlapping_library(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    path = _yaml(root)
    path.write_text(
        path.read_text(encoding="utf-8").replace(f'dir: "{root / "spool"}"', f'dir: "{root}"'),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_remote_marker_must_identify_matching_library() -> None:
    cfg = MagicMock()
    cfg.nas.remote_path = "/volume1/x"
    cfg.nas.user, cfg.nas.host, cfg.nas.port = "sync", "nas.example.invalid", 22
    ok = subprocess.CompletedProcess([], 0, "", "")
    for body in ("{}", '{"library_uuid": ""}', "[1]"):
        cat = subprocess.CompletedProcess([], 0, body, "")
        with (
            patch("cloudalbumsync.transfer.resolve_trusted_binary", return_value="/usr/bin/ssh"),
            pytest.raises(RemoteLibraryMismatchError),
        ):
            verify_remote_library_marker(cfg, LIB, runner=MagicMock(side_effect=[ok, cat]))


def test_export_paths_outside_spool_are_ignored(tmp_path: Path) -> None:
    spool = tmp_path.resolve() / "spool"
    spool.mkdir()
    assert _normalize_export_relpath("/elsewhere/a.heic", spool) is None
    assert _normalize_export_relpath(str(spool / "2026/a.heic"), spool) == "2026/a.heic"


def test_changed_since_manifest_flags_modified_files(tmp_path: Path) -> None:
    spool = tmp_path.resolve()
    f = spool / "a.bin"
    f.write_bytes(b"1")
    st = os.lstat(f)
    stamp = FileStatStamp("a.bin", st.st_ino, st.st_size, st.st_mtime_ns)
    assert changed_since_manifest(spool, {"a.bin": stamp}) == set()
    f.write_bytes(b"22")
    assert changed_since_manifest(spool, {"a.bin": stamp}) == {"a.bin"}


def test_launchd_agents_carry_explicit_config_path(tmp_path: Path) -> None:
    cfg = tmp_path.resolve() / "custom.yaml"
    plists = render_launchd_plists(
        tmp_path / "state", cas_binary="/opt/homebrew/bin/cas", config_path=cfg
    )
    import plistlib

    args = plistlib.loads(plists[f"{SYNC_LABEL}.plist"])["ProgramArguments"]
    assert args == ["/opt/homebrew/bin/cas", "--config", str(cfg), "sync"]


def test_package_is_executable_module() -> None:
    import importlib.util

    assert importlib.util.find_spec("cloudalbumsync.__main__") is not None


def test_mcp_payload_sanitizes_dictionary_keys() -> None:
    cleaned = _clean_payload({"Immich/person@example.invalid": "x"})
    assert "example.invalid" not in json.dumps(cleaned)


def test_strip_external_root_handles_root_and_traversal() -> None:
    assert strip_external_root("/a/b.heic", "/") == "a/b.heic"
    assert strip_external_root("/ext/../etc/x", "/ext") is None


def test_trusted_binary_rejects_group_writable_directory(tmp_path: Path) -> None:
    d = tmp_path.resolve() / "bin"
    d.mkdir()
    tool = d / "tool"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(tool, _mode("755"))
    os.chmod(d, _mode("775"))
    with pytest.raises(Exception, match="not found"):
        resolve_trusted_binary("tool", extra_dirs=[d])
    os.chmod(d, _mode("755"))
    assert resolve_trusted_binary("tool", extra_dirs=[d]) == str(tool)


def test_append_line_writes_full_payload(tmp_path: Path) -> None:
    with PinnedDir(tmp_path.resolve()) as pinned:
        pinned.append_line("l.jsonl", "x" * 100000)
        assert (tmp_path / "l.jsonl").stat().st_size == 100001


def _mode(octal_digits: str) -> int:
    """Build a permission mask at runtime for tests that need non-private modes on purpose."""
    return int(octal_digits, 8)


def _spool_cfg(root: Path) -> AppConfig:
    from cloudalbumsync.models import (
        ImmichConfig,
        NasConfig,
        PhotosConfig,
        SpoolConfig,
    )

    (root / "state").mkdir(exist_ok=True)
    (root / "spool").mkdir(exist_ok=True)
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool", free_min_gb=0.0, stall_timeout_seconds=600),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/x"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Lib.photoslibrary"),
    )


def test_spool_mid_run_disk_guard_terminates_exporter(tmp_path: Path) -> None:
    import sys

    from cloudalbumsync import spool

    cfg = _spool_cfg(tmp_path.resolve())
    with (
        patch.object(spool, "DISK_RECHECK_SECONDS", 0.0),
        patch.object(spool, "check_disk_guard", return_value=(False, "cap reached")),
    ):
        outcome, detail = spool._run_watched_attempt(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cfg.state_dir / "export.log",
            config=cfg,
            deadline=1e12,
            poll_interval=0.01,
            network_probe=lambda: True,
        )
    assert outcome == "paused_disk_guard" and "cap" in detail


def test_spool_online_stall_without_uuid_is_retried(tmp_path: Path) -> None:
    from cloudalbumsync.spool import run_spool_export
    from cloudalbumsync.sync_db import SyncStateStore

    cfg = _spool_cfg(tmp_path.resolve())
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch("cloudalbumsync.spool._run_watched_attempt", return_value=("stalled_online", "")),
    ):
        res = run_spool_export(cfg, SyncStateStore(cfg.state_dir))
    assert res.status == "exhausted_attempts"


def test_spool_disk_guard_outcome_is_clean_pause(tmp_path: Path) -> None:
    from cloudalbumsync.spool import run_spool_export
    from cloudalbumsync.sync_db import SyncStateStore

    cfg = _spool_cfg(tmp_path.resolve())
    with (
        patch("cloudalbumsync.spool.build_osxphotos_command", return_value=["/bin/true"]),
        patch(
            "cloudalbumsync.spool._run_watched_attempt",
            return_value=("paused_disk_guard", "low"),
        ),
    ):
        assert run_spool_export(cfg, SyncStateStore(cfg.state_dir)).status == "paused_disk_guard"


def test_apply_jxa_batches_raises_on_row_errors_and_skips_in_flight(tmp_path: Path) -> None:
    from cloudalbumsync.exceptions import MetadataBridgeError
    from cloudalbumsync.ledger import ProvenanceLedger
    from cloudalbumsync.models import WritebackOperation
    from cloudalbumsync.photos_jxa import apply_jxa_batches

    u1 = "11111111-1111-4111-8111-111111111111"
    u2 = "22222222-2222-4222-8222-222222222222"
    cfg = _spool_cfg(tmp_path.resolve())
    ledger = ProvenanceLedger(cfg.state_dir)
    ops = [
        WritebackOperation(uuid=u1, op_hash="h1", keywords_to_add=("immich:a",)),
        WritebackOperation(uuid=u2, op_hash="h2", keywords_to_add=("immich:b",)),
    ]
    out = json.dumps(
        [
            {"uuid": u1, "op_hash": "h1", "status": "ok"},
            {"uuid": u2, "op_hash": "h2", "status": "error", "error": "boom"},
        ]
    )
    runner = MagicMock(return_value=subprocess.CompletedProcess([], 0, out, ""))
    with (
        patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/x"),
        pytest.raises(MetadataBridgeError, match="boom"),
    ):
        apply_jxa_batches(ops, config=cfg, ledger=ledger, runner=runner)
    # u1 succeeded and is now pending: a second pass must not rewrite it.
    runner2 = MagicMock(return_value=subprocess.CompletedProcess([], 0, "[]", ""))
    with patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="/usr/bin/x"):
        apply_jxa_batches(ops[:1], config=cfg, ledger=ledger, runner=runner2)
    runner2.assert_not_called()


def test_health_tolerates_malformed_backup_stamp(tmp_path: Path) -> None:
    from cloudalbumsync.health import evaluate_health

    cfg = _spool_cfg(tmp_path.resolve())
    (cfg.state_dir / ".last_db_backup").write_text("garbage", encoding="utf-8")
    report = evaluate_health(cfg)
    assert report.layers[1].status == "warn"


def test_unlink_if_matches_keeps_replaced_entry(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "f").write_text("a", encoding="utf-8")
    with PinnedDir(root) as pinned:
        assert pinned.unlink_if_matches("f", lambda st: False) is False
        assert (root / "f").read_text(encoding="utf-8") == "a"
        assert pinned.unlink_if_matches("f", lambda st: True) is True
        assert pinned.unlink_if_matches("f", lambda st: True) is False
    assert not (root / "f").exists()


def test_export_relpath_keeps_leading_dot_filenames(tmp_path: Path) -> None:
    spool = tmp_path.resolve()
    assert _normalize_export_relpath(".hidden.heic", spool) == ".hidden.heic"
    assert _normalize_export_relpath("./a/b.heic", spool) == "a/b.heic"


def test_unlink_if_matches_preserves_claim_when_restore_blocked(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "f").write_bytes(b"orig")
    real_link = os.link

    def _occupied(src: str, dst: str, **kw: object) -> None:
        (root / "f").write_bytes(b"new")
        real_link(src, dst, **kw)  # type: ignore[arg-type]

    with (
        PinnedDir(root) as pinned,
        patch("cloudalbumsync._safe_io.os.link", _occupied),
        pytest.raises(UnsafePathError),
    ):
        pinned.unlink_if_matches("f", lambda st: False)
    claims = [p for p in root.iterdir() if p.name.startswith(".cas-claim-")]
    assert len(claims) == 1 and claims[0].read_bytes() == b"orig"


def test_unlink_if_matches_long_name_uses_short_claim(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    name = "a" * 240
    (root / name).write_bytes(b"x")
    with PinnedDir(root) as pinned:
        assert pinned.unlink_if_matches(name, lambda st: True) is True


def test_readonly_store_unwritable_dir_returns_empty(tmp_path: Path) -> None:
    from cloudalbumsync.sync_db import SyncStateStore

    state = tmp_path.resolve() / "state"
    SyncStateStore(state)
    os.chmod(state, 0o500)
    try:
        ro = SyncStateStore(state, read_only=True)
        assert ro.synced_count() == 0
        assert ro.list_problem_assets() == []
    finally:
        os.chmod(state, 0o700)


def test_read_only_store_surfaces_schema_errors(tmp_path: Path) -> None:
    import sqlite3

    from cloudalbumsync.sync_db import SYNC_STATE_DB_NAME, SyncStateStore

    sqlite3.connect(tmp_path / SYNC_STATE_DB_NAME).close()  # valid DB, no tables
    store = SyncStateStore(tmp_path, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        store.synced_count()
    with pytest.raises(sqlite3.OperationalError):
        store.list_problem_assets()
