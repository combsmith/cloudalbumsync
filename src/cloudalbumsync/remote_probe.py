"""Opt-in, read-only NAS probe: reachability, identity marker, free space, archive sample.

Every remote command goes through `run_remote_readonly`, which refuses any program outside
`READ_ONLY_PROGRAMS` and draws its timeout from a shared `ProbeBudget`. Probe results carry
only a fixed state vocabulary, counts, and a few example relpaths; host, user, remote path, and
raw stderr never leave this module.
"""

from __future__ import annotations

import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime

from ._safe_io import validate_remote_posix_path
from .exceptions import CloudAlbumSyncError, RemoteCommandNotAllowedError
from .models import AppConfig, RemoteDriftResult, RemoteProbeResult
from .remote_sample import (
    STAT_TEMPLATES,
    StatReply,
    batch_paths,
    is_sendable_relpath,
    parse_stat_reply,
    select_files,
    summarize_drift,
)
from .sync_db import SyncStateStore
from .transfer import (
    build_ssh_cmd,
    capture_spool_manifest,
    parse_remote_marker,
    remote_marker_path,
)

PROBE_BUDGET_SECONDS = 20.0
CALL_TIMEOUT_SECONDS = 12.0
SSH_FAILURE_EXIT = 255
READ_ONLY_PROGRAMS: frozenset[str] = frozenset({"test", "cat", "df", "uname", "stat"})
PROBE_STATES: tuple[str, ...] = (
    "ok",
    "offline",
    "auth_failed",
    "path_missing",
    "marker_missing",
    "marker_mismatch",
    "marker_corrupt",
    "unknown",
)
_AUTH_FAILURE_MARKERS: tuple[str, ...] = (
    "permission denied",
    "authentication failed",
    "too many authentication failures",
    "no supported authentication methods",
    "host key verification failed",
    "remote host identification has changed",
    "host key is known",
    "no matching host key",
)

Runner = Callable[..., subprocess.CompletedProcess[str]]
Clock = Callable[[], float]


class ProbeBudget:
    """Wall-clock budget shared by every SSH call in one probe."""

    def __init__(
        self,
        total_seconds: float = PROBE_BUDGET_SECONDS,
        *,
        clock: Clock = time.monotonic,
        max_call_seconds: float = CALL_TIMEOUT_SECONDS,
    ) -> None:
        self._clock = clock
        self._deadline = clock() + total_seconds
        self._max_call = max_call_seconds

    def remaining(self) -> float:
        return max(0.0, self._deadline - self._clock())

    @property
    def spent(self) -> bool:
        return self.remaining() <= 0.0

    def call_timeout(self) -> float:
        """Timeout for the next call: the per-call cap, clipped to what is left."""
        return min(self._max_call, self.remaining())


@dataclass(frozen=True)
class RemoteCallResult:
    """Outcome of one allow-listed remote call.

    `status` is `completed`, `timeout`, `skipped` (budget spent), or `failed_to_start`.
    """

    status: str
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""

    def as_completed(self) -> subprocess.CompletedProcess[str]:
        rc = SSH_FAILURE_EXIT if self.returncode is None else self.returncode
        return subprocess.CompletedProcess([], rc, self.stdout, self.stderr)


def run_remote_readonly(
    config: AppConfig,
    remote_argv: list[str],
    *,
    budget: ProbeBudget,
    runner: Runner | None = None,
) -> RemoteCallResult:
    """Run one read-only remote command over hardened SSH within the shared budget."""
    if not remote_argv or remote_argv[0] not in READ_ONLY_PROGRAMS:
        program = remote_argv[0] if remote_argv else "<empty>"
        raise RemoteCommandNotAllowedError(f"Remote program not allowed in probe: {program!r}")
    timeout = budget.call_timeout()
    if timeout <= 0.0:
        return RemoteCallResult(status="skipped")
    try:
        cmd = build_ssh_cmd(config, remote_argv)
    except CloudAlbumSyncError:
        return RemoteCallResult(status="failed_to_start")
    run = runner or subprocess.run
    try:
        res = run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",  # file names on the NAS need not be valid UTF-8
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RemoteCallResult(status="timeout")
    except OSError:
        return RemoteCallResult(status="failed_to_start")
    return RemoteCallResult(
        status="completed",
        returncode=res.returncode,
        stdout=res.stdout or "",
        stderr=res.stderr or "",
    )


def classify_ssh_failure(stderr: str) -> str:
    """Map SSH exit-255 stderr to `auth_failed` or `offline`; the text itself is dropped."""
    lowered = stderr.lower()
    if any(marker in lowered for marker in _AUTH_FAILURE_MARKERS):
        return "auth_failed"
    return "offline"


def parse_df_available_bytes(stdout: str) -> int | None:
    """Parse the POSIX `df -Pk` Available column (KiB) into bytes."""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    fields = lines[-1].split()
    if len(fields) < 6:
        return None
    try:
        kib = int(fields[3])
    except ValueError:
        return None
    return kib * 1024 if kib >= 0 else None


def _marker_state(call: RemoteCallResult, expected_uuid: str | None) -> str:
    marker = parse_remote_marker(call.as_completed())
    if marker.state == "missing":
        return "marker_missing"
    if marker.state in ("corrupt", "unidentified"):
        return "marker_corrupt"
    if marker.state != "present" or not expected_uuid:
        return "unknown"
    return "ok" if marker.library_uuid == expected_uuid else "marker_mismatch"


class _Probe:
    def __init__(self, config: AppConfig, budget: ProbeBudget, runner: Runner | None) -> None:
        self.config = config
        self.budget = budget
        self.runner = runner
        self.commands_run = 0
        self.partial = False

    def call(self, argv: list[str]) -> RemoteCallResult:
        res = run_remote_readonly(self.config, argv, budget=self.budget, runner=self.runner)
        if res.status == "skipped":
            self.partial = True
        elif res.status != "failed_to_start":
            self.commands_run += 1
        return res

    def result(
        self, state: str, *, reachable: bool, free_bytes: int | None = None
    ) -> RemoteProbeResult:
        return RemoteProbeResult(
            state=state,
            reachable=reachable,
            partial=self.partial,
            free_bytes=free_bytes,
            commands_run=self.commands_run,
        )


def _first_call_state(call: RemoteCallResult) -> str | None:
    """State for a failed `test -d`, or None when the remote directory exists."""
    if call.status == "timeout":
        return "offline"
    if call.status == "failed_to_start":
        return "unknown"
    if call.returncode == 0:
        return None
    if call.returncode == SSH_FAILURE_EXIT:
        return classify_ssh_failure(call.stderr)
    return "path_missing" if call.returncode == 1 else "unknown"


def _detect_stat_template(probe: _Probe) -> tuple[str, ...] | None:
    """Fixed `stat` template for the remote system, or None when it is not recognised."""
    call = probe.call(["uname", "-s"])
    if call.status == "timeout":
        probe.partial = True
    return STAT_TEMPLATES.get(call.stdout.strip()) if call.returncode == 0 else None


def _stat_files(probe: _Probe, remote_dir: str, relpaths: Sequence[str]) -> StatReply:
    """Ask the NAS about each sendable relpath; stop at the first call that fails outright."""
    base = remote_dir.rstrip("/")
    by_path = {f"{base}/{rel}": rel for rel in relpaths if is_sendable_relpath(rel)}
    template = _detect_stat_template(probe) if by_path else None
    if template is None:
        return StatReply(sizes={}, missing=frozenset())
    sizes: dict[str, int] = {}
    missing: set[str] = set()
    for batch in batch_paths(template, by_path):
        call = probe.call([*template, *batch])
        if call.status == "timeout":
            probe.partial = True
        if call.status != "completed" or call.returncode == SSH_FAILURE_EXIT:
            break
        # Any absent path makes `stat` exit non-zero, so the output decides, not the exit code.
        reply = parse_stat_reply(call.stdout, call.stderr, set(batch))
        sizes.update({by_path[path]: size for path, size in reply.sizes.items()})
        missing.update(by_path[path] for path in reply.missing)
    return StatReply(sizes=sizes, missing=frozenset(missing))


def _check_sample(
    probe: _Probe, remote_dir: str, library_uuid: str, day: date
) -> RemoteDriftResult | None:
    """Compare this week's sample with the NAS; None when there is nothing to compare."""
    store = SyncStateStore(probe.config.state_dir, read_only=True)
    try:
        assets = store.list_synced().values()
        baselines = {rel: e.st_size for rel, e in store.list_file_expectations().items()}
    except (sqlite3.Error, ValueError, TypeError):
        return RemoteDriftResult(state="unknown")
    spooled = capture_spool_manifest(probe.config.spool.dir)
    relpaths = select_files(assets, library_uuid, day, spooled)
    if not relpaths:
        return None
    return summarize_drift(relpaths, _stat_files(probe, remote_dir, relpaths), baselines)


def probe_remote(
    config: AppConfig,
    expected_library_uuid: str | None,
    *,
    runner: Runner | None = None,
    clock: Clock = time.monotonic,
    now_ts: float | None = None,
) -> RemoteProbeResult:
    """Probe NAS reachability, `.cas-library.json` identity, and free space (read-only).

    When the state is `ok`, also compare the sample for `now_ts`'s ISO week (UTC) with the NAS.
    """
    try:
        remote_dir = validate_remote_posix_path(config.nas.remote_path)
        marker_path = remote_marker_path(remote_dir)
    except CloudAlbumSyncError:
        return RemoteProbeResult(state="unknown", reachable=False)
    probe = _Probe(config, ProbeBudget(clock=clock), runner)

    first = probe.call(["test", "-d", remote_dir])
    first_state = _first_call_state(first)
    if first_state is not None:
        reachable = first.status == "completed" and first.returncode != SSH_FAILURE_EXIT
        return probe.result(first_state, reachable=reachable)

    cat = probe.call(["cat", marker_path])
    if cat.status != "completed":
        probe.partial = probe.partial or cat.status == "timeout"
        return probe.result("unknown", reachable=True)
    if cat.returncode == SSH_FAILURE_EXIT:
        return probe.result(classify_ssh_failure(cat.stderr), reachable=False)
    state = _marker_state(cat, expected_library_uuid)

    df = probe.call(["df", "-Pk", remote_dir])
    if df.status == "timeout":
        probe.partial = True
    free = parse_df_available_bytes(df.stdout) if df.returncode == 0 else None
    drift: RemoteDriftResult | None = None
    if state == "ok" and expected_library_uuid:
        day = datetime.fromtimestamp(time.time() if now_ts is None else now_ts, UTC).date()
        drift = _check_sample(probe, remote_dir, expected_library_uuid, day)
    return replace(probe.result(state, reachable=True, free_bytes=free), drift=drift)
