"""Targeted branch coverage tests pushing branch+line coverage above 90%."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync._safe_io import PinnedDir, _check_name, resolve_trusted_binary
from cloudalbumsync.canary import check_osxphotos_cli, check_photos_automation_tcc
from cloudalbumsync.cli import _fetch_bridge_records, _run_bridge_phase, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import (
    _read_keyring,
    _read_macos_keychain,
    _read_secrets_file,
    _run_credential_helper,
)
from cloudalbumsync.exceptions import (
    CanaryFailedError,
    CloudAlbumSyncError,
    ConfigError,
    CredentialError,
    MetadataBridgeError,
    UnsafePathError,
)
from cloudalbumsync.immich import AssetPage
from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.notify import send_notification
from cloudalbumsync.photos_jxa import (
    _load_snapshot_file,
    _process_jxa_results,
    resolve_osxphotos_python,
)
from cloudalbumsync.spool import build_osxphotos_command, dir_size_bytes
from cloudalbumsync.sync_db import PROBLEM_UUIDS_FILE, SKIP_UUIDS_FILE, SyncStateStore

U1 = "11111111-1111-4111-8111-111111111111"


def _cfg(root: Path, *, mode: str = "immich_api") -> AppConfig:
    state = root / "state"
    spool = root / "spool"
    state.mkdir(parents=True, exist_ok=True)
    spool.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool, free_min_gb=0.0, max_gb=0.00001),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(
            mode=mode,
            url="https://immich.example.invalid",
            external_root="/ext",
        ),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def test_safe_io_extra_branches(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    with pytest.raises(UnsafePathError):
        _check_name("")
    with PinnedDir(root) as pinned:
        sub = pinned.subdir("dir1", create=True)
        sub.close()
        pinned.rmdir("dir1")
        with pytest.raises(FileNotFoundError):
            pinned.unlink("nope.txt", missing_ok=False)
        with pytest.raises(FileNotFoundError):
            pinned.subdir("missing", create=False)
    bdir = root / "b"
    bdir.mkdir(mode=0o700)
    real = bdir / "real-bin"
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(real, 0o700)
    link = bdir / "link-bin"
    link.symlink_to(real)
    assert resolve_trusted_binary("link-bin", extra_dirs=(bdir,)) == str(link)
    assert resolve_trusted_binary("real-bin", extra_dirs=("relative/dir", bdir)) == str(real)


def test_credentials_edge_branches(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    sec = root / "s.env"
    sec.write_text("OTHER=1\n", encoding="utf-8")
    os.chmod(sec, 0o600)
    assert _read_secrets_file(sec) is None

    hdir = root / "hb"
    hdir.mkdir(mode=0o700)
    h = hdir / "fail"
    h.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    os.chmod(h, 0o700)
    with pytest.raises(CredentialError, match="exited 1"):
        _run_credential_helper(str(h))
    h_empty = hdir / "empty"
    h_empty.write_text("#!/bin/sh\necho ''\n", encoding="utf-8")
    os.chmod(h_empty, 0o700)
    with pytest.raises(CredentialError, match="empty secret"):
        _run_credential_helper(str(h_empty))
    with (
        patch(
            "cloudalbumsync.credentials.subprocess.run",
            side_effect=subprocess.TimeoutExpired("h", 1),
        ),
        pytest.raises(CredentialError, match="timed out"),
    ):
        _run_credential_helper(str(h))

    fake_kr = MagicMock()
    fake_kr.get_password.return_value = "secret-val"
    with patch("cloudalbumsync.credentials._keyring", fake_kr):
        assert _read_keyring("svc", "acct") == "secret-val"
    fake_kr.get_password.side_effect = RuntimeError("locked")
    with patch("cloudalbumsync.credentials._keyring", fake_kr):
        assert _read_keyring("svc", "acct") is None

    ok_kc = subprocess.CompletedProcess(args=[], returncode=0, stdout="kc-val\n", stderr="")
    with (
        patch("cloudalbumsync.credentials.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.credentials.resolve_trusted_binary",
            return_value="/usr/bin/security",
        ),
        patch("cloudalbumsync.credentials.subprocess.run", return_value=ok_kc),
    ):
        assert _read_macos_keychain("svc", "acct") == "kc-val"
    with (
        patch("cloudalbumsync.credentials.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.credentials.resolve_trusted_binary",
            return_value="/usr/bin/security",
        ),
        patch(
            "cloudalbumsync.credentials.subprocess.run",
            side_effect=subprocess.TimeoutExpired("security", 5),
        ),
        pytest.raises(CredentialError, match="timed out"),
    ):
        _read_macos_keychain("svc", "acct")


def test_config_validation_errors(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cases = [
        (
            f'state_dir: ""\nspool:\n  dir: "{root}/s"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
        ),
        f'state_dir: "{root}/st"\nspool: bad\nnas:\n  host: a\n  user: b\n  remote_path: /c\n',
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n  max_gb: -1\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n  port: 70000\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
            "immich:\n  mode: immich_api\n  url: ftp://bad\n  external_root: /ext\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
            "immich:\n  mode: immich_api\n  url: https://ok.invalid\n  external_root: rel\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
            "immich:\n  mode: jsonl_queue\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
            "immich:\n  mode: disabled\n"
            "photos:\n  conflict_policy: random\n"
        ),
        (
            f'state_dir: "{root}/st"\nspool:\n  dir: "{root}/sp"\n'
            "nas:\n  host: a\n  user: b\n  remote_path: /c\n"
            "immich:\n  mode: disabled\n"
            "photos:\n  managed_album_prefixes: not-a-list\n"
        ),
    ]
    for idx, body in enumerate(cases):
        p = root / f"c{idx}.yaml"
        p.write_text(body, encoding="utf-8")
        os.chmod(p, 0o600)
        with pytest.raises(ConfigError):
            load_config(p)


def test_cli_immich_api_fetch_and_bridge_disabled(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg = _cfg(root, mode="immich_api")
    db = cfg.state_dir / "export.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.execute(
        "INSERT INTO export_data VALUES (?, ?)",
        (U1, str(cfg.spool.dir / "2026/a_11111111.heic")),
    )
    conn.commit()
    conn.close()

    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.list_albums.return_value = [{"id": "a1", "albumName": "Immich/Trips"}]
    asset = {
        "id": "as1",
        "originalPath": "/ext/2026/a_11111111.heic",
        "updatedAt": "2026-12-23",
        "isFavorite": True,
        "tags": [{"value": "immich:trip"}, {"name": "immich:x"}, "plain", {"value": ""}],
    }
    albumless = {"id": "as2", "originalPath": "/ext/2026/unmapped.heic"}
    fake_client.get_album.return_value = {"assets": [asset]}
    fake_client.search_external_assets.return_value = AssetPage([asset, albumless], None)
    with (
        patch("cloudalbumsync.cli.resolve_immich_api_key", return_value="tok_ok"),
        patch("cloudalbumsync.cli.ImmichClient", return_value=fake_client),
    ):
        recs, _unverified = _fetch_bridge_records(cfg)
    assert len(recs) == 1 and recs[0]["uuid"] == U1
    assert recs[0]["albums"] == ["Immich/Trips"]
    assert recs[0]["keywords"] == ["immich:trip", "immich:x", "plain"]

    # An asset that left its last album is still enumerated, with an explicit empty album set.
    fake_client.get_album.return_value = {"assets": []}
    with (
        patch("cloudalbumsync.cli.resolve_immich_api_key", return_value="tok_ok"),
        patch("cloudalbumsync.cli.ImmichClient", return_value=fake_client),
    ):
        recs, _unverified = _fetch_bridge_records(cfg)
    assert recs[0]["albums"] == []

    with (
        patch("cloudalbumsync.cli.resolve_immich_api_key", return_value=None),
        pytest.raises(CloudAlbumSyncError),
    ):
        _fetch_bridge_records(cfg)

    disabled = _cfg(root, mode="disabled")
    assert _run_bridge_phase(disabled).status == "disabled"
    assert main(["--config", str(root / "missing.yaml"), "sync"]) == 1


def test_spool_notify_canary_and_jxa_extra_branches(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg = _cfg(root)
    (cfg.state_dir / SKIP_UUIDS_FILE).write_text(f"{U1}\n", encoding="utf-8")
    (cfg.state_dir / PROBLEM_UUIDS_FILE).write_text(f"{U1}\n", encoding="utf-8")
    with (
        patch("cloudalbumsync.spool.resolve_trusted_binary", side_effect=lambda n: f"/usr/bin/{n}"),
        patch("cloudalbumsync.spool.sys.platform", "darwin"),
    ):
        cmd = build_osxphotos_command(cfg)
    assert cmd[0] == "/usr/bin/caffeinate"
    assert cmd.count("--skip-uuid-from-file") == 2
    assert dir_size_bytes(root / "does-not-exist") == 0

    with (
        patch("cloudalbumsync.notify.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.notify.resolve_trusted_binary",
            side_effect=UnsafePathError("missing"),
        ),
    ):
        assert send_notification("t", "b") is False

    with (
        patch("cloudalbumsync.canary.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.canary.resolve_trusted_binary",
            side_effect=UnsafePathError("missing"),
        ),
        pytest.raises(CanaryFailedError),
    ):
        check_photos_automation_tcc()
    with (
        patch(
            "cloudalbumsync.canary.resolve_trusted_binary",
            side_effect=UnsafePathError("missing"),
        ),
        pytest.raises(CanaryFailedError),
    ):
        check_osxphotos_cli()

    plain = root / "ox"
    plain.write_text("no shebang\n", encoding="utf-8")
    assert resolve_osxphotos_python(str(plain))

    (cfg.state_dir / "photos_snapshot.json").write_text("{}", encoding="utf-8")
    assert _load_snapshot_file(cfg.state_dir) == {}
    with pytest.raises(MetadataBridgeError, match="Invalid JSON"):
        _process_jxa_results(
            [], "not-json", applied_state={}, missing_state={}, watermark=0.0, now=0.0
        )

    store = SyncStateStore(cfg.state_dir)
    assert store.clear_problem_assets() == 0
    assert store.write_skip_and_problem_files(extra_dedup_uuids={U1}) == (1, 0)


def test_cli_status_plain_launchd_and_lock_darwin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from cloudalbumsync.ledger import ProvenanceLedger
    from cloudalbumsync.lock import _pid_alive, get_boot_time
    from cloudalbumsync.transfer import build_rsync_cmd, run_transfer

    root = tmp_path.resolve()
    cfg = _cfg(root, mode="disabled")
    cfg_path = root / "config.yaml"
    cfg_path.write_text(
        f'state_dir: "{cfg.state_dir}"\nspool:\n  dir: "{cfg.spool.dir}"\n'
        "nas:\n  host: nas.example.invalid\n  user: sync\n  remote_path: /volume1/p\n"
        f'immich:\n  mode: disabled\nphotos:\n  library_path: "{root}/Lib.photoslibrary"\n',
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)

    assert main(["status", "--sandbox"]) == 0
    assert "Overall: OK" in capsys.readouterr().out

    with (
        patch("cloudalbumsync.launchd.install_launchd_agents", return_value=[root / "a.plist"]),
        patch("cloudalbumsync.cli.uninstall_launchd_agents", return_value=["a.plist"]),
        patch("cloudalbumsync.cli.launchd_status", return_value={"sync": True}),
    ):
        assert main(["--config", str(cfg_path), "launchd", "install"]) == 0
        assert main(["--config", str(cfg_path), "launchd", "uninstall"]) == 0
        assert main(["--config", str(cfg_path), "launchd", "status"]) == 0

    ok_boot = subprocess.CompletedProcess(
        args=[], returncode=0, stdout="{ sec = 123 }\n", stderr=""
    )
    with (
        patch("cloudalbumsync.lock.sys.platform", "darwin"),
        patch("cloudalbumsync.lock.resolve_trusted_binary", return_value="/usr/sbin/sysctl"),
        patch("cloudalbumsync.lock.subprocess.run", return_value=ok_boot),
    ):
        assert "123" in get_boot_time()
    assert _pid_alive(0) is False

    ledger = ProvenanceLedger(cfg.state_dir)
    assert ledger.is_managed_album("") is False
    assert ledger.is_managed_keyword("") is False
    assert ledger.can_remove_album(U1, "Family") is False

    with (
        patch(
            "cloudalbumsync.transfer.resolve_trusted_binary",
            side_effect=lambda n: f"/usr/bin/{n}",
        ),
        patch("cloudalbumsync.transfer.sys.platform", "darwin"),
    ):
        assert build_rsync_cmd(cfg, cfg.spool.dir, "/volume1/p", whole_file=True)[0] == (
            "/usr/bin/caffeinate"
        )
    ok_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    missing = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
    assert (
        run_transfer(
            cfg,
            SyncStateStore(cfg.state_dir),
            library_uuid=U1,
            runner=lambda cmd, **_kw: missing if cmd[-1].startswith("cat ") else ok_proc,
        ).status
        == "empty_spool"
    )
    capsys.readouterr()
