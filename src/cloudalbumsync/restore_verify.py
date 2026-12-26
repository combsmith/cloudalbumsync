"""Read-only collection of the data for `cas restore --verify` (ADR-0006).

Reads the library marker and the manifest from the NAS, reads the live library without saving it,
looks up every listed file on the NAS, and reads the keywords from the sidecars found there, all
within `VERIFY_BUDGET_SECONDS`. Nothing here takes the run lock or writes to `state_dir`. Error
messages never contain the NAS host, user or path.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field, replace

from ._safe_io import validate_remote_posix_path
from .archive_manifest import MANIFEST_NAME, ArchiveManifest
from .canary import verify_photos_library_schema
from .exceptions import (
    ArchiveManifestFormatError,
    ArchiveManifestVersionError,
    CloudAlbumSyncError,
    MetadataBridgeError,
    RemoteLibraryMismatchError,
    TransferError,
    UnsafePathError,
)
from .models import AppConfig, PhotoSnapshotItem
from .photos_jxa import read_photos_snapshot
from .remote_probe import (
    SSH_FAILURE_EXIT,
    Clock,
    Probe,
    ProbeBudget,
    RemoteCallResult,
    Runner,
    classify_ssh_failure,
    detect_system,
    first_call_state,
    marker_state,
    stat_files,
)
from .remote_sample import batch_paths, is_sendable_relpath, is_sidecar
from .restore_check import (
    FileCheck,
    RestoreReport,
    check_archive_only,
    compare_archive,
    count_sidecars,
)
from .sidecar_xmp import MAX_SIDECAR_BYTES, parse_keywords, split_reply
from .transfer import (
    MANIFEST_READ_TIMEOUT_SECONDS,
    MARKER_FILENAME,
    read_remote_manifest,
    remote_marker_path,
)

VERIFY_BUDGET_SECONDS = 30 * 60.0
# One batch looks up a few hundred files, which can take a while on disks that were asleep.
VERIFY_CALL_TIMEOUT_SECONDS = 120.0
# Limits the memory for one reply, and what one lost call costs.
MAX_SIDECAR_BATCH_BYTES = 8 * 1024 * 1024

_Problem = tuple[type[CloudAlbumSyncError], str]
_UNCLEAR: _Problem = (
    TransferError,
    "The NAS gave no clear answer. Run 'cas doctor --probe-remote' to check the connection.",
)
_NAS_PROBLEMS: dict[str, _Problem] = {
    "offline": (
        TransferError,
        "The NAS cannot be reached. Check that it is on and connected, then try again.",
    ),
    "auth_failed": (
        TransferError,
        "The NAS refused the SSH login. Check the SSH key and the host key.",
    ),
    "path_missing": (
        TransferError,
        "The archive folder does not exist on the NAS. Check nas.remote_path and that the "
        "volume is mounted.",
    ),
    "marker_missing": (
        TransferError,
        f"The archive folder has no {MARKER_FILENAME}. Check nas.remote_path; if it is right, "
        "run 'cas sync' first.",
    ),
    "marker_corrupt": (
        TransferError,
        f"{MARKER_FILENAME} on the NAS is damaged, so the archive cannot be matched to a library.",
    ),
    "marker_mismatch": (
        RemoteLibraryMismatchError,
        "The archive folder belongs to another Photos library. Check nas.remote_path and "
        "photos.library_path.",
    ),
}
_MANIFEST_PROBLEMS: dict[str, _Problem] = {
    "missing": (
        ArchiveManifestFormatError,
        f"There is no {MANIFEST_NAME} on the NAS yet; run 'cas sync' first.",
    ),
    "damaged": (
        ArchiveManifestFormatError,
        f"{MANIFEST_NAME} on the NAS is damaged. Delete it on the NAS, then run 'cas sync'.",
    ),
    "unsupported_version": (
        ArchiveManifestVersionError,
        f"{MANIFEST_NAME} on the NAS is from a newer version. Update CloudAlbumSync.",
    ),
    "unreadable": (
        ArchiveManifestFormatError,
        f"{MANIFEST_NAME} on the NAS cannot be read. Check its permissions.",
    ),
    "unreachable": (
        TransferError,
        f"The connection to the NAS was lost, or too slow, while reading {MANIFEST_NAME}. "
        "Try again.",
    ),
}


def verify_archive(
    config: AppConfig,
    *,
    runner: Runner | None = None,
    photos_runner: Runner = subprocess.run,
    clock: Clock = time.monotonic,
) -> RestoreReport:
    """Compare the archive on the NAS with the live library, without changing either.

    Raises a `CloudAlbumSyncError` if the comparison cannot start. Files that could not be looked
    up in time are reported as not verified.
    """
    budget = ProbeBudget(
        VERIFY_BUDGET_SECONDS, clock=clock, max_call_seconds=VERIFY_CALL_TIMEOUT_SECONDS
    )
    library_uuid = str(verify_photos_library_schema(config.photos.library_path)["library_uuid"])
    probe = Probe(config, budget, runner)
    remote_dir = _require_own_archive(probe, library_uuid)
    manifest = _read_manifest(probe, library_uuid)
    # Before the file check, so that running out of time there still leaves a report.
    live = _read_library(config, budget, photos_runner)
    by_path = _remote_paths(remote_dir, manifest, live.keys())
    files, sizes = _check_files(probe, by_path)
    sidecars = _read_sidecars(probe, by_path, sizes)
    keywords, unreadable = sidecars.keywords, sidecars.unreadable
    report = compare_archive(manifest, files, keywords, live, unreadable=unreadable)
    return replace(
        report,
        archive_only=check_archive_only(manifest, files, live.keys()),
        sidecars=count_sidecars(manifest, files, keywords, unreadable),
    )


def _require_own_archive(probe: Probe, library_uuid: str) -> str:
    """Return the archive folder once its marker names this library."""
    try:
        remote_dir = validate_remote_posix_path(probe.config.nas.remote_path)
        marker_path = remote_marker_path(remote_dir)
    except UnsafePathError:
        # The original error quotes the path, so it is not chained.
        raise TransferError("nas.remote_path is not a valid absolute path.") from None
    state = first_call_state(probe.call(["test", "-d", remote_dir]))
    if state is None:
        call = probe.call(["cat", marker_path])
        if call.status == "timeout":
            state = "offline"
        elif call.returncode == SSH_FAILURE_EXIT:
            state = classify_ssh_failure(call.stderr)
        else:
            state = marker_state(call, library_uuid)
    if state != "ok":
        error, message = _NAS_PROBLEMS.get(state, _UNCLEAR)
        raise error(message)
    return remote_dir


def _read_manifest(probe: Probe, library_uuid: str) -> ArchiveManifest:
    remote = read_remote_manifest(
        probe.config,
        runner=probe.runner or subprocess.run,
        timeout=min(MANIFEST_READ_TIMEOUT_SECONDS, probe.budget.remaining()),
    )
    if remote.manifest is None:
        error, message = _MANIFEST_PROBLEMS[remote.state]
        raise error(message)
    if remote.manifest.library_uuid.upper() != library_uuid.upper():
        raise RemoteLibraryMismatchError(
            f"{MANIFEST_NAME} on the NAS belongs to another Photos library."
        )
    return remote.manifest


def _read_library(
    config: AppConfig, budget: ProbeBudget, runner: Runner
) -> dict[str, PhotoSnapshotItem]:
    try:
        return read_photos_snapshot(config, runner=runner, timeout=budget.remaining())
    except subprocess.TimeoutExpired:
        raise MetadataBridgeError(
            "Reading the Photos library took too long; the whole check is limited to "
            f"{VERIFY_BUDGET_SECONDS / 60:.0f} minutes."
        ) from None


def _remote_paths(
    remote_dir: str, manifest: ArchiveManifest, live: Collection[str]
) -> dict[str, str]:
    """Map the path on the NAS to the manifest path, photos still in the library first."""
    base = remote_dir.rstrip("/")
    assets = sorted(manifest.assets, key=lambda asset: asset.uuid.upper() not in live)
    return {
        f"{base}/{rel}": rel
        for asset in assets
        for rel in asset.relpaths
        if is_sendable_relpath(rel)
    }


def _check_files(probe: Probe, by_path: Mapping[str, str]) -> tuple[FileCheck, Mapping[str, int]]:
    """Look up every file; also return the size of each file found, by manifest path."""
    if not by_path:
        return FileCheck(present=frozenset(), missing=frozenset()), {}
    reply = stat_files(probe, detect_system(probe), by_path)
    present = frozenset(rel for rel, size in reply.sizes.items() if size > 0)
    missing = reply.missing | (reply.sizes.keys() - present)
    return FileCheck(present=present, missing=missing), reply.sizes


@dataclass(slots=True)
class _Sidecars:
    """Keywords of each sidecar read, and the sidecars that exist but cannot be used."""

    keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)

    def add(self, relpath: str, keywords: tuple[str, ...] | None) -> None:
        if keywords is None:
            self.unreadable.add(relpath)
        else:
            self.keywords[relpath] = keywords


def _read_sidecars(probe: Probe, by_path: Mapping[str, str], sizes: Mapping[str, int]) -> _Sidecars:
    """Read the sidecars that the file check found; stop when the NAS no longer answers."""
    found = _Sidecars()
    to_read: dict[str, int] = {}
    for path, rel in by_path.items():
        size = sizes.get(rel, 0)
        if is_sidecar(rel) and size > MAX_SIDECAR_BYTES:
            found.unreadable.add(rel)
        elif is_sidecar(rel) and size > 0:
            to_read[path] = size
    for batch in _sidecar_batches(to_read):
        # A batch of one gains nothing from the first, stricter attempt.
        again = batch if len(batch) == 1 else _read_batch(probe, batch, to_read, by_path, found)
        if again is None:
            return found
        for path in again:
            call = probe.call(["cat", path])
            if _is_lost(call):
                return found
            data = _stdout_bytes(call) if call.returncode == 0 else b""
            found.add(by_path[path], parse_keywords(data))
    return found


def _sidecar_batches(sizes: Mapping[str, int]) -> Iterator[list[str]]:
    """Split the paths so that neither the command nor the expected reply gets too long."""
    for paths in batch_paths(("cat",), sizes):
        batch: list[str] = []
        used = 0
        for path in paths:
            if batch and used + sizes[path] > MAX_SIDECAR_BATCH_BYTES:
                yield batch
                batch, used = [], 0
            batch.append(path)
            used += sizes[path]
        yield batch


def _read_batch(
    probe: Probe,
    batch: list[str],
    sizes: Mapping[str, int],
    by_path: Mapping[str, str],
    found: _Sidecars,
) -> list[str] | None:
    """Read several sidecars with one call and return those to read again one at a time.

    Returns None if the connection was lost or the time is up.
    """
    call = probe.call(["cat", *batch])
    if _is_lost(call):
        return None
    reply = _stdout_bytes(call) if call.returncode == 0 else b""
    documents = split_reply(reply, [sizes[path] for path in batch])
    if documents is None:
        return batch
    again: list[str] = []
    for path, document in zip(batch, documents, strict=True):
        keywords = parse_keywords(document)
        if keywords is None:
            again.append(path)
        else:
            found.add(by_path[path], keywords)
    return again


def _is_lost(call: RemoteCallResult) -> bool:
    return call.status != "completed" or call.returncode == SSH_FAILURE_EXIT


def _stdout_bytes(call: RemoteCallResult) -> bytes:
    return call.stdout.encode("utf-8", "surrogateescape")
