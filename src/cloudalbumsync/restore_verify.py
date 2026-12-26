"""Read-only collection of the data for `cas restore --verify` (ADR-0006).

Reads the library marker and the manifest from the NAS, reads the live library without saving it,
and looks up every listed file on the NAS, all within `VERIFY_BUDGET_SECONDS`. Nothing here takes
the run lock or writes to `state_dir`. Error messages never contain the NAS host, user or path.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Collection
from dataclasses import replace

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
    Runner,
    classify_ssh_failure,
    detect_system,
    first_call_state,
    marker_state,
    stat_files,
)
from .remote_sample import is_sendable_relpath
from .restore_check import FileCheck, RestoreReport, check_archive_only, compare_archive
from .transfer import (
    MANIFEST_READ_TIMEOUT_SECONDS,
    MARKER_FILENAME,
    read_remote_manifest,
    remote_marker_path,
)

VERIFY_BUDGET_SECONDS = 30 * 60.0
# One batch looks up a few hundred files, which can take a while on disks that were asleep.
VERIFY_CALL_TIMEOUT_SECONDS = 120.0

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
    files = _check_files(probe, remote_dir, manifest, live.keys())
    report = compare_archive(manifest, files, None, live)
    return replace(report, archive_only=check_archive_only(manifest, files, live.keys()))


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


def _check_files(
    probe: Probe, remote_dir: str, manifest: ArchiveManifest, live: Collection[str]
) -> FileCheck:
    """Look up every listed file, those of photos still in the library first."""
    base = remote_dir.rstrip("/")
    assets = sorted(manifest.assets, key=lambda asset: asset.uuid.upper() not in live)
    by_path = {
        f"{base}/{rel}": rel
        for asset in assets
        for rel in asset.relpaths
        if is_sendable_relpath(rel)
    }
    if not by_path:
        return FileCheck(present=frozenset(), missing=frozenset())
    reply = stat_files(probe, detect_system(probe), by_path)
    present = frozenset(rel for rel, size in reply.sizes.items() if size > 0)
    return FileCheck(present=present, missing=reply.missing | (reply.sizes.keys() - present))
