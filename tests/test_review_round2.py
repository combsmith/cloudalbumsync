"""Regression tests for the second round of PR review fixes."""

from __future__ import annotations

import fcntl
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync import lock as lock_mod
from cloudalbumsync.config import _paths_overlap
from cloudalbumsync.exceptions import LockHeldError, UnsafePathError
from cloudalbumsync.launchd import _launchctl_ok, _unload_agent
from cloudalbumsync.reconciler import _as_bool


def _proc(rc: int, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr="")


def test_as_bool_rejects_truthy_strings() -> None:
    assert _as_bool(True) is True
    assert _as_bool("false") is False
    assert _as_bool(" TRUE ") is True
    assert _as_bool("yes") is None
    assert _as_bool(1) is None
    assert _as_bool(None) is None


def test_paths_overlap_folds_case_and_unicode() -> None:
    assert _paths_overlap(
        Path("/vol/data/Photos.photoslibrary/x"), Path("/VOL/Data/photos.PHOTOSlibrary")
    )
    assert _paths_overlap(Path("/a/caf\u00e9"), Path("/a/cafe\u0301/spool"))
    assert not _paths_overlap(Path("/a/spool"), Path("/a/library"))


def test_boot_time_uses_usr_sbin_sysctl_on_darwin() -> None:
    with (
        patch("cloudalbumsync.lock.sys.platform", "darwin"),
        patch("cloudalbumsync.lock.resolve_trusted_binary", return_value="/usr/sbin/sysctl") as r,
        patch("cloudalbumsync.lock.subprocess.run", return_value=_proc(0, "{ sec = 1 }\n")),
    ):
        assert lock_mod.get_boot_time() == "{ sec = 1 }"
    assert r.call_args.kwargs["extra_dirs"] == ["/usr/sbin"]


def test_boot_time_falls_back_when_sysctl_fails() -> None:
    with (
        patch("cloudalbumsync.lock.sys.platform", "darwin"),
        patch("cloudalbumsync.lock.resolve_trusted_binary", side_effect=UnsafePathError("x")),
    ):
        assert lock_mod.get_boot_time() != ""


def test_proc_start_and_pid_helpers() -> None:
    assert lock_mod.get_proc_start(0) == ""
    with (
        patch("cloudalbumsync.lock.resolve_trusted_binary", return_value="/bin/ps"),
        patch("cloudalbumsync.lock.subprocess.run", return_value=_proc(0, " Mon \n")),
    ):
        assert lock_mod.get_proc_start(5) == "Mon"
    with patch("cloudalbumsync.lock.resolve_trusted_binary", side_effect=OSError):
        assert lock_mod.get_proc_start(5) == ""
    assert lock_mod._pid_alive(0) is False
    assert lock_mod._pid_alive(os.getpid()) is True


def test_owner_identity_stale_invalid_pid() -> None:
    stale, reason = lock_mod.owner_identity_stale({"pid": "abc"}, "b")
    assert stale and "invalid pid" in reason


def test_guard_busy_raises_lock_held(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    holder = lock_mod.RunLock(state)
    state.mkdir(exist_ok=True)
    fd = os.open(state / lock_mod.GUARD_FILE_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with (
            patch.object(lock_mod, "GUARD_WAIT_SECONDS", 0.1),
            pytest.raises(LockHeldError, match="guard busy"),
        ):
            holder.acquire()
    finally:
        os.close(fd)


def test_release_skips_foreign_owner_and_replaced_dir(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    lock = lock_mod.RunLock(state)
    lock.acquire()
    lock._inode = (0, 0)
    lock.release()  # replaced directory: must not delete it
    assert (state / lock_mod.LOCK_DIR_NAME).exists()

    other = lock_mod.RunLock(tmp_path.resolve() / "s2")
    other.acquire()
    owner = other.lock_path / lock_mod.OWNER_FILE
    owner.write_text("not json", encoding="utf-8")
    other.release()
    assert other.lock_path.exists()

    third = lock_mod.RunLock(tmp_path.resolve() / "s3")
    third.acquire()
    (third.lock_path / lock_mod.OWNER_FILE).write_text('{"pid": "x"}', encoding="utf-8")
    third.release()
    assert third.lock_path.exists()


def test_inspect_lock_invalid_pid_and_unreadable(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    d = state / lock_mod.LOCK_DIR_NAME
    d.mkdir()
    assert lock_mod.inspect_lock(state)["stale"] is True
    (d / lock_mod.OWNER_FILE).write_text('{"pid": "zzz"}', encoding="utf-8")
    assert lock_mod.inspect_lock(state)["stale"] is True


def test_launchctl_helpers() -> None:
    with patch("cloudalbumsync.launchd.subprocess.run", side_effect=OSError):
        assert _launchctl_ok("/bin/launchctl", "list", "x") is False
    with patch("cloudalbumsync.launchd.resolve_trusted_binary", side_effect=UnsafePathError("n")):
        assert _unload_agent("lbl", Path("/x.plist")) is False
    calls: list[list[str]] = []

    def run(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _proc(1 if cmd[1] in ("unload", "list") else 0)

    with (
        patch("cloudalbumsync.launchd.resolve_trusted_binary", return_value="/bin/launchctl"),
        patch("cloudalbumsync.launchd.subprocess.run", side_effect=run),
    ):
        assert _unload_agent("lbl", Path("/x.plist")) is True
    assert [c[1] for c in calls] == ["unload", "remove", "list"]


def test_iter_external_assets_pages_until_no_token() -> None:
    from unittest.mock import MagicMock, call

    from cloudalbumsync.cli import _iter_external_assets
    from cloudalbumsync.immich import AssetPage
    from cloudalbumsync.models import ImmichConfig

    client = MagicMock()
    settings = ImmichConfig(external_root="/ext", page_size=100)
    full = [{"id": str(i)} for i in range(settings.page_size)]
    client.search_external_assets.side_effect = [
        AssetPage(full, "next"),
        AssetPage([{"id": "last"}], None),
    ]
    assert len(list(_iter_external_assets(client, settings))) == settings.page_size + 1
    assert client.search_external_assets.call_args_list == [
        call(external_root="/ext", token=None, size=100),
        call(external_root="/ext", token="next", size=100),
    ]


def test_snapshot_watermark_tracks_snapshot_file(tmp_path: Path) -> None:
    from cloudalbumsync.photos_jxa import SNAPSHOT_FILE, snapshot_watermark

    assert snapshot_watermark(tmp_path) == 0.0
    (tmp_path / SNAPSHOT_FILE).write_text("{}", encoding="utf-8")
    os.utime(tmp_path / SNAPSHOT_FILE, (1234.0, 1234.0))
    assert snapshot_watermark(tmp_path) == 1234.0


def test_bridge_initiated_removal_is_not_recorded_as_user_tombstone(tmp_path: Path) -> None:
    from cloudalbumsync.ledger import ProvenanceLedger
    from cloudalbumsync.models import PhotoSnapshotItem

    u1 = "11111111-1111-4111-8111-111111111111"
    u2 = "22222222-2222-4222-8222-222222222222"
    ledger = ProvenanceLedger(tmp_path.resolve(), managed_album_prefixes=("Immich/",))
    before = {
        u: PhotoSnapshotItem(uuid=u, original_filename="a", date="d", albums=("Immich/Trips",))
        for u in (u1, u2)
    }
    after = {u: PhotoSnapshotItem(uuid=u, original_filename="a", date="d") for u in (u1, u2)}
    ledger.reconcile_snapshot_confirmation(before, watermark=1.0)
    ledger.record_bridge_removals([(u1, "Immich/Trips")], now_ts=10.0)
    added, _ = ledger.reconcile_snapshot_confirmation(after, watermark=2.0, now_ts=11.0)
    assert added == 1  # only u2 (a genuine user deletion) is tombstoned
    assert ledger.load_tombstones() == {(u2, "album", "Immich/Trips")}
    # The marker was consumed by the transition, while unobserved markers persist across downtime.
    assert ledger._load_bridge_removals() == {}
    ledger.record_bridge_removals([(u1, "Immich/Trips")], now_ts=0.0)
    assert (u1, "Immich/Trips") in ledger._load_bridge_removals()
    assert ledger._load_bridge_removals()[(u1, "Immich/Trips")]["status"] == "completed"


def test_manifest_excludes_exactly_what_rsync_excludes(tmp_path: Path) -> None:
    from cloudalbumsync.transfer import RSYNC_EXCLUDES, capture_spool_manifest

    spool = tmp_path.resolve()
    skipped = [
        ".DS_Store",
        "._a.heic",
        ".osxphotos_export.db",
        ".osxphotos_export.db-wal",
        ".x.tmp",
    ]
    kept = ["a.heic", "b.tmp"]
    for name in [*skipped, *kept]:
        (spool / name).write_bytes(b"x")
    assert set(capture_spool_manifest(spool)) == set(kept)
    assert "--exclude=.osxphotos_export.db*" in RSYNC_EXCLUDES
