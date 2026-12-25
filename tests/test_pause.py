"""`cas pause` / `cas resume`: saved state, expiry, and visibility in every status output."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import PauseStateError
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.lock import LOCK_DIR_NAME, RunLock
from cloudalbumsync.models import AppConfig, HealthLayerStatus
from cloudalbumsync.pause import (
    INDEFINITE_PAUSE_WARN_SECONDS,
    MAX_REASON_CHARS,
    PAUSE_STATE_FILE,
    clear_pause,
    load_pause,
    save_pause,
)

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
HOUR = 3600.0


@pytest.fixture
def cfg_path(tmp_path: Path) -> Path:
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
    return path


@pytest.fixture
def cfg(cfg_path: Path) -> AppConfig:
    return load_config(cfg_path)


@pytest.fixture
def cas(cfg_path: Path) -> Callable[..., int]:
    """Run the CLI at the fixed time `NOW` against the temporary config."""

    def _run(*argv: str) -> int:
        with (
            patch("cloudalbumsync.cli.time.time", return_value=NOW),
            patch("cloudalbumsync.health.time.time", return_value=NOW),
        ):
            return main(["--config", str(cfg_path), *argv])

    return _run


def _saved(cfg: AppConfig) -> dict[str, Any]:
    raw = json.loads((cfg.state_dir / PAUSE_STATE_FILE).read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def _freshness(cfg: AppConfig, now_ts: float = NOW) -> HealthLayerStatus:
    report = evaluate_health(cfg, now_ts=now_ts)
    return next(layer for layer in report.layers if layer.layer == "freshness")


@pytest.mark.parametrize(
    ("argv", "until"),
    [
        ((), "2027-01-15T12:00:00Z"),
        (("--hours", "1.5"), "2027-01-15T09:30:00Z"),
        (("--indefinite",), "indefinite"),
    ],
)
def test_pause_saves_private_file_and_prints_end(
    cas: Callable[..., int],
    cfg: AppConfig,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    until: str,
) -> None:
    assert cas("pause", *argv, "--reason", "travel") == 0
    out = capsys.readouterr().out
    assert ("until resumed" if until == "indefinite" else until) in out
    assert "travel" in out
    assert _saved(cfg) == {
        "paused_until": until,
        "paused_at": "2027-01-15T08:00:00Z",
        "reason": "travel",
    }
    assert stat.S_IMODE((cfg.state_dir / PAUSE_STATE_FILE).stat().st_mode) == 0o600


def test_new_pause_replaces_old_one_entirely(cas: Callable[..., int], cfg: AppConfig) -> None:
    assert cas("pause", "--indefinite", "--reason", "old") == 0
    assert cas("pause", "--hours", "2") == 0
    assert _saved(cfg) == {
        "paused_until": "2027-01-15T10:00:00Z",
        "paused_at": "2027-01-15T08:00:00Z",
    }


@pytest.mark.parametrize("hours", ["0", "-1", "nan", "inf", "1e9", "1e308"])
def test_rejected_hours_keep_saved_pause(
    cas: Callable[..., int], cfg: AppConfig, capsys: pytest.CaptureFixture[str], hours: str
) -> None:
    assert cas("pause", "--indefinite") == 0
    before = _saved(cfg)
    assert cas("pause", "--hours", hours) == 1
    assert "--hours" in capsys.readouterr().err
    assert _saved(cfg) == before


def test_hours_and_indefinite_cannot_be_combined(cas: Callable[..., int], cfg: AppConfig) -> None:
    with pytest.raises(SystemExit) as exc:
        cas("pause", "--hours", "2", "--indefinite")
    assert exc.value.code == 2
    assert not (cfg.state_dir / PAUSE_STATE_FILE).exists()


def test_resume_clears_pause_and_is_idempotent(cas: Callable[..., int], cfg: AppConfig) -> None:
    assert cas("resume") == 0  # not even a state directory yet
    assert not cfg.state_dir.exists()
    assert cas("pause") == 0
    assert cas("resume") == 0
    assert not (cfg.state_dir / PAUSE_STATE_FILE).exists()
    assert cas("resume") == 0


def test_pause_and_resume_work_while_run_lock_is_held(
    cas: Callable[..., int], cfg: AppConfig
) -> None:
    with RunLock(cfg.state_dir, command="export"):
        assert cas("pause") == 0
        assert load_pause(cfg.state_dir, now_ts=NOW) is not None
        assert cas("resume") == 0
        assert load_pause(cfg.state_dir, now_ts=NOW) is None


def test_timed_pause_expires_without_cleanup(cfg: AppConfig) -> None:
    baseline = _freshness(cfg)
    save_pause(cfg.state_dir, now_ts=NOW, hours=1)
    before = (cfg.state_dir / PAUSE_STATE_FILE).read_bytes()

    assert load_pause(cfg.state_dir, now_ts=NOW + HOUR - 1) is not None
    assert load_pause(cfg.state_dir, now_ts=NOW + HOUR) is None
    assert _freshness(cfg, NOW + HOUR - 1).summary.startswith("paused_until=2027-01-15T09:00:00Z")
    assert _freshness(cfg, NOW + HOUR) == baseline
    assert "pause" not in evaluate_health(cfg, now_ts=NOW + HOUR).checks
    assert (cfg.state_dir / PAUSE_STATE_FILE).read_bytes() == before


def test_fractional_pause_never_ends_early(cfg: AppConfig) -> None:
    save_pause(cfg.state_dir, now_ts=NOW + 0.9, hours=1)
    assert load_pause(cfg.state_dir, now_ts=NOW + 0.9 + HOUR - 0.01) is not None


def test_reason_is_cleaned_and_limited(cfg: AppConfig) -> None:
    save_pause(
        cfg.state_dir, now_ts=NOW, hours=1, reason="\x1b[31mred\x07\nline \udcff" + "x" * 500
    )
    reason = _saved(cfg)["reason"]
    assert reason.startswith("red line ?xxx")
    assert len(reason) == MAX_REASON_CHARS

    # A hand-edited file gets the same treatment when it is read.
    raw = {**_saved(cfg), "reason": "\x1b]0;title\x07ok\udcff" + "y" * 500}
    (cfg.state_dir / PAUSE_STATE_FILE).write_text(json.dumps(raw), encoding="utf-8")
    pause = load_pause(cfg.state_dir, now_ts=NOW)
    assert pause is not None
    assert pause.reason.startswith("ok?yyy")
    assert len(pause.reason) == MAX_REASON_CHARS


def test_all_status_outputs_show_timed_pause(
    cas: Callable[..., int], cfg: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    overall = evaluate_health(cfg, now_ts=NOW).overall
    assert cas("pause", "--hours", "2", "--reason", "<b>a|b</b> " + "z" * 300) == 0
    capsys.readouterr()
    end = "2027-01-15T10:00:00Z"

    assert cas("status") == 0
    text = capsys.readouterr().out
    assert f"[OK] freshness: paused_until={end}; lock_held=False" in text
    assert f"Overall: {overall.upper()}" in text

    assert cas("status", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["overall"] == overall
    assert payload["checks"]["pause"]["paused_until"] == end
    assert payload["checks"]["pause"]["paused_at"] == "2027-01-15T08:00:00Z"
    assert payload["checks"]["pause"]["reason"].startswith("<b>a|b</b>")

    assert cas("status", "--swiftbar") == 0
    menu = capsys.readouterr().out
    assert f"[OK] Freshness: paused_until={end}" in menu
    assert "|" not in menu

    dash = cfg.state_dir.parent / "dash.html"
    assert cas("status", "--html", str(dash)) == 0
    page = dash.read_text(encoding="utf-8")
    assert f"paused_until={end}" in page
    assert "<b>" not in page


@pytest.mark.parametrize(
    ("age", "status"),
    [(INDEFINITE_PAUSE_WARN_SECONDS - 1, "ok"), (INDEFINITE_PAUSE_WARN_SECONDS, "warn")],
)
def test_indefinite_pause_warns_after_seven_days(cfg: AppConfig, age: float, status: str) -> None:
    assert INDEFINITE_PAUSE_WARN_SECONDS == 7 * 24 * 3600
    save_pause(cfg.state_dir, now_ts=NOW, hours=None)
    layer = _freshness(cfg, NOW + age)
    assert layer.status == status
    assert layer.summary.startswith("paused_until=indefinite since 2027-01-15T08:00:00Z")


def test_long_timed_pause_does_not_warn(cfg: AppConfig) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=24 * 30)
    assert _freshness(cfg, NOW + 2 * INDEFINITE_PAUSE_WARN_SECONDS).status == "ok"


GOOD_START = '"paused_at": "2027-01-15T08:00:00Z"'


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{not json",
        b"\xff\xfe",
        b"[]",
        b"[" * 200_000,
        b"{}",
        b'{"paused_until": "indefinite"}',
        b'{"paused_until": 5, ' + GOOD_START.encode() + b"}",
        b'{"paused_until": "tomorrow", ' + GOOD_START.encode() + b"}",
        b'{"paused_until": "2027-01-15T10:00:00", ' + GOOD_START.encode() + b"}",
        b'{"paused_until": "9999-12-31T23:59:59-23:59", ' + GOOD_START.encode() + b"}",
        b'{"paused_until": "indefinite", "reason": 5, ' + GOOD_START.encode() + b"}",
    ],
)
def test_invalid_file_warns_and_nothing_is_paused(
    cas: Callable[..., int],
    cfg: AppConfig,
    capsys: pytest.CaptureFixture[str],
    content: bytes,
) -> None:
    cfg.state_dir.mkdir()
    (cfg.state_dir / PAUSE_STATE_FILE).write_bytes(content)
    with pytest.raises(PauseStateError):
        load_pause(cfg.state_dir, now_ts=NOW)

    layer = _freshness(cfg)
    assert layer.status == "warn"
    assert layer.summary.startswith(PAUSE_STATE_FILE)
    assert "paused_until" not in layer.summary

    for argv in (("status",), ("status", "--json"), ("status", "--swiftbar")):
        assert cas(*argv) == 0
        assert PAUSE_STATE_FILE in capsys.readouterr().out
    assert (cfg.state_dir / PAUSE_STATE_FILE).read_bytes() == content

    assert cas("resume") == 0
    assert _freshness(cfg).status == "ok"


def test_symlinked_file_is_refused_and_replaced_not_followed(cfg: AppConfig) -> None:
    cfg.state_dir.mkdir()
    target = cfg.state_dir.parent / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = cfg.state_dir / PAUSE_STATE_FILE
    link.symlink_to(target)
    assert _freshness(cfg).status == "warn"
    save_pause(cfg.state_dir, now_ts=NOW, hours=1)
    assert not link.is_symlink()
    assert target.read_text(encoding="utf-8") == "{}"


def test_unusable_path_fails_cleanly(
    cas: Callable[..., int], cfg: AppConfig, capsys: pytest.CaptureFixture[str]
) -> None:
    (cfg.state_dir / PAUSE_STATE_FILE).mkdir(parents=True)
    assert _freshness(cfg).status == "warn"
    for command in ("pause", "resume"):
        assert cas(command) == 1
        assert PAUSE_STATE_FILE in capsys.readouterr().err


def test_permission_error_on_read_is_reported(cfg: AppConfig) -> None:
    save_pause(cfg.state_dir, now_ts=NOW, hours=1)
    with (
        patch("cloudalbumsync.pause.PinnedDir.read_text", side_effect=PermissionError("denied")),
        pytest.raises(PauseStateError, match=PAUSE_STATE_FILE),
    ):
        load_pause(cfg.state_dir, now_ts=NOW)


def test_clear_pause_tolerates_missing_state_dir(tmp_path: Path) -> None:
    clear_pause(tmp_path.resolve() / "missing")
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("redact", [False, True])
def test_doctor_checks_are_unchanged_by_pause(cfg: AppConfig, redact: bool) -> None:
    (cfg.state_dir / LOCK_DIR_NAME).mkdir(parents=True)  # no owner file: a stale lock

    def _doctor() -> dict[str, Any]:
        with (
            patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70"),
            patch("cloudalbumsync.health.time.time", return_value=NOW),
        ):
            return run_doctor(cfg, redact=redact)

    before = _doctor()
    save_pause(cfg.state_dir, now_ts=NOW, hours=2)
    saved = (cfg.state_dir / PAUSE_STATE_FILE).read_bytes()
    after = _doctor()

    assert before["checks"]["lock"]["stale"] is True
    assert before["checks"]["photos_sqlite"].startswith("ERROR")
    assert after["checks"].pop("pause")["paused_until"] == "2027-01-15T10:00:00Z"
    assert after["checks"] == before["checks"]
    assert after["overall"] == before["overall"] == "warn"
    old, new = before["layers"][3], after["layers"][3]
    assert new["status"] == old["status"] == "warn"
    assert new["summary"] == f"paused_until=2027-01-15T10:00:00Z; {old['summary']}"
    assert (cfg.state_dir / PAUSE_STATE_FILE).read_bytes() == saved
