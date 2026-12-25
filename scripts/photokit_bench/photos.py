"""Runs the Swift program and the JXA scripts, and watches `Photos.sqlite` for the writes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cloudalbumsync._safe_io import PinnedDir, resolve_trusted_binary
from cloudalbumsync.canary import open_photos_sqlite_readonly
from cloudalbumsync.exceptions import CanaryFailedError, TCCPermissionError
from cloudalbumsync.models import WritebackOperation
from cloudalbumsync.photos_jxa import JXA_APPLY_SCRIPT

from .core import CONFIRM_FLAG, BenchError, Json, Operation, Outcome

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

SWIFT_SOURCE = Path(__file__).with_name("PhotoKitBench.swift")
MISSING_ASSET_ID = "00000000-0000-4000-8000-000000000000/L0/001"
JXA_TIMEOUT_S = 300  # Same limit as the shipped bridge.
HELPER_TIMEOUT_S = 3600
POLL_INTERVAL_S = 0.1
VISIBILITY_TIMEOUT_S = 120.0
# Exit codes of the Swift program that mean "nothing was attempted".
REFUSED_EXIT_CODES = frozenset({2, 3, 4})
_ERROR_NUMBER_RE = re.compile(r"\((-?\d+)\)")
_ALBUM_ASSETS_RE = re.compile(r"Z_(\d+)ASSETS")

INFO_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key>
    <string>com.combsmith.cloudalbumsync.photokit-bench</string>
    <key>NSPhotoLibraryUsageDescription</key>
    <string>The CloudAlbumSync benchmark writes test albums to a disposable library.</string>
</dict>
</plist>
"""

# Reads only. Folders are walked because `photos.albums` may list top-level albums only;
# `in_app_list` records whether it listed the album.
JXA_ALBUMS_SCRIPT = r"""
function listAlbums(photos) {
  var rows = [], byId = Object.create(null);
  function add(collection, inFolder, inAppList) {
    var ids = collection.id() || [], names = collection.name() || [];
    if (ids.length !== names.length) { throw new Error("Photos albums changed during listing"); }
    ids.forEach(function (id, i) {
      if (!byId[id]) {
        byId[id] = {
          id: String(id), title: String(names[i]), in_folder: inFolder, in_app_list: false
        };
        rows.push(byId[id]);
      }
      byId[id].in_app_list = byId[id].in_app_list || inAppList;
    });
  }
  function walk(folder) {
    add(folder.albums, true, false);
    folder.folders().forEach(walk);
  }
  photos.folders().forEach(walk);
  add(photos.albums, false, true);
  return rows;
}

function run() { return JSON.stringify(listAlbums(Application("Photos"))); }
""".strip()


# --- Processes -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """`failure` is empty, `crash:SIGNAL`, `exit:CODE` or `timeout`."""

    stdout: str
    stderr: str
    failure: str
    returncode: int | None
    seconds: float


def _as_text(value: str | bytes | None) -> str:
    # `TimeoutExpired` carries bytes even when the process was started in text mode.
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""


def _failure_name(returncode: int) -> str:
    if returncode >= 0:
        return f"exit:{returncode}" if returncode else ""
    try:
        return f"crash:{signal.Signals(-returncode).name}"
    except ValueError:
        return f"crash:{-returncode}"


def execute(
    runner: Runner, cmd: list[str], *, timeout: float, stdin: str | None = None
) -> ProcessResult:
    """Run a command and report how it ended; the time includes process start."""
    source: dict[str, Any] = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    started = time.monotonic()
    try:
        proc = runner(
            cmd, capture_output=True, text=True, timeout=timeout, check=False, shell=False, **source
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.monotonic() - started
        return ProcessResult(_as_text(exc.stdout), _as_text(exc.stderr), "timeout", None, elapsed)
    return ProcessResult(
        proc.stdout,
        proc.stderr,
        _failure_name(proc.returncode),
        proc.returncode,
        time.monotonic() - started,
    )


def _require_success(result: ProcessResult, what: str) -> str:
    if result.failure:
        raise BenchError(f"{what} failed ({result.failure}): {result.stderr.strip()[:300]}")
    return result.stdout


# --- Swift program ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Helper:
    """The compiled Swift program; `work_dir` holds short-lived payload files."""

    binary: Path
    work_dir: Path
    runner: Runner

    def run(
        self, command: str, payload: object = None, *, flags: Sequence[str] = ()
    ) -> ProcessResult:
        cmd = [str(self.binary), command]
        if payload is None:
            return execute(self.runner, [*cmd, *flags], timeout=HELPER_TIMEOUT_S)
        return self.with_payload(
            payload,
            lambda path: execute(self.runner, [*cmd, str(path), *flags], timeout=HELPER_TIMEOUT_S),
        )

    def change(self, command: str, payload: object) -> ProcessResult:
        """Run a command that changes the library; a refusal by the program is an error."""
        result = self.run(command, payload, flags=(CONFIRM_FLAG,))
        if result.returncode in REFUSED_EXIT_CODES:
            _require_success(result, f"Swift program `{command}`")
        return result

    def require_change(self, command: str, payload: object) -> str:
        return _require_success(self.change(command, payload), f"Swift program `{command}`")

    def query(self, command: str, *, flags: Sequence[str] = ()) -> Any:
        """Return the JSON printed by a read-only command."""
        result = self.run(command, flags=flags)
        output = _require_success(result, f"Swift program `{command}`")
        try:
            return json.loads(output)
        except ValueError as exc:
            raise BenchError(f"Swift program `{command}` printed invalid JSON") from exc

    def check_library(self) -> None:
        self.query("check-library")

    def with_payload(
        self, payload: object, action: Callable[[Path], ProcessResult]
    ) -> ProcessResult:
        name = f".payload-{os.getpid()}.json"
        with PinnedDir(self.work_dir) as pinned:
            path = pinned.write_atomic(name, json.dumps(payload), mode=0o600)
            try:
                return action(path)
            finally:
                pinned.unlink(name)


def compile_helper(work_dir: Path, runner: Runner) -> Helper:
    """Compile the Swift program into `work_dir/bin`, once per source version."""
    source = SWIFT_SOURCE.read_bytes()
    digest = hashlib.sha256(source + INFO_PLIST.encode()).hexdigest()[:12]
    bin_dir = work_dir / "bin"
    binary = bin_dir / f"cas-photokit-bench-{digest}"
    if not binary.exists():
        swiftc = resolve_trusted_binary("swiftc")
        with PinnedDir(bin_dir, create=True) as pinned:
            plist = pinned.write_atomic(f"{digest}.Info.plist", INFO_PLIST)
        # Without an embedded usage description macOS ends the program when it asks for access.
        section = ("-sectcreate", "__TEXT", "__info_plist", str(plist))
        linker = [arg for value in section for arg in ("-Xlinker", value)]
        cmd = [swiftc, "-warnings-as-errors", str(SWIFT_SOURCE), *linker, "-o", str(binary)]
        _require_success(execute(runner, cmd, timeout=300), "swiftc")
    return Helper(binary, work_dir, runner)


# --- Writes ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WriteBatch:
    """Outcomes in the order of the operations, and the run time of all processes used."""

    outcomes: list[Outcome]
    process_s: float


def json_lines(text: str) -> list[Json]:
    """Parse JSON lines; a crash can cut off the last one, which is then dropped."""
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def write_with_photokit(
    helper: Helper,
    kind: str,
    ops: Sequence[Operation],
    *,
    ops_per_call: int,
    include_hidden: bool = False,
) -> WriteBatch:
    """Apply all operations in one process, with `ops_per_call` changes per transaction."""
    payload = {
        "kind": kind,
        "per_transaction": ops_per_call,
        "include_hidden": include_hidden,
        "ops": [
            {"asset_id": op.asset_id, "album_title": op.album_title, "album_id": op.album_id}
            for op in ops
        ],
    }
    result = helper.change("write", payload)
    outcomes = [Outcome(None, result.failure or "no_result")] * len(ops)
    for row in json_lines(result.stdout):
        if row["status"] == "ok":
            outcomes[row["index"]] = Outcome(float(row["ms"]))
        else:
            outcomes[row["index"]] = Outcome(None, str(row["error"]))
    return WriteBatch(outcomes, result.seconds)


def _jxa_error_type(row: Json) -> str:
    if row.get("status") == "missing":
        return "missing"
    text = str(row.get("error", "error"))
    number = _ERROR_NUMBER_RE.search(text)
    return f"jxa:{number[1] if number else text[:80]}"


def _jxa_outcome(op: Operation, row: Json | None) -> Outcome:
    if row is None:
        return Outcome(None, "no_result")
    if row.get("status") != "ok":
        return Outcome(None, _jxa_error_type(row))
    album_id = str(row.get("album_ids", {}).get(op.album_title, ""))
    return Outcome(float(row["elapsed_ms"]), album_id=album_id)


def _is_automation_denial(result: ProcessResult) -> bool:
    return "-1743" in result.stderr or "not authorized" in result.stderr.lower()


def _run_jxa_batch(helper: Helper, osascript: str, ops: Sequence[Operation]) -> WriteBatch:
    payload = [
        WritebackOperation(
            uuid=op.uuid,
            op_hash="bench",
            albums_to_add=(op.album_title,) if op.album_title else (),
            favorite=None if op.album_title else True,
        ).to_dict()
        for op in ops
    ]
    result = helper.with_payload(
        payload,
        lambda path: execute(
            helper.runner,
            [osascript, "-l", "JavaScript", "-", str(path)],
            timeout=JXA_TIMEOUT_S,
            stdin=JXA_APPLY_SCRIPT,
        ),
    )
    if _is_automation_denial(result):
        raise BenchError("Automation access to Photos was denied (-1743).")
    failure = result.failure
    rows: dict[str, Json] = {}
    if not failure:
        try:
            rows = {str(row["uuid"]): row for row in json.loads(result.stdout)}
        except (ValueError, TypeError, KeyError):
            failure = "invalid_output"
    if failure:
        return WriteBatch([Outcome(None, failure)] * len(ops), result.seconds)
    return WriteBatch([_jxa_outcome(op, rows.get(op.uuid)) for op in ops], result.seconds)


def write_with_jxa(
    helper: Helper, kind: str, ops: Sequence[Operation], *, ops_per_call: int
) -> WriteBatch:
    """Apply operations through the shipped script, one process per batch as in the bridge.

    The Swift program checks the library again before every batch, outside the measured time.
    The script derives the kind of write from the operation, so `kind` is not needed here.
    """
    del kind
    osascript = resolve_trusted_binary("osascript")
    outcomes: list[Outcome] = []
    seconds = 0.0
    for start in range(0, len(ops), ops_per_call):
        helper.check_library()
        batch = _run_jxa_batch(helper, osascript, ops[start : start + ops_per_call])
        outcomes += batch.outcomes
        seconds += batch.process_s
    return WriteBatch(outcomes, seconds)


def photos_pid(runner: Runner) -> str:
    """Return the process id of this user's Photos app, or an empty string."""
    cmd = [resolve_trusted_binary("pgrep"), "-x", "-U", str(os.getuid()), "Photos"]
    return execute(runner, cmd, timeout=10).stdout.strip()


def start_photos(runner: Runner) -> None:
    """Start Photos if needed; a failure shows up in the write that follows."""
    cmd = [resolve_trusted_binary("osascript"), "-l", "JavaScript", "-"]
    execute(runner, cmd, timeout=JXA_TIMEOUT_S, stdin=JXA_ALBUMS_SCRIPT)


def list_jxa_albums(runner: Runner) -> list[Json]:
    cmd = [resolve_trusted_binary("osascript"), "-l", "JavaScript", "-"]
    result = execute(runner, cmd, timeout=JXA_TIMEOUT_S, stdin=JXA_ALBUMS_SCRIPT)
    rows: list[Json] = json.loads(_require_success(result, "JXA album listing"))
    return rows


# --- Photos.sqlite -----------------------------------------------------------------------------


def favorite_uuids(conn: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in conn.execute("SELECT ZUUID FROM ZASSET WHERE ZFAVORITE = 1")}


def album_members(conn: sqlite3.Connection, prefix: str) -> set[tuple[str, str]]:
    """Return (album title, asset UUID) for albums whose title starts with `prefix`."""
    members: set[tuple[str, str]] = set()
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    for (table,) in tables:
        match = _ALBUM_ASSETS_RE.fullmatch(str(table))
        if match is None:
            continue
        # The entity number differs by macOS release; it is digits only, so it is safe in SQL.
        members.update(
            conn.execute(
                f"SELECT g.ZTITLE, a.ZUUID FROM {table} j "
                f"JOIN ZGENERICALBUM g ON g.Z_PK = j.Z_{match[1]}ALBUMS "
                "JOIN ZASSET a ON a.Z_PK = j.Z_3ASSETS WHERE substr(g.ZTITLE, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchall()
        )
    return members


def wait_until_visible(
    library: Path, is_visible: Callable[[sqlite3.Connection], bool]
) -> float | None:
    """Return the seconds until `is_visible` holds in `Photos.sqlite`, or None on timeout."""
    started = time.monotonic()
    while True:
        try:
            with open_photos_sqlite_readonly(library) as conn:
                if is_visible(conn):
                    return round(time.monotonic() - started, 3)
        except TCCPermissionError:
            raise
        except (CanaryFailedError, sqlite3.OperationalError):
            pass  # The database can change while it is copied or read; the next poll retries.
        if time.monotonic() - started >= VISIBILITY_TIMEOUT_S:
            return None
        time.sleep(POLL_INTERVAL_S)
