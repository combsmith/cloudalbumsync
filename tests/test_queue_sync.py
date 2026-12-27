"""`immich.remote_sync_dir`: queue pull from the NAS and companion files pushed back to it."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

from cloudalbumsync.cli import _run_bridge_phase
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import ConfigError, MetadataBridgeError
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
)
from cloudalbumsync.queue_sync import (
    MAX_REMOTE_QUEUE_BYTES,
    fetch_jsonl_queue_records,
    push_queue_companions,
)
from cloudalbumsync.transfer import build_rsync_cmd

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
REMOTE = "/volume1/pipeline/sync"
LOCAL_ROW = {"uuid": U1, "add_albums": ["Immich/Local"]}
REMOTE_ROW = {"uuid": U2, "add_albums": ["Immich/Ünïcode"]}
WRITES = "mac_bridge_writes.jsonl"
ACK = "mac_writeback_ack.json"
SNAPSHOT = "mac_photos_snapshot.jsonl"
META = "mac_snapshot_meta.json"
CLI = "cloudalbumsync.cli."


def _jsonl(*rows: dict[str, Any]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def _config(tmp_path: Path, *, remote: str = REMOTE) -> AppConfig:
    root = tmp_path.resolve()
    state = root / "state"
    state.mkdir()
    (root / "spool").mkdir()
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(
            mode="jsonl_queue",
            queue_path=root / "queue" / "queue.jsonl",
            remote_sync_dir=remote,
            expect_readonly_mount=False,
        ),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def _queue(cfg: AppConfig) -> Path:
    assert cfg.immich.queue_path is not None
    return cfg.immich.queue_path


def _write_local_queue(cfg: AppConfig) -> str:
    text = _jsonl(LOCAL_ROW)
    _queue(cfg).parent.mkdir(exist_ok=True)
    _queue(cfg).write_text(text, encoding="utf-8")
    return text


def _files(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() if p.is_file() else b"" for p in sorted(root.rglob("*"))}


class FakeNas:
    """Stands in for `subprocess.run`: serves the queue and keeps what is pushed."""

    def __init__(self, queue: str | None = None, *, exit_code: int = 0) -> None:
        self.queue = queue
        self.exit_code = exit_code
        self.fail_on = ""
        self.commands: list[list[str]] = []
        self.pushed: dict[str, str] = {}
        self.push_order: list[str] = []
        self.staged_modes: set[int] = set()
        self.place: Callable[[Path, str], object] = self._place

    @staticmethod
    def _place(target: Path, text: str) -> None:
        target.write_text(text, encoding="utf-8")

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        assert "shell" not in kwargs
        assert kwargs["timeout"] > 0
        joined = " ".join(cmd)
        assert "BatchMode=yes" in joined
        assert "StrictHostKeyChecking=yes" in joined
        if self.exit_code:
            return subprocess.CompletedProcess(cmd, self.exit_code, "", "sync@nas: no route")
        remote_queue = f"{REMOTE}/queue.jsonl"
        if cmd[-1] == f"head -c {MAX_REMOTE_QUEUE_BYTES + 1} {remote_queue}":
            if self.queue is None:
                return self._answer(cmd, None)
            clipped = self.queue.encode("utf-8")[: MAX_REMOTE_QUEUE_BYTES + 1].decode(
                "utf-8", "ignore"
            )
            return subprocess.CompletedProcess(cmd, 0, clipped, "")
        assert "--whole-file" in cmd
        if cmd[-2] == f"sync@nas.example.invalid:{remote_queue}":
            if self.queue is not None:
                self.place(Path(cmd[-1]), self.queue)
            return self._answer(cmd, self.queue)
        return self._receive(cmd)

    @staticmethod
    def _answer(cmd: list[str], text: str | None) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1 if text is None else 0, text or "", "")

    def _receive(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        source = Path(cmd[-2])
        prefix, name = cmd[-1].rsplit("/", 1)
        assert prefix == f"sync@nas.example.invalid:{REMOTE}"
        if name == self.fail_on:
            return subprocess.CompletedProcess(cmd, 23, "", "")
        self.staged_modes.add(stat.S_IMODE(source.stat().st_mode))
        self.pushed[name] = source.read_text(encoding="utf-8")
        self.push_order.append(name)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def rows(self, name: str) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.pushed[name].splitlines()]


# --- Configuration ---


def _load(tmp_path: Path, **immich: object) -> AppConfig:
    root = tmp_path.resolve()
    settings = yaml.safe_load(render_default_config())
    settings["immich"] |= {"mode": "jsonl_queue", "queue_path": str(root / "q.jsonl")} | immich
    path = root / "config.yaml"
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    os.chmod(path, 0o600)
    with patch("cloudalbumsync.config.detect_system_photo_library", return_value=None):
        return load_config(path)


@pytest.mark.parametrize("immich", [{}, {"remote_sync_dir": ""}, {"remote_sync_dir": None}])
@pytest.mark.parametrize("mode", ["jsonl_queue", "immich_api"])
def test_remote_sync_dir_is_empty_by_default(
    tmp_path: Path, mode: str, immich: dict[str, object]
) -> None:
    assert _load(tmp_path, mode=mode, **immich).immich.remote_sync_dir == ""


def test_remote_sync_dir_is_normalized(tmp_path: Path) -> None:
    assert _load(tmp_path, remote_sync_dir=f" {REMOTE}/ ").immich.remote_sync_dir == REMOTE


@pytest.mark.parametrize("mode", ["immich_api", "disabled"])
def test_remote_sync_dir_needs_the_queue_mode(tmp_path: Path, mode: str) -> None:
    with pytest.raises(ConfigError, match=r"immich\.remote_sync_dir.*jsonl_queue"):
        _load(tmp_path, mode=mode, remote_sync_dir=REMOTE)


@pytest.mark.parametrize("bad", ["relative/dir", "/a/../b", "/a b", "/a;reboot", "-e", 5, False])
def test_invalid_remote_sync_dir_is_rejected(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ConfigError, match=r"immich\.remote_sync_dir"):
        _load(tmp_path, remote_sync_dir=bad)


@pytest.mark.parametrize(
    "name", ["my queue.jsonl", WRITES, ACK, SNAPSHOT, "MAC_snapshot_meta.json"]
)
def test_queue_name_must_work_next_to_the_companion_files(tmp_path: Path, name: str) -> None:
    queue = str(tmp_path.resolve() / name)
    assert _load(tmp_path, queue_path=queue).immich.queue_path is not None
    with pytest.raises(ConfigError, match=r"immich\.queue_path"):
        _load(tmp_path, queue_path=queue, remote_sync_dir=REMOTE)


# --- Queue pull ---


@pytest.mark.parametrize("dry_run", [True, False])
def test_without_remote_sync_dir_only_the_local_queue_is_read(
    tmp_path: Path, dry_run: bool
) -> None:
    cfg = _config(tmp_path, remote="")
    _write_local_queue(cfg)
    nas = FakeNas(_jsonl(REMOTE_ROW))
    assert fetch_jsonl_queue_records(cfg, dry_run=dry_run, runner=nas) == ([LOCAL_ROW], ())
    assert nas.commands == []


def test_without_a_queue_path_there_are_no_records(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg = replace(cfg, immich=replace(cfg.immich, queue_path=None))
    assert fetch_jsonl_queue_records(cfg, dry_run=False, runner=FakeNas()) == ([], ())


def test_dry_run_reads_the_remote_queue_without_writing(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    before = _files(tmp_path)
    nas = FakeNas(_jsonl(REMOTE_ROW))
    assert fetch_jsonl_queue_records(cfg, dry_run=True, runner=nas) == ([REMOTE_ROW], ())
    assert [cmd[-1] for cmd in nas.commands] == [
        f"head -c {MAX_REMOTE_QUEUE_BYTES + 1} {REMOTE}/queue.jsonl",
    ]
    assert _files(tmp_path) == before


def test_live_pull_replaces_the_local_queue(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    old_inode = _queue(cfg).stat().st_ino
    text = _jsonl(REMOTE_ROW)
    nas = FakeNas(text)
    assert fetch_jsonl_queue_records(cfg, dry_run=False, runner=nas) == ([REMOTE_ROW], ())
    assert _queue(cfg).read_text(encoding="utf-8") == text
    assert stat.S_IMODE(_queue(cfg).stat().st_mode) == 0o600
    assert _queue(cfg).stat().st_ino != old_inode
    assert os.listdir(_queue(cfg).parent) == ["queue.jsonl"]


def test_live_pull_stages_in_a_private_folder_and_creates_the_queue_folder(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    nas = FakeNas(_jsonl(REMOTE_ROW))
    modes: list[int] = []

    def place(target: Path, text: str) -> None:
        assert target.parent.parent == _queue(cfg).parent
        modes.append(stat.S_IMODE(target.parent.stat().st_mode))
        target.write_text(text, encoding="utf-8")

    nas.place = place
    assert fetch_jsonl_queue_records(cfg, dry_run=False, runner=nas) == ([REMOTE_ROW], ())
    assert modes == [0o700]


BROKEN_QUEUES = ['{"uuid": ', "[1]\n", "[" * 200_000]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("queue", [None, *BROKEN_QUEUES], ids=["missing", "cut", "list", "deep"])
def test_unusable_remote_queue_falls_back_to_the_local_one(
    tmp_path: Path, dry_run: bool, queue: str | None
) -> None:
    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    before = _files(tmp_path)
    records, warnings = fetch_jsonl_queue_records(cfg, dry_run=dry_run, runner=FakeNas(queue))
    assert records == [LOCAL_ROW]
    assert len(warnings) == 1
    assert _files(tmp_path) == before


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("error", [None, subprocess.TimeoutExpired("ssh", 1), OSError("no ssh")])
def test_offline_nas_falls_back_with_a_warning_free_of_private_data(
    tmp_path: Path, dry_run: bool, error: Exception | None
) -> None:
    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    before = _files(tmp_path)

    def broken(_cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert error is not None
        raise error

    runner = FakeNas(exit_code=255) if error is None else broken
    records, (warning,) = fetch_jsonl_queue_records(cfg, dry_run=dry_run, runner=runner)
    assert records == [LOCAL_ROW]
    assert "local" in warning
    for private in ("nas.example.invalid", "sync@", REMOTE, str(tmp_path)):
        assert private not in warning
    assert _files(tmp_path) == before


def test_offline_nas_without_a_local_queue_gives_no_records(tmp_path: Path) -> None:
    records, warnings = fetch_jsonl_queue_records(
        _config(tmp_path), dry_run=False, runner=FakeNas(exit_code=255)
    )
    assert (records, len(warnings)) == ([], 1)


def test_pulled_symlink_is_refused(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    local = _write_local_queue(cfg)
    secret = tmp_path / "secret.jsonl"
    secret.write_text(_jsonl(REMOTE_ROW), encoding="utf-8")
    nas = FakeNas("")
    nas.place = lambda target, _text: target.symlink_to(secret)
    records, warnings = fetch_jsonl_queue_records(cfg, dry_run=False, runner=nas)
    assert (records, len(warnings)) == ([LOCAL_ROW], 1)
    assert _queue(cfg).read_text(encoding="utf-8") == local


def test_build_rsync_cmd_pull_swaps_source_and_destination(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    local = tmp_path / "staged"
    cmd = build_rsync_cmd(cfg, local, f"{REMOTE}/q.jsonl", whole_file=True, pull=True)
    assert cmd[-3:] == ["--", f"sync@nas.example.invalid:{REMOTE}/q.jsonl", str(local)]


# --- Companion files ---


def _entry(op_hash: str, status: str, timestamp: float, **fields: Any) -> LedgerEntry:
    return LedgerEntry(uuid=U1, op_hash=op_hash, status=status, timestamp=timestamp, **fields)


PENDING = "pending_sqlite_visibility"
CONFIRMED = "confirmed_in_sqlite"


def _ledger(cfg: AppConfig) -> ProvenanceLedger:
    return ProvenanceLedger(cfg.state_dir)


def _save_snapshot(cfg: AppConfig, digest: str, *, favorite: bool = False) -> None:
    row = {
        "original_filename": "IMG_0001.heic",
        "date": "2026-12-23T10:00:00+00:00",
        "albums": ["Immich/Trips"],
        "keywords": ["immich:dog"],
        "favorite": favorite,
        "persons": ["Someone Private"],
    }
    (cfg.state_dir / "photos_snapshot.json").write_text(json.dumps({U1: row}), encoding="utf-8")
    (cfg.state_dir / "photos_snapshot.sha256").write_text(digest + "\n", encoding="utf-8")


def _push(cfg: AppConfig, nas: FakeNas, *, queue_uuids: int = 3) -> tuple[str, ...]:
    return push_queue_companions(cfg, _ledger(cfg), queue_uuids=queue_uuids, runner=nas)


def test_bridge_writes_hold_live_writes_and_completed_removals(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    ledger = _ledger(cfg)
    trips = {"albums_added": ("Immich/Trips",)}
    ledger.append_entries(
        [
            _entry("h-b", PENDING, 100.0, **trips),
            _entry("h-b", PENDING, 200.0, missed_cycles=1, **trips),
            _entry("h-b", CONFIRMED, 300.0, **trips),
            _entry("h-a", PENDING, 400.0, keywords_added=("immich:dog",)),
            _entry("h-bad", PENDING, 100.0, **trips),
            _entry("h-bad", "quarantined_unwritable", 200.0, **trips),
            _entry("h-seen", CONFIRMED, 500.0, **trips),
        ]
    )
    ledger.record_bridge_removals([(U2, "Immich/Old")], now_ts=600.0)
    ledger.record_bridge_removals([(U2, "Immich/Maybe")], status="intent", now_ts=600.0)
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    # A write keeps the time it was made, not the time a snapshot confirmed it.
    assert nas.rows(WRITES) == [
        {
            "uuid": U1,
            "op_hash": op_hash,
            "albums_added": albums,
            "keywords_added": keywords,
            "applied_at": applied_at,
        }
        for op_hash, albums, keywords, applied_at in (
            ("h-a", [], ["immich:dog"], "1970-01-01T00:06:40+00:00"),
            ("h-b", ["Immich/Trips"], [], "1970-01-01T00:01:40+00:00"),
            ("h-seen", ["Immich/Trips"], [], "1970-01-01T00:08:20+00:00"),
        )
    ] + [
        {
            "uuid": U2,
            "albums_removed": ["Immich/Old"],
            "applied_at": "1970-01-01T00:10:00+00:00",
        }
    ]
    first = nas.pushed[WRITES]
    assert _push(cfg, nas) == ()
    assert nas.pushed[WRITES] == first


def test_repeated_write_has_the_time_of_its_last_attempt(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _ledger(cfg).append_entries(
        [_entry("h", PENDING, 100.0), _entry("h", CONFIRMED, 200.0), _entry("h", PENDING, 300.0)]
    )
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    assert [row["applied_at"] for row in nas.rows(WRITES)] == ["1970-01-01T00:05:00+00:00"]


def test_ack_has_the_totals_of_the_saved_state(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    ledger = _ledger(cfg)
    ledger.save_json_state("applied_state.json", {U1: "h-1", U2: "h-2"})
    ledger.save_parked_writes({U1: {"h-3", "h-4"}})
    nas = FakeNas()
    with patch("cloudalbumsync.queue_sync.time.time", return_value=60.0):
        assert _push(cfg, nas, queue_uuids=7) == ()
    assert json.loads(nas.pushed[ACK]) == {
        "acked_at": "1970-01-01T00:01:00+00:00",
        "applied_total": 2,
        "missing_total": 1,
        "queue_uuids": 7,
    }


def test_snapshot_is_pushed_only_when_it_changed(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    assert nas.push_order == [WRITES, ACK]  # no snapshot saved yet

    _save_snapshot(cfg, "d1")
    nas.push_order.clear()
    assert _push(cfg, nas) == ()
    assert nas.push_order == [WRITES, ACK, SNAPSHOT, META]
    assert nas.rows(SNAPSHOT) == [
        {
            "uuid": U1,
            "original_filename": "IMG_0001.heic",
            "date": "2026-12-23T10:00:00+00:00",
            "albums": ["Immich/Trips"],
            "keywords": ["immich:dog"],
            "favorite": False,
        }
    ]
    meta = json.loads(nas.pushed[META])
    assert (meta["snapshot_sha256"], meta["photo_count"]) == ("d1", 1)

    nas.push_order.clear()
    assert _push(cfg, nas) == ()
    assert nas.push_order == [WRITES, ACK]

    _save_snapshot(cfg, "d2", favorite=True)
    nas.push_order.clear()
    assert _push(cfg, nas) == ()
    assert nas.push_order == [WRITES, ACK, SNAPSHOT, META]
    assert nas.rows(SNAPSHOT)[0]["favorite"] is True


def test_snapshot_is_pushed_again_to_another_folder(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _save_snapshot(cfg, "d1")
    assert _push(cfg, FakeNas()) == ()
    other = replace(cfg, nas=replace(cfg.nas, port=2222))
    nas = FakeNas()
    assert _push(other, nas) == ()
    assert SNAPSHOT in nas.pushed


@pytest.mark.parametrize("content", ["{bad", "[]", '{"destination": 1}'])
def test_damaged_sync_record_pushes_the_snapshot_again(tmp_path: Path, content: str) -> None:
    cfg = _config(tmp_path)
    _save_snapshot(cfg, "d1")
    (cfg.state_dir / "companion_sync.json").write_text(content, encoding="utf-8")
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    assert SNAPSHOT in nas.pushed


def test_damaged_snapshot_is_reported_and_never_pushed(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _save_snapshot(cfg, "d1")
    (cfg.state_dir / "photos_snapshot.json").write_text("{bad", encoding="utf-8")
    nas = FakeNas()
    assert len(_push(cfg, nas)) == 1
    assert nas.push_order == [WRITES, ACK]


def test_companions_are_staged_privately_and_cleaned_up(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _save_snapshot(cfg, "d1")
    before = set(os.listdir(cfg.state_dir))
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    assert nas.staged_modes == {0o600}
    assert set(os.listdir(cfg.state_dir)) - before == {"companion_sync.json"}
    assert stat.S_IMODE((cfg.state_dir / "companion_sync.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("failing", [WRITES, ACK, SNAPSHOT, META])
def test_failed_push_warns_and_is_tried_again(tmp_path: Path, failing: str) -> None:
    cfg = _config(tmp_path)
    _save_snapshot(cfg, "d1")
    nas = FakeNas()
    nas.fail_on = failing
    (warning,) = _push(cfg, nas)
    assert failing in warning
    assert "exit=23" in warning
    assert not (cfg.state_dir / "companion_sync.json").exists()
    assert not (cfg.state_dir / failing).exists()

    nas.fail_on = ""
    assert _push(cfg, nas) == ()
    assert set(nas.pushed) == {WRITES, ACK, SNAPSHOT, META}


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired("rsync", 1), OSError("private detail")]
)
def test_push_never_raises_and_stops_at_the_first_failure(tmp_path: Path, error: Exception) -> None:
    cfg = _config(tmp_path)
    calls: list[list[str]] = []

    def broken(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        raise error

    (warning,) = push_queue_companions(cfg, _ledger(cfg), queue_uuids=0, runner=broken)
    assert type(error).__name__ in warning
    assert "private detail" not in warning
    assert len(calls) == 1


# --- Bridge wiring ---


def _bridge(
    cfg: AppConfig, nas: FakeNas, *, dry_run: bool = False, **mocks: Any
) -> BridgeRunResult:
    apply = mocks.get("apply", {"return_value": (1, 0)})
    with (
        patch(CLI + "verify_system_photo_library"),
        patch(CLI + "check_photos_automation_tcc"),
        patch(CLI + "refresh_photos_snapshot", return_value=({}, True, True)),
        patch(CLI + "apply_jxa_batches", **apply),
        patch(CLI + "run_photokit_removals", return_value=0),
        patch(CLI + "fetch_jsonl_queue_records", partial(fetch_jsonl_queue_records, runner=nas)),
        patch(CLI + "push_queue_companions", partial(push_queue_companions, runner=nas)),
    ):
        return _run_bridge_phase(cfg, dry_run=dry_run)


def test_bridge_pulls_the_queue_and_pushes_the_companions(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    lower = REMOTE_ROW | {"uuid": U2.lower()}
    nas = FakeNas(_jsonl(REMOTE_ROW, lower, LOCAL_ROW, {"note": "no uuid"}))
    result = _bridge(cfg, nas)
    assert (result.status, result.ops_planned, result.warnings) == ("ok", 2, ())
    assert json.loads(nas.pushed[ACK])["queue_uuids"] == 2


def test_dry_run_bridge_only_reads_from_the_nas(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    nas = FakeNas(_jsonl(REMOTE_ROW))
    result = _bridge(cfg, nas, dry_run=True)
    assert (result.status, result.ops_planned) == ("dry_run", 1)
    assert [cmd[-1] for cmd in nas.commands] == [
        f"head -c {MAX_REMOTE_QUEUE_BYTES + 1} {REMOTE}/queue.jsonl",
    ]
    assert not _queue(cfg).parent.exists()


@pytest.mark.parametrize("dry_run", [True, False])
def test_offline_bridge_run_succeeds_with_warnings(tmp_path: Path, dry_run: bool) -> None:
    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    result = _bridge(cfg, FakeNas(exit_code=255), dry_run=dry_run)
    assert (result.status, result.ops_planned) == ("dry_run" if dry_run else "ok", 1)
    assert len(result.warnings) == (1 if dry_run else 2)


def test_bridge_without_remote_sync_dir_never_contacts_the_nas(tmp_path: Path) -> None:
    cfg = _config(tmp_path, remote="")
    _write_local_queue(cfg)
    nas = FakeNas()
    assert _bridge(cfg, nas).warnings == ()
    assert nas.commands == []


def test_failed_photos_write_is_not_acknowledged(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    nas = FakeNas(_jsonl(REMOTE_ROW))
    with pytest.raises(MetadataBridgeError):
        _bridge(cfg, nas, apply={"side_effect": MetadataBridgeError("JXA failed")})
    assert nas.pushed == {}


def test_valid_empty_snapshot_is_pushed_with_zero_count(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    (cfg.state_dir / "photos_snapshot.json").write_text("{}", encoding="utf-8")
    (cfg.state_dir / "photos_snapshot.sha256").write_text("d-empty\n", encoding="utf-8")
    nas = FakeNas()
    assert _push(cfg, nas) == ()
    assert nas.pushed[SNAPSHOT] == ""
    meta = json.loads(nas.pushed[META])
    assert (meta["snapshot_sha256"], meta["photo_count"]) == ("d-empty", 0)


def test_oversized_staged_queue_line_falls_back_via_streaming(tmp_path: Path) -> None:
    from cloudalbumsync._safe_io import DEFAULT_MAX_LINE_BYTES, PinnedDir

    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    huge = '{"uuid":"' + ("x" * (DEFAULT_MAX_LINE_BYTES + 16)) + '"}\n'
    with patch.object(PinnedDir, "read_text", side_effect=AssertionError("must stream")):
        records, warnings = fetch_jsonl_queue_records(cfg, dry_run=False, runner=FakeNas(huge))
    assert records == [LOCAL_ROW]
    assert len(warnings) == 1


def test_dry_run_rejects_oversized_remote_queue(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    _write_local_queue(cfg)
    huge = "x" * (MAX_REMOTE_QUEUE_BYTES + 1)
    records, warnings = fetch_jsonl_queue_records(cfg, dry_run=True, runner=FakeNas(huge))
    assert records == [LOCAL_ROW]
    assert len(warnings) == 1


def test_live_pull_rejects_oversized_multi_line_remote_queue(tmp_path: Path) -> None:
    from cloudalbumsync import queue_sync

    cfg = _config(tmp_path)
    local = _write_local_queue(cfg)
    lines = _jsonl(*[REMOTE_ROW for _ in range(10)])
    assert len(lines.encode("utf-8")) > 256
    with patch.object(queue_sync, "MAX_REMOTE_QUEUE_BYTES", 256):
        records, warnings = fetch_jsonl_queue_records(cfg, dry_run=False, runner=FakeNas(lines))
    assert records == [LOCAL_ROW]
    assert len(warnings) == 1
    assert _queue(cfg).read_text(encoding="utf-8") == local


def test_profile_isolation_checks_remote_sync_dir(tmp_path: Path) -> None:
    from cloudalbumsync.profiles import _find_conflicts

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _config(tmp_path / "a", remote=REMOTE)
    b = replace(
        _config(tmp_path / "b", remote=REMOTE),
        profile="other",
        nas=replace(a.nas, remote_path="/volume1/other-photos"),
        immich=replace(
            a.immich, queue_path=tmp_path / "b" / "queue" / "other.jsonl", remote_sync_dir=REMOTE
        ),
    )
    conflicts = _find_conflicts(a, b)
    assert [(c.setting, c.other_setting) for c in conflicts] == [
        ("immich.remote_sync_dir", "immich.remote_sync_dir")
    ]
    c_cfg = replace(b, immich=replace(b.immich, remote_sync_dir="/volume1/photos/sub"))
    assert [(c.setting, c.other_setting) for c in _find_conflicts(a, c_cfg)] == [
        ("nas.remote_path", "immich.remote_sync_dir")
    ]
