"""Ask Immich to scan the external library after a transfer that completed photos.

Uses only the separate scan key. A problem never raises: it becomes one of the fixed outcomes in
`immich_scan.json` and one fixed warning, because error text could quote the key or the address.
"""

from __future__ import annotations

import json
import sys
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Literal, get_args

import httpx

from ._safe_io import PinnedDir
from .credentials import resolve_scan_api_key
from .exceptions import CloudAlbumSyncError, ImmichApiError, UnsafePathError
from .immich import ImmichClient, ImmichLibrary, strip_external_root
from .models import AppConfig, TransferRunResult
from .pause import _format_utc, _parse_utc

SCAN_FILE = "immich_scan.json"
MAX_SCAN_BYTES = 64 * 1024

NoMatch = Literal["no_library", "several_libraries"]
ScanOutcome = Literal[
    "queued", "no_key", "rejected", "not_permitted", "unreachable", "failed", NoMatch
]
# Problems that stay until the user changes something. Tuples, not sets: membership tests must
# not raise on unhashable values in a corrupt record.
_LASTING_PROBLEMS: tuple[ScanOutcome, ...] = (
    "no_key",
    "rejected",
    "not_permitted",
    "no_library",
    "several_libraries",
)
_OUTCOMES: tuple[ScanOutcome, ...] = get_args(ScanOutcome)

_WARNINGS: dict[ScanOutcome, str] = {
    "no_key": "no usable scan key is stored",
    "rejected": "Immich rejected the scan key (HTTP 401)",
    "not_permitted": (
        "the scan key must belong to an administrator and have the library.read and "
        "library.update permissions (HTTP 403)"
    ),
    "no_library": "no Immich external library contains immich.external_root",
    "several_libraries": "several Immich external libraries match immich.external_root",
    "unreachable": "Immich did not answer",
    "failed": "the request failed",
}


@dataclass(frozen=True)
class ScanRequest:
    """The last scan request, as saved in `immich_scan.json`."""

    outcome: ScanOutcome
    requested_at: float

    @property
    def needs_attention(self) -> bool:
        """True when the next request will fail too unless the user changes something."""
        return self.outcome in _LASTING_PROBLEMS


def request_scan_after_transfer(config: AppConfig, transfer: TransferRunResult) -> None:
    """Request one scan if the setting is on and `transfer` completed a photo; never raises."""
    # Not `files_transferred`: it also counts incomplete photos, which are sent on every run.
    if not config.immich.scan_after_transfer or transfer.synced_uuids_updated <= 0:
        return
    try:
        outcome = _request_scan(config)
    except Exception:  # a scan request must never stop a run
        outcome = "failed"
    problems = [_WARNINGS[outcome]] if outcome in _WARNINGS else []
    try:
        _save_outcome(config.state_dir, outcome)
    except (OSError, UnsafePathError):
        problems.append(f"cannot update {SCAN_FILE}")
    if problems:
        print(f"WARN: library scan: {'; '.join(problems)}", file=sys.stderr)


def find_library(libraries: Iterable[ImmichLibrary], external_root: str) -> ImmichLibrary | NoMatch:
    """Return the library with the longest import path that is `external_root` or above it."""
    best_depth = 0
    best: list[ImmichLibrary] = []
    for library in libraries:
        depth = max((_match_depth(path, external_root) for path in library.import_paths), default=0)
        if depth > best_depth:
            best_depth, best = depth, [library]
        elif depth and depth == best_depth:
            best.append(library)
    if not best:
        return "no_library"
    return best[0] if len(best) == 1 else "several_libraries"


def _match_depth(import_path: str, external_root: str) -> int:
    """Return the number of path components of a matching import path, or 0 without a match.

    All matches are folders above the same root, so equal depth means the same path.
    """
    if not import_path.startswith("/") or strip_external_root(external_root, import_path) is None:
        return 0
    return len(PurePosixPath(unicodedata.normalize("NFC", import_path)).parts)


def usable_scan_key(config: AppConfig) -> str | None:
    """Return the scan key, or None if none is stored or it cannot be read."""
    try:
        return resolve_scan_api_key(config) or None
    except (CloudAlbumSyncError, OSError, ValueError):  # for example a locked Keychain
        return None


def _request_scan(config: AppConfig) -> ScanOutcome:
    api_key = usable_scan_key(config)
    if api_key is None:
        return "no_key"
    immich = config.immich
    try:
        with ImmichClient(
            immich.url, api_key, timeout_seconds=immich.request_timeout_seconds
        ) as client:
            library = find_library(client.list_libraries(), immich.external_root)
            if not isinstance(library, ImmichLibrary):
                return library
            client.request_library_scan(library.id)
    except ImmichApiError as exc:
        return failure_outcome(exc)
    return "queued"


def failure_outcome(
    exc: ImmichApiError,
) -> Literal["rejected", "not_permitted", "unreachable", "failed"]:
    """Classify a failed request without its text, which could quote the key or the address."""
    if exc.status_code == 401:
        return "rejected"
    if exc.status_code == 403:
        return "not_permitted"
    cause = exc.__cause__
    # These two mean an unusable key or address: nothing was sent.
    if isinstance(cause, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        return "failed"
    return "unreachable" if isinstance(cause, httpx.TransportError) else "failed"


def _save_outcome(state_dir: Path, outcome: ScanOutcome) -> None:
    now = datetime.fromtimestamp(time.time(), UTC)
    content = json.dumps({"time": _format_utc(now), "outcome": outcome}, indent=2, sort_keys=True)
    with PinnedDir(state_dir, create=True) as pinned:
        pinned.write_atomic(SCAN_FILE, content, mode=0o600)


def load_scan_request(state_dir: Path) -> ScanRequest | None:
    """Read the last scan request, or None when it is missing, unreadable or malformed."""
    try:
        with PinnedDir(state_dir) as pinned:
            raw = json.loads(pinned.read_text(SCAN_FILE, max_bytes=MAX_SCAN_BYTES))
        if not isinstance(raw, dict) or raw.get("outcome") not in _OUTCOMES:
            return None
        return ScanRequest(raw["outcome"], _parse_utc(raw.get("time"), "time").timestamp())
    except (OSError, ValueError, OverflowError, RecursionError, UnsafePathError):
        return None
