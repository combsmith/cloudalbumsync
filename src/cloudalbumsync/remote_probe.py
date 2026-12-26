"""Opt-in, read-only NAS probe: reachability, identity marker, free space, archive sample.

Every remote command goes through `run_remote_readonly`, which refuses any program outside
`READ_ONLY_PROGRAMS` and draws its timeout from a shared `ProbeBudget`. Probe results carry
only a fixed state vocabulary, counts, and a few example relpaths; host, user, remote path, and
raw stderr never leave this module.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from ._safe_io import PinnedDir, is_count, is_timestamp, validate_remote_posix_path
from .exceptions import CloudAlbumSyncError, RemoteCommandNotAllowedError, UnsafePathError
from .models import (
    AppConfig,
    FileExpectation,
    RemoteDriftResult,
    RemoteProbeResult,
    SidecarCheckResult,
)
from .remote_sample import (
    HASH_TEMPLATES,
    STAT_TEMPLATES,
    SidecarVerdicts,
    StatReply,
    batch_paths,
    is_sendable_relpath,
    is_sidecar,
    parse_hash_reply,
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
TOOL_MISSING_EXIT = 127
READ_ONLY_PROGRAMS: frozenset[str] = frozenset(
    {"test", "cat", "df", "uname", "stat", "sha256sum", "sha256"}
)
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
REMOTE_PROBE_FILE = "remote_probe.json"
MAX_SAVED_PROBE_BYTES = 64 * 1024
# Tuples, not sets: membership tests must not raise on unhashable values in a corrupt record.
_DRIFT_STATES = ("ok", "drift", "unknown")
_SIDECAR_STATES = ("ok", "changed", "unknown", "not_available")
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


def marker_state(call: RemoteCallResult, expected_uuid: str | None) -> str:
    """Classify the reply to `cat <marker>` with a state from `PROBE_STATES`."""
    marker = parse_remote_marker(call.as_completed())
    if marker.state == "missing":
        return "marker_missing"
    if marker.state in ("corrupt", "unidentified"):
        return "marker_corrupt"
    if marker.state != "present" or not expected_uuid:
        return "unknown"
    return "ok" if marker.library_uuid == expected_uuid else "marker_mismatch"


class Probe:
    """Read-only calls that share one budget, with a record of what was run."""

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


def first_call_state(call: RemoteCallResult) -> str | None:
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


def detect_system(probe: Probe) -> str:
    """Remote `uname -s`, or an empty string when it cannot be read."""
    call = probe.call(["uname", "-s"])
    if call.status == "timeout":
        probe.partial = True
    return call.stdout.strip() if call.returncode == 0 else ""


def _batched_calls(
    probe: Probe, template: Sequence[str], paths: Iterable[str]
) -> Iterator[tuple[list[str], RemoteCallResult]]:
    """Run `template` over `paths` in batches; stop at the first call that fails outright."""
    for batch in batch_paths(template, paths):
        call = probe.call([*template, *batch])
        if call.status == "timeout":
            probe.partial = True
        if call.status != "completed" or call.returncode == SSH_FAILURE_EXIT:
            return
        yield batch, call


def stat_files(probe: Probe, system: str, by_path: Mapping[str, str]) -> StatReply:
    """Ask the NAS for the size of each file; `by_path` maps remote paths to relpaths."""
    sizes: dict[str, int] = {}
    missing: set[str] = set()
    template = STAT_TEMPLATES.get(system)
    if template is not None:
        for batch, call in _batched_calls(probe, template, by_path):
            # Any absent path makes `stat` exit non-zero, so the output decides, not the exit code.
            reply = parse_stat_reply(call.stdout, call.stderr, set(batch))
            sizes.update({by_path[path]: size for path, size in reply.sizes.items()})
            missing.update(by_path[path] for path in reply.missing)
    return StatReply(sizes=sizes, missing=frozenset(missing))


def _hash_files(probe: Probe, system: str, by_path: Mapping[str, str]) -> dict[str, str]:
    """SHA-256 by relpath for every file the NAS could hash; empty without a supported tool."""
    hashes: dict[str, str] = {}
    template = HASH_TEMPLATES.get(system)
    if template is not None:
        for batch, call in _batched_calls(probe, template, by_path):
            if call.returncode == TOOL_MISSING_EXIT:
                break
            reply = parse_hash_reply(call.stdout, set(batch))
            hashes.update({by_path[path]: digest for path, digest in reply.items()})
    return hashes


def _replaced_since(
    config: AppConfig,
    store: SyncStateStore,
    baselines: Mapping[str, FileExpectation],
    suspects: Iterable[str],
) -> frozenset[str]:
    """Suspects that were exported or transferred again after `baselines` was read."""
    # Spool first: `cas flush` commits the new baseline before it prunes the spool file, so a
    # file already gone from the spool is certain to show its new baseline below.
    spooled = capture_spool_manifest(config.spool.dir)
    latest = store.list_file_expectations()
    return frozenset(
        rel for rel in suspects if rel in spooled or latest.get(rel) != baselines.get(rel)
    )


def _check_sidecars(
    probe: Probe,
    store: SyncStateStore,
    system: str,
    by_path: Mapping[str, str],
    sizes: Mapping[str, int],
    baselines: Mapping[str, FileExpectation],
) -> SidecarVerdicts:
    """Hash sampled sidecars present on the NAS and re-check every mismatch before reporting."""
    sidecars = {rel: e for rel, e in baselines.items() if is_sidecar(rel)}
    recorded = {rel: e.xmp_sha256 for rel, e in sidecars.items() if e.xmp_sha256}
    to_hash = {path: rel for path, rel in by_path.items() if rel in recorded and rel in sizes}
    hashes = _hash_files(probe, system, to_hash)
    matched = frozenset(rel for rel, digest in hashes.items() if digest == recorded[rel])
    differing = hashes.keys() - matched
    resized = {rel for rel, e in sidecars.items() if sizes.get(rel, e.st_size) != e.st_size}
    verdicts = SidecarVerdicts(recorded=frozenset(recorded), matched=matched)
    suspects = differing | (resized - matched)
    if not suspects:
        return verdicts
    try:
        replaced = _replaced_since(probe.config, store, baselines, suspects)
    except (sqlite3.Error, ValueError, TypeError):
        return verdicts  # unconfirmed changes stay "not verified"
    return replace(verdicts, changed=frozenset(differing - replaced), replaced=replaced)


def _check_sample(
    probe: Probe, remote_dir: str, library_uuid: str, day: date
) -> RemoteDriftResult | None:
    """Compare this week's sample with the NAS; None when there is nothing to compare."""
    store = SyncStateStore(probe.config.state_dir, read_only=True)
    try:
        assets = store.list_synced().values()
        expectations = store.list_file_expectations()
    except (sqlite3.Error, ValueError, TypeError):
        return RemoteDriftResult(state="unknown")
    spooled = capture_spool_manifest(probe.config.spool.dir)
    relpaths = select_files(assets, library_uuid, day, spooled)
    if not relpaths:
        return None
    baselines = {rel: expectations[rel] for rel in relpaths if rel in expectations}
    base = remote_dir.rstrip("/")
    by_path = {f"{base}/{rel}": rel for rel in relpaths if is_sendable_relpath(rel)}
    system = detect_system(probe) if by_path else ""
    reply = stat_files(probe, system, by_path)
    sidecars = _check_sidecars(probe, store, system, by_path, reply.sizes, baselines)
    recorded_sizes = {rel: e.st_size for rel, e in baselines.items()}
    return summarize_drift(relpaths, reply, recorded_sizes, sidecars)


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
    probe = Probe(config, ProbeBudget(clock=clock), runner)

    first = probe.call(["test", "-d", remote_dir])
    first_state = first_call_state(first)
    if first_state is not None:
        reachable = first.status == "completed" and first.returncode != SSH_FAILURE_EXIT
        return probe.result(first_state, reachable=reachable)

    cat = probe.call(["cat", marker_path])
    if cat.status != "completed":
        probe.partial = probe.partial or cat.status == "timeout"
        return probe.result("unknown", reachable=True)
    if cat.returncode == SSH_FAILURE_EXIT:
        return probe.result(classify_ssh_failure(cat.stderr), reachable=False)
    state = marker_state(cat, expected_library_uuid)

    df = probe.call(["df", "-Pk", remote_dir])
    if df.status == "timeout":
        probe.partial = True
    free = parse_df_available_bytes(df.stdout) if df.returncode == 0 else None
    drift: RemoteDriftResult | None = None
    if state == "ok" and expected_library_uuid:
        day = datetime.fromtimestamp(time.time() if now_ts is None else now_ts, UTC).date()
        drift = _check_sample(probe, remote_dir, expected_library_uuid, day)
    return replace(probe.result(state, reachable=True, free_bytes=free), drift=drift)


# --- saved result ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SavedProbe:
    """The last probe result: history with a check time, never a statement about the NAS now."""

    result: RemoteProbeResult
    checked_at: float

    def age_seconds(self, now_ts: float) -> float:
        return max(0.0, now_ts - self.checked_at)

    def to_dict(self) -> dict[str, Any]:
        """States, counts and check time; the example paths are left out."""
        payload = {**self.result.to_dict(), "checked_at": self.checked_at}
        if "drift" in payload:
            del payload["drift"]["examples"]
        return payload


def save_probe(state_dir: Path, result: RemoteProbeResult, *, now_ts: float | None = None) -> str:
    """Save the result (mode 0600); return a path-free failure reason, or "" on success."""
    saved = SavedProbe(result, time.time() if now_ts is None else now_ts)
    try:
        with PinnedDir(state_dir, create=True) as pinned:
            content = json.dumps(saved.to_dict(), indent=2, sort_keys=True)
            pinned.write_atomic(REMOTE_PROBE_FILE, content, mode=0o600)
    except (OSError, UnsafePathError) as exc:
        return f"could not save {REMOTE_PROBE_FILE}: {type(exc).__name__}"
    return ""


def load_saved_probe(state_dir: Path) -> SavedProbe | None:
    """Read the saved result, or None when it is missing, unreadable, or malformed."""
    try:
        with PinnedDir(state_dir) as pinned:
            raw = json.loads(pinned.read_text(REMOTE_PROBE_FILE, max_bytes=MAX_SAVED_PROBE_BYTES))
        return _parse_saved(raw)
    except (OSError, ValueError, RecursionError, UnsafePathError):
        return None


def _parse_saved(raw: object) -> SavedProbe:
    fields = _checked_fields(raw, PROBE_STATES, ("commands_run",))
    free_bytes, checked_at = fields.get("free_bytes"), fields.get("checked_at")
    flags = (fields.get("reachable"), fields.get("partial"))
    if (
        not all(isinstance(flag, bool) for flag in flags)
        or not (free_bytes is None or is_count(free_bytes))
        or not is_timestamp(checked_at)
    ):
        raise ValueError("malformed probe record")
    result = RemoteProbeResult(
        state=fields["state"],
        reachable=fields["reachable"],
        partial=fields["partial"],
        free_bytes=free_bytes,
        commands_run=fields["commands_run"],
        drift=_parse_drift(fields["drift"]) if "drift" in fields else None,
    )
    return SavedProbe(result, float(fields["checked_at"]))


def _parse_drift(raw: object) -> RemoteDriftResult:
    names = ("checked", "missing", "size_mismatch", "no_baseline", "not_verified")
    fields = _checked_fields(raw, _DRIFT_STATES, names)
    sidecar_names = ("checked", "changed", "not_verified")
    sidecars = _checked_fields(fields.get("sidecars"), _SIDECAR_STATES, sidecar_names)
    if sidecars["changed"] > sidecars["checked"]:
        raise ValueError("more sidecars changed than checked")
    return RemoteDriftResult(
        state=fields["state"],
        **{name: fields[name] for name in names},
        sidecars=SidecarCheckResult(
            state=sidecars["state"], **{name: sidecars[name] for name in sidecar_names}
        ),
    )


def _checked_fields(
    raw: object, states: Sequence[str], count_names: Sequence[str]
) -> dict[str, Any]:
    """Return `raw` if it is an object with a known `state` and valid counts, else raise."""
    if (
        not isinstance(raw, dict)
        or raw.get("state") not in states
        or not all(is_count(raw.get(name)) for name in count_names)
    ):
        raise ValueError("malformed probe record")
    return raw
