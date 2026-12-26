"""Exports held by the power policy: the saved record and the notice in every status output."""

from __future__ import annotations

import json
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import SpoolError
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    HealthLayerStatus,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.pause import save_pause
from cloudalbumsync.power import PowerState
from cloudalbumsync.run_gate import (
    EXPORT_HOLD_FILE,
    RunGate,
    clear_export_hold,
    load_export_hold,
    save_export_hold,
)

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
DAY = 24 * 3600.0
BATTERY = PowerState("battery", "off")
NOTICE = "exports held since 2027-01-15 (on battery or in Low Power Mode)"
FIRST = {
    "first_held_at": "2027-01-15T08:00:00Z",
    "last_held_at": "2027-01-15T08:00:00Z",
    "status": "paused_power",
}


@dataclass
class Cas:
    """Run `cas` at a chosen time with every phase mocked."""

    cfg_path: Path
    spool: MagicMock
    notify: MagicMock

    def __call__(self, *argv: str, now: float = NOW, on_battery: str = "flush_only") -> int:
        text = self.cfg_path.read_text(encoding="utf-8")
        for value in ("flush_only", "pause", "full"):
            text = text.replace(f"on_battery: {value}", f"on_battery: {on_battery}")
        self.cfg_path.write_text(text, encoding="utf-8")
        with (
            patch("cloudalbumsync.cli.time.time", return_value=now),
            patch("cloudalbumsync.health.time.time", return_value=now),
        ):
            return main(["--config", str(self.cfg_path), *argv])

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)

    @property
    def record(self) -> Path:
        return self.cfg.state_dir / EXPORT_HOLD_FILE

    def saved(self) -> dict[str, Any] | None:
        if not self.record.exists():
            return None
        raw = json.loads(self.record.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        return raw


@pytest.fixture
def cas(tmp_path: Path) -> Iterator[Cas]:
    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool"))
        .replace("~/Pictures/Photos Library.photoslibrary", str(root / "none.photoslibrary"))
        .replace("free_min_gb: 15", "free_min_gb: 0"),
        encoding="utf-8",
    )
    path.chmod(0o600)
    cli = "cloudalbumsync.cli."
    with (
        patch(cli + "verify_photos_library_schema", return_value={"library_uuid": "LIB"}),
        patch(cli + "check_osxphotos_cli"),
        patch(cli + "refresh_photos_snapshot"),
        patch(cli + "run_spool_export", return_value=SpoolRunResult("ok")) as spool_run,
        patch(cli + "run_transfer", return_value=TransferRunResult("ok")),
        patch(cli + "_run_bridge_phase", return_value=BridgeRunResult("ok")),
        patch(cli + "send_notification") as notify,
    ):
        yield Cas(path, spool_run, notify)


def _hold(cas: Cas, *, now: float = NOW, status: str = "paused_power") -> None:
    save_export_hold(cas.cfg.state_dir, now_ts=now, status=status)


def _spool_layer(cfg: AppConfig, now: float = NOW) -> HealthLayerStatus:
    report = evaluate_health(cfg, now_ts=now)
    return next(layer for layer in report.layers if layer.layer == "spool")


# --------------------------------------------------------------------------- creating, updating


@pytest.mark.parametrize("command", ["sync", "export"])
@pytest.mark.parametrize("on_battery", ["flush_only", "pause"])
def test_skipped_export_is_recorded(
    cas: Cas, power_state: MagicMock, command: str, on_battery: str
) -> None:
    power_state.return_value = BATTERY
    assert cas(command, on_battery=on_battery) == 0
    assert cas.saved() == FIRST
    assert stat.S_IMODE(cas.record.stat().st_mode) == 0o600
    cas.spool.assert_not_called()


@pytest.mark.parametrize("on_battery", ["flush_only", "pause"])
def test_stopped_export_is_recorded(cas: Cas, power_state: MagicMock, on_battery: str) -> None:
    def export(*_args: object, gate: Callable[[], RunGate], **_kw: object) -> SpoolRunResult:
        power_state.return_value = BATTERY
        return SpoolRunResult(gate().status)

    cas.spool.side_effect = export
    assert cas("sync", on_battery=on_battery) == 0
    assert cas.saved() == FIRST


def test_later_hold_updates_only_the_latest_time_and_status(cas: Cas) -> None:
    _hold(cas)
    _hold(cas, now=NOW + DAY, status="paused_network")
    assert cas.saved() == {
        "first_held_at": "2027-01-15T08:00:00Z",
        "last_held_at": "2027-01-16T08:00:00Z",
        "status": "paused_network",
    }


def test_first_hold_in_the_future_is_replaced(cas: Cas) -> None:
    # The clock was wrong when it was saved; keeping it could delay the warning for years.
    _hold(cas, now=NOW + 1000 * DAY)
    _hold(cas)
    assert cas.saved() == FIRST


def test_held_flush_records_nothing(cas: Cas, power_state: MagicMock) -> None:
    power_state.return_value = BATTERY  # `cas flush` never exports, so no export is held
    assert cas("flush", on_battery="pause") == 0
    assert cas.saved() is None


# --------------------------------------------------------------------------- clearing


@pytest.mark.parametrize("command", ["sync", "export"])
@pytest.mark.parametrize("status", ["ok", "capped_runtime"])
def test_completed_export_clears_the_record(cas: Cas, command: str, status: str) -> None:
    _hold(cas)
    cas.spool.return_value = SpoolRunResult(status)
    assert cas(command) == 0
    assert cas.saved() is None


def test_export_with_ignore_pause_clears_the_record(cas: Cas, power_state: MagicMock) -> None:
    _hold(cas)
    power_state.return_value = BATTERY
    assert cas("export", "--ignore-pause") == 0
    assert cas.saved() is None


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize(
    "result",
    [
        SpoolRunResult("paused_user"),
        SpoolRunResult("paused_disk_guard"),
        SpoolRunResult("paused_offline"),
        SpoolRunResult("exhausted_attempts"),
        SpoolError("osxphotos failed"),
    ],
    ids=str,
)
def test_other_results_leave_the_record_alone(
    cas: Cas, result: SpoolRunResult | SpoolError, existing: bool
) -> None:
    if existing:
        _hold(cas)
    cas.spool.side_effect = [result]
    cas("sync", now=NOW + DAY)
    cas.spool.assert_called_once()
    assert cas.saved() == (FIRST if existing else None)


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("command", ["sync", "export"])
def test_user_pause_and_dry_run_leave_the_record_alone(
    cas: Cas, power_state: MagicMock, command: str, existing: bool
) -> None:
    if existing:
        _hold(cas)
    expected = FIRST if existing else None
    power_state.return_value = BATTERY
    assert cas(command, "--dry-run") == 0
    cas.spool.assert_called_once()
    assert cas.saved() == expected
    save_pause(cas.cfg.state_dir, now_ts=NOW, hours=1)
    assert cas(command) == 0
    assert cas.saved() == expected


def test_clear_without_record_or_directory(tmp_path: Path) -> None:
    clear_export_hold(tmp_path.resolve() / "missing")
    clear_export_hold(tmp_path.resolve())


@pytest.mark.parametrize(("method", "held"), [("write_atomic", True), ("unlink", False)])
def test_record_that_cannot_be_changed_does_not_fail_the_run(
    cas: Cas,
    power_state: MagicMock,
    capsys: pytest.CaptureFixture[str],
    method: str,
    held: bool,
) -> None:
    if held:
        power_state.return_value = BATTERY
    else:
        _hold(cas)
    with patch.object(PinnedDir, method, side_effect=OSError("disk full")):
        assert cas("export") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["spool"]["status"] == ("paused_power" if held else "ok")
    assert EXPORT_HOLD_FILE in captured.err
    cas.notify.assert_not_called()


# --------------------------------------------------------------------------- the notice


def test_hold_is_shown_first_without_changing_the_status(cas: Cas) -> None:
    before = _spool_layer(cas.cfg)
    assert before.summary.startswith("Spool ")
    assert "export_hold" not in before.details
    _hold(cas)
    _hold(cas, now=NOW + DAY)
    layer = _spool_layer(cas.cfg, NOW + DAY)
    assert layer.status == before.status == "ok"
    assert layer.summary.startswith(f"{NOTICE}; Spool ")
    assert layer.details["export_hold"] == {
        "reason": "on battery or in Low Power Mode",
        "first_held_at": "2027-01-15T08:00:00Z",
        "last_held_at": "2027-01-16T08:00:00Z",
    }


@pytest.mark.parametrize(("age", "status"), [(7 * DAY - 1, "ok"), (7 * DAY, "warn")])
def test_layer_warns_once_the_first_hold_is_seven_days_old(
    cas: Cas, age: float, status: str
) -> None:
    _hold(cas)
    _hold(cas, now=NOW + 6 * DAY)  # a recent hold does not restart the period
    assert _spool_layer(cas.cfg, NOW + age).status == status


def test_recent_hold_keeps_an_existing_warning(cas: Cas) -> None:
    _hold(cas)
    with patch("cloudalbumsync.health.dir_size_bytes", return_value=10**15):
        assert _spool_layer(cas.cfg).status == "warn"


def test_unknown_status_is_shown_without_its_text(cas: Cas) -> None:
    _hold(cas, status="| bash=evil")
    layer = _spool_layer(cas.cfg)
    assert layer.summary.startswith("exports held since 2027-01-15; Spool ")
    assert "evil" not in json.dumps(evaluate_health(cas.cfg, now_ts=NOW).to_dict())


@pytest.mark.parametrize("output", ["text", "--json", "--swiftbar", "--html", "doctor", "mcp"])
def test_every_output_shows_the_hold_and_only_reads_it(
    cas: Cas, power_state: MagicMock, capsys: pytest.CaptureFixture[str], output: str
) -> None:
    _hold(cas)
    before = (cas.record.read_bytes(), cas.record.stat().st_mtime_ns, cas.record.stat().st_ino)
    later = NOW + 8 * DAY
    if output == "mcp":
        with (
            patch.object(mcp_server, "load_config", return_value=cas.cfg),
            patch("cloudalbumsync.health.time.time", return_value=later),
        ):
            text = json.dumps(mcp_server.get_health_status())
    elif output == "doctor":
        with patch("cloudalbumsync.health.time.time", return_value=later):
            text = json.dumps(run_doctor(cas.cfg, redact=True))
    elif output == "--html":
        page = cas.cfg_path.parent / "page.html"
        assert cas("status", "--html", str(page), now=later) == 0
        text = page.read_text(encoding="utf-8")
    else:
        assert cas("status", *([] if output == "text" else [output]), now=later) == 0
        text = capsys.readouterr().out
    assert NOTICE in text
    assert "warn" in text.lower()
    power_state.assert_not_called()
    after = (cas.record.read_bytes(), cas.record.stat().st_mtime_ns, cas.record.stat().st_ino)
    assert after == before


# --------------------------------------------------------------------------- invalid records


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\xff\xfe",
        b"{not json",
        b"[]",
        b"[" * 60_000,
        b" " * 70_000,
        json.dumps({**FIRST, "status": 5}).encode(),
        json.dumps({**FIRST, "status": ""}).encode(),
        json.dumps({**FIRST, "first_held_at": None}).encode(),
        json.dumps({**FIRST, "first_held_at": "2027-01-15T08:00:00"}).encode(),
        json.dumps({**FIRST, "first_held_at": "0001-01-01T00:00:00+14:00"}).encode(),
        json.dumps({**FIRST, "last_held_at": "yesterday"}).encode(),
        json.dumps({**FIRST, "last_held_at": "2027-01-14T08:00:00Z"}).encode(),
    ],
)
def test_invalid_record_counts_as_no_hold(cas: Cas, power_state: MagicMock, content: bytes) -> None:
    cas.cfg.state_dir.mkdir()
    cas.record.write_bytes(content)
    assert load_export_hold(cas.cfg.state_dir) is None
    assert _spool_layer(cas.cfg).summary.startswith("Spool ")
    assert cas("status") == 0
    assert cas.record.read_bytes() == content
    power_state.return_value = BATTERY
    assert cas("export") == 0
    assert cas.saved() == FIRST


def test_unreadable_record_counts_as_no_hold(cas: Cas) -> None:
    _hold(cas)
    with patch.object(PinnedDir, "read_text", side_effect=PermissionError("denied")):
        assert load_export_hold(cas.cfg.state_dir) is None


def test_symlinked_record_counts_as_no_hold(cas: Cas) -> None:
    _hold(cas)
    target = cas.record.rename(cas.cfg_path.parent / "elsewhere.json")
    cas.record.symlink_to(target)
    assert load_export_hold(cas.cfg.state_dir) is None
