from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.exceptions import PauseStateError
from cloudalbumsync.models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig
from cloudalbumsync.pause import MAX_PAUSE_STATE_BYTES, PAUSE_STATE_FILE, load_pause, save_pause


def test_oversized_pause_file_is_rejected(tmp_path: Path) -> None:
    (tmp_path / PAUSE_STATE_FILE).write_text(" " * (MAX_PAUSE_STATE_BYTES + 1))
    with pytest.raises(PauseStateError, match="too large"):
        load_pause(tmp_path, now_ts=time.time())


def test_backwards_interval_is_invalid(tmp_path: Path) -> None:
    raw = {"paused_at": "2030-01-02T00:00:00Z", "paused_until": "2030-01-01T00:00:00Z"}
    (tmp_path / PAUSE_STATE_FILE).write_text(json.dumps(raw))
    with pytest.raises(PauseStateError, match="paused_until"):
        load_pause(tmp_path, now_ts=time.time())


def test_mcp_health_redacts_configured_literals_in_pause_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    root = tmp_path.resolve()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nashost", user="syncuser", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )
    monkeypatch.setattr(mcp_server, "load_config", lambda: cfg)
    save_pause(
        cfg.state_dir, now_ts=time.time(), hours=2, reason="nashost syncuser /volume1/photos"
    )
    reason = mcp_server.get_health_status()["checks"]["pause"]["reason"]
    assert "nashost" not in reason
    assert "syncuser" not in reason
    assert "/volume1/photos" not in reason


def test_mcp_clean_payload_preserves_keys_and_enum_values() -> None:
    literals = {"status": "<HOST>", "ok": "<USER>", "transfer": "<HOST>", "pause": "<USER>"}
    payload = {
        "overall": "ok",
        "status": "ok",
        "layer": "transfer",
        "state": "pause",
        "pause": {"reason": "host status on transfer ok"},
    }
    cleaned = mcp_server._clean_payload(payload, literals)
    assert cleaned["overall"] == "ok"
    assert cleaned["status"] == "ok"
    assert cleaned["layer"] == "transfer"
    assert cleaned["state"] == "pause"
    assert "pause" in cleaned
    assert cleaned["pause"]["reason"] == "host <HOST> on <HOST> <USER>"
