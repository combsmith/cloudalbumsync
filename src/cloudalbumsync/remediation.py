"""The one table that maps each NAS, sidecar, Immich, library scan and heartbeat finding to its fix.

Hints are fixed strings: they name settings such as `nas.remote_path`, never configured values,
and stay under the 240-character limit of `mcp_safe_text`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

from .models import RemoteProbeResult

SLOW_DELAY_SECONDS = 2 * 3600

HINTS: Mapping[str, str] = MappingProxyType(
    {
        "nas_probe.offline": (
            "Check that the NAS is powered on and reachable from this network (VPN included), "
            "that SSH is enabled on it, and that nas.host and nas.port are right."
        ),
        "nas_probe.auth_failed": (
            "Check that key-based SSH login works for nas.user without a password. If the NAS "
            "host key changed, confirm the new fingerprint on the NAS before updating known_hosts."
        ),
        "nas_probe.path_missing": (
            "Check that the NAS volume is mounted and that nas.remote_path names an existing "
            "folder; create the folder on the NAS if this is a new setup."
        ),
        "nas_probe.marker_missing": (
            "Normal before the first transfer, which creates .cas-library.json. Otherwise check "
            "that nas.remote_path is the right folder and that its volume is mounted."
        ),
        "nas_probe.marker_mismatch": (
            "This NAS folder belongs to another Photos library. Set nas.remote_path to a separate "
            "folder for this library; do not delete the other library's marker."
        ),
        "nas_probe.marker_corrupt": (
            "Restore .cas-library.json in the NAS folder from a NAS snapshot or backup. "
            "Transfers stay blocked until it names this library."
        ),
        "nas_probe.unknown": (
            "The probe could not finish. Fix any other error in this report first (the Photos "
            "library must be readable), check the nas settings, then run the probe again."
        ),
        "drift.missing": (
            "Synced files are gone from the NAS. Look for moved or deleted files and restore them "
            "from a NAS snapshot or backup; unchanged photos are not sent again."
        ),
        "drift.size_mismatch": (
            "Files on the NAS differ from what was sent. Find out what edits them there and "
            "restore them from a NAS snapshot or backup; unchanged photos are not sent again."
        ),
        "drift.sidecar_changed": (
            "Mount the Immich external library read-only (:ro) so Immich cannot rewrite sidecars. "
            "If it already is, look for another program that edits .xmp files on the NAS."
        ),
        "immich_canary.offline_spike": (
            "Check that the NAS folder is mounted in the Immich container and not empty, then "
            "rescan the library in Immich before it empties the offline assets from its trash."
        ),
        "immich_canary.path_mismatch": (
            "Set immich.external_root to the path of the external library inside the Immich "
            "container, and check that this path is the folder in nas.remote_path."
        ),
        "immich_canary.no_live_assets": (
            "Check that the NAS folder is mounted in the Immich container and that "
            "immich.external_root matches it, then scan the external library in Immich."
        ),
        "immich_api.newer": (
            "This Immich version is newer than the newest release cas was tested with. cas may "
            "still work. If something fails, update cas and read its release notes."
        ),
        "immich_api.older": (
            "This Immich version is older than the oldest release cas was tested with. cas may "
            "still work. If something fails, update Immich."
        ),
        "new_photo_delay.slow": (
            "Immich scans external libraries once a day by default. To see new photos sooner, set "
            "an hourly scan (cron 0 * * * *) in Immich under Administration > Settings > "
            "External Library."
        ),
        "immich_scan.no_key": (
            "No usable scan key was found. Store CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY in the "
            "secrets file (mode 0600) or the Keychain. The everyday key is never used instead."
        ),
        "immich_scan.rejected": (
            "Immich rejected the scan key (HTTP 401). Sign in to Immich as an administrator, "
            "create a new key with library.read and library.update, and store it as the scan key."
        ),
        "immich_scan.missing_permission": (
            "The scan key lacks each permission listed under missing. Edit the key in Immich "
            "under Account Settings > API Keys so that it has library.read and library.update."
        ),
        "immich_scan.not_admin": (
            "The scan key has both permissions but does not belong to an administrator (HTTP "
            "403). Create the key while signed in to Immich as an administrator."
        ),
        "immich_scan.not_permitted": (
            "The scan key is not from an administrator or lacks library.read or library.update "
            "(HTTP 403). Run `cas doctor --probe-immich` to see which."
        ),
        "immich_scan.no_library": (
            "No Immich external library has an import path that is immich.external_root or a "
            "folder above it. Compare that setting with the import paths in Immich."
        ),
        "immich_scan.several_libraries": (
            "Several Immich external libraries share the import path that matches "
            "immich.external_root best. Remove that path from all but one of them."
        ),
        "immich_scan.unreachable": (
            "Immich did not answer. Check that it is running, and check immich.url, the network "
            "and the certificate."
        ),
        "immich_scan.failed": (
            "The last scan request failed for another reason. Run `cas doctor --probe-immich` to "
            "test the scan key, and check the Immich server log."
        ),
        "immich_scan.error": (
            "The scan key could not be tested. Check immich.url, that the key has no unusual "
            "characters, and the Immich server log."
        ),
        "immich_scan.not_applicable": (
            "immich.scan_after_transfer is off, so no scan key is used and none was tested."
        ),
        "immich_scan.broad_key": (
            "The scan key works but allows more than it needs. Create a narrower one with only "
            "library.read and library.update, store it, and delete the old key in Immich."
        ),
        "heartbeat.no_url": (
            "No ping URL is stored, so nothing is sent. Store CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL "
            "and CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL in the secrets file or the Keychain."
        ),
        "heartbeat.url_unreadable": (
            "A stored ping URL is malformed or cannot be read. Check that the secrets file has "
            "mode 0600 and that the URL is one http or https line without spaces."
        ),
        "heartbeat.rejected": (
            "The monitoring service refused the last ping. Copy the ping URL again, store it, "
            "and make sure that its check, monitor or topic still exists and is active. The next "
            "run updates this result."
        ),
    }
)


def _hints(findings: Iterable[str]) -> list[dict[str, str]]:
    return [{"finding": finding, "hint": HINTS[finding]} for finding in findings]


def probe_hints(probe: RemoteProbeResult) -> list[dict[str, str]]:
    """Hints for a live or saved probe result; empty when it found nothing wrong."""
    findings = [] if probe.state == "ok" else [f"nas_probe.{probe.state}"]
    if probe.drift is not None:
        counts = {
            "drift.missing": probe.drift.missing,
            "drift.size_mismatch": probe.drift.size_mismatch,
            "drift.sidecar_changed": probe.drift.sidecars.changed,
        }
        findings += [finding for finding, count in counts.items() if count]
    return _hints(findings)


def canary_hints(warnings: Iterable[str]) -> list[dict[str, str]]:
    """Hints for the warning codes of a recorded Immich canary."""
    return _hints(f"immich_canary.{code}" for code in warnings)


def version_hints(state: str) -> list[dict[str, str]]:
    """Hint for an Immich version outside the tested range."""
    return _hints([] if state == "ok" else [f"immich_api.{state}"])


def delay_hints(median_seconds: float | None) -> list[dict[str, str]]:
    """Hint for new photos that take more than 2 hours to appear in Immich."""
    slow = median_seconds is not None and median_seconds > SLOW_DELAY_SECONDS
    return _hints(["new_photo_delay.slow"] if slow else [])


def scan_hints(code: str) -> list[dict[str, str]]:
    """Hint for a state of the scan key check or an outcome of the last scan request."""
    return _hints([] if code in ("ok", "queued") else [f"immich_scan.{code}"])


def heartbeat_hints(findings: Iterable[str]) -> list[dict[str, str]]:
    """Hints for the finding codes of the doctor's heartbeat check."""
    return _hints(f"heartbeat.{code}" for code in findings)
