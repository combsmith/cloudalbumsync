"""The one table that maps each NAS probe, drift, sidecar, Immich and heartbeat finding to its fix.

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
        "new_photo_delay.slow": (
            "Immich scans external libraries once a day by default. To see new photos sooner, set "
            "an hourly scan (cron 0 * * * *) in Immich under Administration > Settings > "
            "External Library."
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


def delay_hints(median_seconds: float | None) -> list[dict[str, str]]:
    """Hint for new photos that take more than 2 hours to appear in Immich."""
    slow = median_seconds is not None and median_seconds > SLOW_DELAY_SECONDS
    return _hints(["new_photo_delay.slow"] if slow else [])


def heartbeat_hints(findings: Iterable[str]) -> list[dict[str, str]]:
    """Hints for the finding codes of the doctor's heartbeat check."""
    return _hints(f"heartbeat.{code}" for code in findings)
