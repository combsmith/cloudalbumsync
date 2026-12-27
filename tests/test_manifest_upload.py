"""Upload of `cas-manifest.json` after each transfer (#131, ADR-0006)."""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.album_paths import AlbumPath
from cloudalbumsync.archive_manifest import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    SCHEMA_VERSION,
    ArchiveManifest,
    AssetMetadata,
    ManifestAsset,
    content_digest,
    decode_manifest,
    encode_manifest,
    write_manifest,
)
from cloudalbumsync.models import AppConfig, SyncedAssetRecord, TransferRunResult
from cloudalbumsync.sync_db import SyncStateStore
from cloudalbumsync.transfer import (
    MANIFEST_READ_TIMEOUT_SECONDS,
    MANIFEST_UPLOAD_FILE,
    _manifest_destination,
    read_remote_manifest,
    run_transfer,
)
from tests.test_transfer import (
    LIB_UUID,
    OTHER_UUID,
    OWN_DIR,
    TRUSTED,
    U1,
    U2,
    FakeNas,
    _cfg,
    _create_export_db,
    _marker,
    _proc,
)

U3 = "33333333-3333-4333-8333-333333333333"
REMOTE = f"{OWN_DIR}/{MANIFEST_NAME}"
SNAPSHOT_TS = 1_700_000_000.0
ALBUM = "Private-Album"
PERSON = "Avery Example"
PRIVATE = ("nas.example.invalid", "photos-sync", OWN_DIR, ALBUM, PERSON)
V1_FILE = Path(__file__).parent / "fixtures" / "manifests" / "cas-manifest-v1.json"
ALPS = AlbumPath(("Immich", "Travel"), "2026-Alps")


class ManifestNas(FakeNas):
    """`FakeNas` that also stores manifests by path; `broken` maps a step to its result."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__({OWN_DIR: _marker(LIB_UUID)}, **kwargs)
        self.files: dict[str, bytes] = {}
        self.modes: dict[str, int] = {}
        self.broken: dict[str, subprocess.CompletedProcess[str] | Exception] = {}
        self.steps: list[str] = []
        self.cat_kwargs: dict[str, Any] = {}

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        stripped = cmd[2:] if cmd[0].endswith("caffeinate") else cmd
        is_rsync = stripped[0].endswith("rsync")
        argv = stripped if is_rsync else shlex.split(cmd[-1])
        if not argv[-1].endswith(MANIFEST_NAME):
            if is_rsync:
                self.steps.append("rsync")
            return super().__call__(cmd, **kwargs)
        step = "upload" if is_rsync else argv[0]
        self.steps.append(step)
        if (canned := self.broken.get(step)) is not None:
            if isinstance(canned, Exception):
                raise canned
            return canned
        path = argv[-1].partition(":")[2] if is_rsync else argv[-1]
        if step == "upload":
            assert "--inplace" not in argv
            assert "--ignore-times" in argv
            local = Path(argv[-2])
            self.files[path] = local.read_bytes()
            self.modes[path] = stat.S_IMODE(local.stat().st_mode)
            return _proc()
        if step == "test":
            assert argv == ["test", "-s", path]
            return _proc(0 if self.files.get(path) else 1)
        assert argv == ["cat", path]
        self.cat_kwargs = kwargs
        if path not in self.files:
            return _proc(1, err="cat: No such file or directory")
        chunk = self.files[path][: MAX_MANIFEST_BYTES + 1]
        return _proc(0, chunk.decode(kwargs["encoding"], kwargs["errors"]))

    @property
    def manifest(self) -> ArchiveManifest:
        return decode_manifest(self.files[REMOTE])

    def asset(self, uuid: str) -> ManifestAsset:
        return next(a for a in self.manifest.assets if a.uuid == uuid)


class Mac:
    """A configured Mac with a state store, a saved snapshot and a fake NAS."""

    def __init__(self, root: Path) -> None:
        self.cfg: AppConfig = _cfg(root.resolve())
        self.store = SyncStateStore(self.cfg.state_dir)
        self.nas = ManifestNas()

    def synced(self, *uuids: str, at: float = SNAPSHOT_TS - 100) -> None:
        self.store.upsert_synced_assets(
            [SyncedAssetRecord(u, 1.0, "sig", (f"2026/{u[:8]}.heic",), at) for u in uuids]
        )

    def snapshot(self, rows: dict[str, dict[str, Any]], *, ts: float = SNAPSHOT_TS) -> None:
        path = self.cfg.state_dir / "photos_snapshot.json"
        path.write_text(
            json.dumps({u: {"album_paths": [], **row} for u, row in rows.items()}), "utf-8"
        )
        os.utime(path, (ts, ts))

    def run(self, **kwargs: Any) -> TransferRunResult:
        self.nas.steps.clear()
        with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
            return run_transfer(
                self.cfg,
                self.store,
                library_uuid=LIB_UUID,
                runner=self.nas,
                sleeper=lambda _: None,
                **kwargs,
            )

    def local(self, name: str = MANIFEST_NAME) -> Path:
        return self.cfg.state_dir / name

    def lose_state(self) -> None:
        for path in self.cfg.state_dir.iterdir():
            path.unlink()
        self.store = SyncStateStore(self.cfg.state_dir)


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    """U1 is archived, in an album, tagged and a favorite; the spool is empty."""
    m = Mac(tmp_path)
    m.synced(U1)
    m.snapshot({U1: {"album_paths": [[ALBUM]], "keywords": ["dog"], "favorite": True}})
    return m


def _assert_private(res: TransferRunResult) -> None:
    text = " ".join(res.warnings)
    assert not [p for p in PRIVATE if p in text]


def _remote(*uuids: str, library: str = LIB_UUID) -> bytes:
    metadata = AssetMetadata(albums=(ALPS,), keywords=("old",), favorite=True)
    assets = tuple(ManifestAsset(u, (f"old/{u[:8]}.heic",), 5.0, "old", metadata) for u in uuids)
    return encode_manifest(ArchiveManifest(library, 1000.0, assets))


# --- content and both exits --------------------------------------------------------------------


def test_empty_spool_uploads_photos_archived_before_the_upgrade(mac: Mac) -> None:
    res = mac.run()
    assert (res.status, res.manifest_status, res.warnings) == ("empty_spool", "ok", ())
    assert mac.nas.steps == ["test", "upload"]
    assert mac.nas.manifest.library_uuid == LIB_UUID
    assert mac.nas.manifest.assets == (
        ManifestAsset(
            uuid=U1,
            relpaths=(f"2026/{U1[:8]}.heic",),
            apple_mod_ts=1.0,
            metadata_sig="sig",
            metadata=AssetMetadata((AlbumPath((), ALBUM),), ("dog",), True),
        ),
    )
    assert mac.nas.modes[REMOTE] == 0o600
    for name in (MANIFEST_NAME, MANIFEST_UPLOAD_FILE):
        assert stat.S_IMODE(mac.local(name).stat().st_mode) == 0o600
    assert mac.local().read_bytes() == mac.nas.files[REMOTE]
    assert "nas.example" not in mac.local(MANIFEST_UPLOAD_FILE).read_text("utf-8")


def _spool_photo(mac: Mac) -> Path:
    media = mac.cfg.spool.dir / "2026" / "new.heic"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"photo")
    _create_export_db(mac.cfg.state_dir / "export.db", [(U2, str(media), "{}")])
    return media


def test_upload_follows_skip_list_file_records_and_pruning(mac: Mac) -> None:
    media = _spool_photo(mac)
    seen: list[bool] = []
    nas = mac.nas

    class Checking(ManifestNas):
        def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[-1].endswith(MANIFEST_NAME):
                seen.append(
                    not media.exists()
                    and mac.local("skip_uuids.txt").exists()
                    and "2026/new.heic" in mac.store.list_file_expectations()
                )
            return super().__call__(cmd, **kwargs)

    nas.__class__ = Checking
    res = mac.run()
    assert (res.status, res.files_pruned, res.manifest_status) == ("ok", 1, "ok")
    assert seen == [True, True]
    assert [a.uuid for a in nas.manifest.assets] == [U1, U2]
    # U2 was synced after the snapshot: its files are listed, its metadata is not known yet.
    assert nas.asset(U2).relpaths == ("2026/new.heic",)
    assert (nas.asset(U2).metadata, nas.asset(U2).in_library) == (None, True)


def test_failed_file_transfer_writes_no_manifest(mac: Mac) -> None:
    _spool_photo(mac)
    mac.nas.overrides["rsync"] = _proc(23)
    with pytest.raises(Exception, match="rsync failed"):
        mac.run()
    assert not mac.local().exists()


# --- when it is uploaded -----------------------------------------------------------------------


def test_unchanged_manifest_is_not_uploaded_again(mac: Mac) -> None:
    mac.run()
    before = mac.nas.files[REMOTE]
    res = mac.run()
    assert (res.manifest_status, mac.nas.steps) == ("unchanged", ["test"])
    assert mac.nas.files[REMOTE] == before


def test_album_move_uploads_without_any_file_transfer(mac: Mac) -> None:
    mac.run()
    mac.snapshot({U1: {"album_paths": [["Immich", "Travel", "2026-Alps"]]}})
    res = mac.run()
    assert (res.status, res.manifest_status) == ("empty_spool", "ok")
    assert mac.nas.steps == ["test", "upload"]
    assert mac.nas.asset(U1).metadata == AssetMetadata((ALPS,), (), False)


@pytest.mark.parametrize("empty", [False, True])
def test_deleted_or_empty_manifest_is_uploaded_again(mac: Mac, empty: bool) -> None:
    mac.run()
    before = mac.nas.files.pop(REMOTE)
    if empty:
        mac.nas.files[REMOTE] = b""
    assert mac.run().manifest_status == "ok"
    # The content did not change, so neither does the time at which it was written.
    assert mac.nas.files[REMOTE] == before


def test_new_remote_path_gets_the_manifest(mac: Mac) -> None:
    mac.run()
    new_dir = "/volume1/photos/new"
    mac.cfg = replace(mac.cfg, nas=replace(mac.cfg.nas, remote_path=new_dir))
    assert mac.run().manifest_status == "ok"
    assert mac.nas.files[f"{new_dir}/{MANIFEST_NAME}"] == mac.nas.files[REMOTE]


def test_manifest_already_at_a_new_remote_path_is_read_first(mac: Mac) -> None:
    mac.run()
    new_dir = "/volume1/photos/new"
    new = f"{new_dir}/{MANIFEST_NAME}"
    mac.cfg = replace(mac.cfg, nas=replace(mac.cfg.nas, remote_path=new_dir))
    mac.nas.files[new] = b"{damaged"
    assert mac.run().manifest_status == "skipped_untrusted_remote"
    mac.nas.files[new] = _remote(U1, U3)
    assert mac.run().manifest_status == "ok"
    merged = {a.uuid: a for a in decode_manifest(mac.nas.files[new]).assets}
    assert set(merged) == {U1, U3}
    assert merged[U1].metadata_sig == "sig"


# --- carry-over --------------------------------------------------------------------------------


def test_photo_that_left_the_library_keeps_its_metadata(mac: Mac) -> None:
    mac.synced(U2)
    mac.snapshot({U1: {"album_paths": [[ALBUM]], "keywords": ["dog"], "favorite": True}, U2: {}})
    mac.run()
    before = mac.nas.asset(U1)
    mac.snapshot({U2: {}}, ts=SNAPSHOT_TS + 10)
    assert mac.run().manifest_status == "ok"
    assert mac.nas.asset(U1) == replace(before, in_library=False)
    assert mac.nas.asset(U2).in_library


def test_photo_added_during_the_export_is_completed_by_the_next_snapshot(mac: Mac) -> None:
    mac.synced(U2, at=SNAPSHOT_TS + 5)
    mac.run()
    assert mac.nas.asset(U2).metadata is None
    assert mac.run().manifest_status == "unchanged"
    mac.snapshot({U1: {}, U2: {"keywords": ["new"]}}, ts=SNAPSHOT_TS + 10)
    mac.run()
    assert mac.nas.asset(U2).metadata == AssetMetadata((), ("new",), False)


# --- lost state_dir ----------------------------------------------------------------------------


def test_lost_state_dir_keeps_the_entries_on_the_nas(mac: Mac) -> None:
    mac.nas.files[REMOTE] = _remote(U1, U2, U3)
    mac.snapshot({U1: {}, U2: {"keywords": ["now"]}})
    res = mac.run()
    assert (res.manifest_status, mac.nas.steps) == ("ok", ["test", "cat", "upload"])
    assert mac.nas.cat_kwargs["timeout"] == MANIFEST_READ_TIMEOUT_SECONDS > 20
    assert mac.nas.asset(U1).metadata_sig == "sig"  # archived again
    assert mac.nas.asset(U2).relpaths == (f"old/{U2[:8]}.heic",)
    assert mac.nas.asset(U2).metadata == AssetMetadata((), ("now",), False)
    assert mac.nas.asset(U3).metadata == AssetMetadata((ALPS,), ("old",), True)
    assert [a.in_library for a in mac.nas.manifest.assets] == [True, True, False]


def test_lost_state_dir_with_equal_content_uploads_nothing(mac: Mac) -> None:
    mac.run()
    before = mac.nas.files[REMOTE]
    mac.lose_state()
    mac.synced(U1)
    mac.snapshot({U1: {"album_paths": [[ALBUM]], "keywords": ["dog"], "favorite": True}})
    assert (mac.run().manifest_status, mac.nas.steps) == ("unchanged", ["test", "cat"])
    assert mac.local().read_bytes() == before
    assert (mac.run().manifest_status, mac.nas.steps) == ("unchanged", ["test"])


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"{damaged", "damaged"),
        (b'{"schema_version":1,"x":"\xff"}', "damaged"),
        (b'{"schema_version":3}', "newer version"),
        (_remote(U3, library=OTHER_UUID), "another Photos library"),
    ],
)
def test_untrusted_manifest_on_the_nas_is_kept(mac: Mac, content: bytes, reason: str) -> None:
    mac.nas.files[REMOTE] = content
    for _ in range(2):  # the next run must not trust it either
        res = mac.run()
        assert (res.status, res.manifest_status) == ("empty_spool", "skipped_untrusted_remote")
        assert len(res.warnings) == 1
        assert reason in res.warnings[0]
        _assert_private(res)
        assert mac.nas.files[REMOTE] == content
        assert not mac.local().exists()
    # The documented fix: delete the file on the NAS and sync again.
    del mac.nas.files[REMOTE]
    assert mac.run().manifest_status == "ok"


def test_unreadable_manifest_on_the_nas_is_kept(mac: Mac) -> None:
    mac.nas.files[REMOTE] = _remote(U3)
    mac.nas.broken["cat"] = _proc(1, err="cat: Permission denied")
    res = mac.run()
    assert (res.manifest_status, mac.nas.steps) == ("skipped_untrusted_remote", ["test", "cat"])
    assert "cannot be read" in res.warnings[0]


def _other_library(state: PinnedDir) -> None:
    write_manifest(state, decode_manifest(_remote(U3, library=OTHER_UUID)))


def _damaged(state: PinnedDir) -> None:
    state.write_atomic(MANIFEST_NAME, "{damaged")


@pytest.mark.parametrize("spoil", [_other_library, _damaged])
def test_unusable_local_copy_is_ignored(mac: Mac, spoil: Any) -> None:
    mac.run()
    with PinnedDir(mac.cfg.state_dir) as state:
        spoil(state)
    mac.nas.files[REMOTE] = _remote(U2)
    assert (mac.run().manifest_status, mac.nas.steps) == ("ok", ["test", "cat", "upload"])
    assert [a.uuid for a in mac.nas.manifest.assets] == [U1, U2]


@pytest.mark.parametrize("record", ["{bad", "[]", '{"destination": 1}'])
def test_damaged_upload_record_makes_the_next_run_read_the_nas(mac: Mac, record: str) -> None:
    mac.run()
    mac.local(MANIFEST_UPLOAD_FILE).write_text(record, "utf-8")
    assert (mac.run().manifest_status, mac.nas.steps) == ("unchanged", ["test", "cat"])


@pytest.mark.parametrize("digest", [123, None, ["abc"]])
def test_non_string_digest_in_upload_record_reads_the_nas(mac: Mac, digest: Any) -> None:
    mac.run()
    record = json.loads(mac.local(MANIFEST_UPLOAD_FILE).read_text("utf-8"))
    record["digest"] = digest
    mac.local(MANIFEST_UPLOAD_FILE).write_text(json.dumps(record), "utf-8")
    assert (mac.run().manifest_status, mac.nas.steps) == ("unchanged", ["test", "cat"])


# --- failures ----------------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["test", "cat", "upload"])
@pytest.mark.parametrize(
    "answer",
    [
        _proc(255, err="photos-sync@nas.example.invalid: Connection reset"),
        subprocess.TimeoutExpired("ssh photos-sync@nas.example.invalid", 20),
        OSError("nas.example.invalid"),
    ],
)
def test_failure_never_fails_the_transfer_and_is_tried_again(
    mac: Mac, step: str, answer: subprocess.CompletedProcess[str] | Exception
) -> None:
    _spool_photo(mac)
    old = _remote(U3)
    mac.nas.files[REMOTE] = old
    mac.nas.broken[step] = answer
    res = mac.run()
    assert (res.status, res.files_pruned, res.manifest_status) == ("ok", 1, "failed")
    assert len(res.warnings) == 1
    _assert_private(res)
    assert mac.nas.files[REMOTE] == old

    mac.nas.broken.clear()
    assert mac.run().manifest_status == "ok"
    assert [a.uuid for a in mac.nas.manifest.assets] == [U1, U2, U3]


def test_failed_upload_is_retried_even_if_the_content_changes_back(mac: Mac) -> None:
    mac.run()
    original = mac.nas.asset(U1)
    mac.snapshot({U1: {}})
    mac.nas.broken["upload"] = subprocess.TimeoutExpired("rsync", 1)
    assert mac.run().manifest_status == "failed"
    # The upload may have arrived although it timed out, so the old digest proves nothing.
    mac.nas.files[REMOTE] = mac.local().read_bytes()
    mac.nas.broken.clear()
    mac.snapshot({U1: {"album_paths": [[ALBUM]], "keywords": ["dog"], "favorite": True}})
    assert mac.run().manifest_status == "ok"
    assert mac.nas.asset(U1) == original


def test_unexpected_error_is_only_a_warning(mac: Mac) -> None:
    with patch.object(SyncStateStore, "list_synced", side_effect=sqlite3.OperationalError(ALBUM)):
        res = mac.run()
    assert (res.status, res.manifest_status) == ("empty_spool", "failed")
    assert "OperationalError" in res.warnings[0]
    _assert_private(res)


def test_manifest_warning_is_added_to_earlier_warnings(mac: Mac) -> None:
    mac.nas.overrides["find"] = _proc(1)
    mac.nas.broken["upload"] = _proc(1)
    assert len(mac.run().warnings) == 2


# --- no manifest -------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, "{bad", "[]", "{}", '{"x": 1}'])
def test_no_usable_snapshot_writes_nothing(mac: Mac, text: str | None) -> None:
    path = mac.cfg.state_dir / "photos_snapshot.json"
    path.unlink()
    if text is not None:
        path.write_text(text, "utf-8")
    res = mac.run()
    assert (res.manifest_status, mac.nas.steps) == ("skipped_no_snapshot", [])
    assert not mac.local().exists()


def test_snapshot_without_album_paths_writes_nothing(mac: Mac) -> None:
    mac.snapshot({U1: {}, U2: {"album_paths": None}})
    res = mac.run()
    assert (res.manifest_status, mac.nas.steps) == ("skipped_outdated_snapshot", [])
    assert not mac.local().exists()


@pytest.mark.parametrize("with_spool", [False, True])
def test_dry_run_writes_nothing(mac: Mac, with_spool: bool) -> None:
    if with_spool:
        _spool_photo(mac)
    res = mac.run(dry_run=True)
    assert (res.manifest_status, mac.nas.steps) == ("dry_run", [])
    assert res.to_dict()["manifest_status"] == "dry_run"
    assert not mac.local().exists()


# --- reader for `cas restore --verify` ---------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (_proc(1, err="cat: No such file or directory"), "missing"),
        (_proc(0, ""), "missing"),
        (_proc(1), "unreadable"),
        (_proc(255), "unreachable"),
        (subprocess.TimeoutExpired("ssh", 1), "unreachable"),
        (OSError("ssh not found"), "unreachable"),
        (_proc(0, _remote(U3).decode()), "present"),
    ],
)
def test_read_remote_manifest_states(
    mac: Mac, answer: subprocess.CompletedProcess[str] | Exception, state: str
) -> None:
    mac.nas.broken["cat"] = answer
    with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
        result = read_remote_manifest(mac.cfg, runner=mac.nas)
    assert result.state == state
    assert (result.manifest is not None) is (state == "present")


@pytest.mark.parametrize(("spare", "state"), [(0, "present"), (-1, "damaged")])
def test_oversized_remote_manifest_is_rejected(mac: Mac, spare: int, state: str) -> None:
    # Valid apart from its size, and only one byte too long: `ManifestNas` cuts its answer at
    # limit + 1, and a cut manifest would be damaged even without the size check.
    payload = _remote(U3)
    mac.nas.files[REMOTE] = payload
    limit = len(payload) + spare
    with (
        patch("cloudalbumsync.archive_manifest.MAX_MANIFEST_BYTES", limit),
        patch(f"{__name__}.MAX_MANIFEST_BYTES", limit),
        patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"),
    ):
        result = read_remote_manifest(mac.cfg, runner=mac.nas)
    assert result.state == state
    assert (result.manifest is not None) is (state == "present")


def test_bounded_cat_stops_a_writer_that_exceeds_the_limit(mac: Mac) -> None:
    # A valid manifest with trailing JSON whitespace, so only its size is wrong. The padding is
    # larger than a pipe buffer: the writer is still blocked when the limit is reached.
    payload = _remote(U3)
    script = (
        "import sys, time; "
        f"sys.stdout.buffer.write({payload!r} + b' ' * 1_000_000); "
        "sys.stdout.flush(); time.sleep(60)"
    )
    timeout = 20.0
    with (
        patch("cloudalbumsync.transfer.build_ssh_cmd", return_value=[sys.executable, "-c", script]),
        patch("cloudalbumsync.transfer.MAX_MANIFEST_BYTES", len(payload)),
    ):
        started = time.monotonic()
        res = read_remote_manifest(mac.cfg, runner=subprocess.run, timeout=timeout)
        elapsed = time.monotonic() - started
    assert (res.state, res.manifest) == ("damaged", None)
    # Without the bounded read or the kill, only the timeout would end the writer.
    assert elapsed < timeout


def test_bounded_cat_handles_stream_errors(mac: Mac) -> None:
    def _run_py(script: str, *, timeout: float = 5.0) -> Any:
        cmd = [sys.executable, "-c", script]
        with patch("cloudalbumsync.transfer.build_ssh_cmd", return_value=cmd):
            return read_remote_manifest(mac.cfg, runner=subprocess.run, timeout=timeout)

    assert _run_py("import time; time.sleep(5)", timeout=0.05).state == "unreachable"

    payload = _remote(U3).decode()
    res = _run_py(f"import sys; sys.stdout.write({payload!r})")
    assert res.state == "present" and res.manifest is not None

    res = _run_py("import sys; sys.stderr.write('cat: No such file'); sys.exit(1)")
    assert res.state == "missing"

    with patch(
        "cloudalbumsync.transfer.build_ssh_cmd", return_value=["/nonexistent/cas-no-such-bin"]
    ):
        assert read_remote_manifest(mac.cfg, runner=subprocess.run).state == "unreachable"


# --- upgrade to version 2 and person names (#196) ----------------------------------------------


def _install_v1(mac: Mac, *, local_copy: bool) -> ArchiveManifest:
    """Put the version 1 file on the NAS, as an earlier release left it."""
    data = V1_FILE.read_bytes()
    old = decode_manifest(data)
    mac.nas.files[REMOTE] = data
    if local_copy:
        mac.local().write_bytes(data)
        upload = {"destination": _manifest_destination(mac.cfg), "digest": content_digest(old)}
        mac.local(MANIFEST_UPLOAD_FILE).write_text(json.dumps(upload), "utf-8")
    return old


def _v1_row(**fields: Any) -> dict[str, Any]:
    """Return the snapshot row of U1 with what the version 1 file says about it."""
    albums = [["Immich", "Travel", "2026-Alps"], ["Pets"]]
    return {"album_paths": albums, "keywords": ["dog", "snow"], "favorite": True, **fields}


def _persons(mac: Mac) -> dict[str, tuple[str, ...] | None]:
    return {a.uuid: a.metadata.persons for a in mac.nas.manifest.assets if a.metadata is not None}


def _set_person_names(mac: Mac, enabled: bool) -> None:
    mac.cfg = replace(mac.cfg, spool=replace(mac.cfg.spool, xmp_person_names=enabled))


@pytest.mark.parametrize("names", [None, [PERSON]])
@pytest.mark.parametrize("local_copy", [True, False])
def test_first_transfer_replaces_a_version_1_manifest(
    mac: Mac, local_copy: bool, names: list[str] | None
) -> None:
    old = _install_v1(mac, local_copy=local_copy)
    mac.snapshot({U1: _v1_row() if names is None else _v1_row(persons=names)})
    res = mac.run()
    assert (res.manifest_status, res.warnings) == ("ok", ())
    assert mac.nas.steps == (["test", "upload"] if local_copy else ["test", "cat", "upload"])
    assert mac.nas.manifest.schema_version == SCHEMA_VERSION
    assert [a.uuid for a in mac.nas.manifest.assets] == [a.uuid for a in old.assets]
    archived, *left = old.assets
    assert archived.metadata is not None
    persons = None if names is None else tuple(names)
    assert mac.nas.asset(U1).metadata == replace(archived.metadata, persons=persons)
    # U2 and U3 left the library: nothing about them changes.
    assert [mac.nas.asset(a.uuid) for a in left] == left
    assert left[0].metadata is not None
    assert mac.local().read_bytes() == mac.nas.files[REMOTE]
    assert (mac.run().manifest_status, mac.nas.steps) == ("unchanged", ["test"])


def test_names_survive_a_snapshot_that_does_not_record_them(mac: Mac) -> None:
    mac.synced(U2)
    mac.snapshot({U1: {"persons": [PERSON]}, U2: {"persons": [PERSON]}})
    mac.run()
    mac.snapshot({U1: {"keywords": ["new"]}}, ts=SNAPSHOT_TS + 10)
    assert mac.run().manifest_status == "ok"
    assert mac.nas.asset(U1).metadata == AssetMetadata((), ("new",), False, (PERSON,))
    assert _persons(mac) == {U1: (PERSON,), U2: (PERSON,)}


@pytest.mark.parametrize("lost_state", [False, True])
def test_turning_names_off_removes_them_from_the_nas(mac: Mac, lost_state: bool) -> None:
    rows: dict[str, dict[str, Any]] = {U1: {"persons": [PERSON]}, U2: {"persons": [PERSON]}}
    mac.synced(U2)
    mac.snapshot(rows)
    mac.run()
    del rows[U2]  # leaves the library, so its names exist only in the manifest
    if lost_state:
        mac.lose_state()
        mac.synced(U1)
    mac.snapshot(rows, ts=SNAPSHOT_TS + 10)
    _set_person_names(mac, False)
    assert mac.run().manifest_status == "ok"
    assert _persons(mac) == {U1: None, U2: None}
    assert PERSON.encode() not in mac.nas.files[REMOTE] + mac.local().read_bytes()
    assert mac.run().manifest_status == "unchanged"
    # The local snapshot still has the names of photos in the library.
    _set_person_names(mac, True)
    assert mac.run().manifest_status == "ok"
    assert _persons(mac) == {U1: (PERSON,), U2: None}


def test_names_off_also_replaces_a_version_1_manifest(mac: Mac) -> None:
    _install_v1(mac, local_copy=True)
    mac.snapshot({U1: _v1_row(persons=[PERSON])})
    _set_person_names(mac, False)
    assert mac.run().manifest_status == "ok"
    assert mac.nas.manifest.schema_version == SCHEMA_VERSION
    assert _persons(mac) == {U1: None, U2: None}


@pytest.mark.parametrize("step", ["test", "upload"])
def test_names_stay_out_of_warnings_and_results(mac: Mac, step: str) -> None:
    mac.snapshot({U1: {"persons": [PERSON]}})
    mac.nas.broken[step] = OSError(PERSON)
    res = mac.run()
    assert res.manifest_status == "failed"
    _assert_private(res)
    assert PERSON not in json.dumps(res.to_dict())
