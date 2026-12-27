"""One fixed remediation hint per NAS probe, drift, sidecar, Immich and heartbeat finding."""

from __future__ import annotations

from typing import get_args

import pytest

from cloudalbumsync.health import ScanKeyState
from cloudalbumsync.immich import CANARY_WARNINGS
from cloudalbumsync.library_scan import ScanOutcome
from cloudalbumsync.models import (
    DriftIssue,
    RemoteDriftResult,
    RemoteProbeResult,
    SidecarCheckResult,
)
from cloudalbumsync.remediation import HINTS, canary_hints, delay_hints, probe_hints
from cloudalbumsync.remote_probe import PROBE_STATES
from cloudalbumsync.sanitizers import mcp_safe_text, redact_sensitive_text


def test_every_finding_has_exactly_one_hint() -> None:
    """Fails when a probe state, drift issue or canary warning is added without a hint."""
    expected = {f"nas_probe.{state}" for state in PROBE_STATES if state != "ok"}
    expected |= {f"drift.{issue}" for issue in get_args(DriftIssue)}
    expected |= {f"immich_canary.{code}" for code in CANARY_WARNINGS}
    expected |= {f"heartbeat.{code}" for code in ("no_url", "url_unreadable", "rejected")}
    expected.add("new_photo_delay.slow")
    expected |= {f"immich_scan.{code}" for code in get_args(ScanOutcome) if code != "queued"}
    expected |= {f"immich_scan.{state}" for state in get_args(ScanKeyState) if state != "ok"}
    expected.add("immich_scan.broad_key")
    expected |= {"immich_api.newer", "immich_api.older"}
    assert set(HINTS) == expected


@pytest.mark.parametrize("finding", sorted(HINTS))
def test_hint_survives_mcp_sanitising_and_redaction(finding: str) -> None:
    hint = HINTS[finding]
    assert hint and len(hint) < 240
    assert mcp_safe_text(redact_sensitive_text(hint)) == hint


@pytest.mark.parametrize("state", PROBE_STATES)
def test_probe_state_hint(state: str) -> None:
    findings = [h["finding"] for h in probe_hints(RemoteProbeResult(state=state, reachable=True))]
    assert findings == ([] if state == "ok" else [f"nas_probe.{state}"])


def test_drift_hints_follow_the_counts() -> None:
    sidecars = SidecarCheckResult("changed", checked=2, changed=2)
    drift = RemoteDriftResult("drift", checked=9, missing=1, size_mismatch=3, sidecars=sidecars)
    probe = RemoteProbeResult(state="ok", reachable=True, drift=drift)
    assert probe_hints(probe) == [
        {"finding": key, "hint": HINTS[key]}
        for key in ("drift.missing", "drift.size_mismatch", "drift.sidecar_changed")
    ]
    clean = RemoteDriftResult("ok", checked=9, no_baseline=4, not_verified=1)
    assert probe_hints(RemoteProbeResult(state="ok", reachable=True, drift=clean)) == []


def test_canary_hints() -> None:
    assert canary_hints(()) == []
    assert canary_hints(CANARY_WARNINGS) == [
        {"finding": f"immich_canary.{code}", "hint": HINTS[f"immich_canary.{code}"]}
        for code in CANARY_WARNINGS
    ]


@pytest.mark.parametrize(("median", "slow"), [(None, False), (7200.0, False), (7200.1, True)])
def test_delay_hint_needs_more_than_two_hours(median: float | None, slow: bool) -> None:
    findings = [h["finding"] for h in delay_hints(median)]
    assert findings == (["new_photo_delay.slow"] if slow else [])


def test_delay_hint_names_the_schedule_and_where_to_set_it() -> None:
    hint = HINTS["new_photo_delay.slow"]
    assert "hourly" in hint
    assert "Administration > Settings > External Library" in hint
