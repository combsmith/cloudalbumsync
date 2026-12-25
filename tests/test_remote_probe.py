"""Opt-in read-only NAS probe (`--probe-remote`) for `cas doctor` / `cas status`."""

from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync.cli import _bridge_warnings, _has_error_check, main
from cloudalbumsync.exceptions import CanaryFailedError, RemoteCommandNotAllowedError
from cloudalbumsync.health import _redact_obj, evaluate_health, run_doctor
from cloudalbumsync.models import (
    AppConfig,
    DriftExample,
    FileExpectation,
    HealthLayerStatus,
    HealthReport,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    RemoteDriftResult,
    RemoteProbeResult,
    SidecarCheckResult,
    SpoolConfig,
    SyncedAssetRecord,
)
from cloudalbumsync.remediation import HINTS, probe_hints
from cloudalbumsync.remote_probe import (
    CALL_TIMEOUT_SECONDS,
    PROBE_BUDGET_SECONDS,
    PROBE_STATES,
    READ_ONLY_PROGRAMS,
    REMOTE_PROBE_FILE,
    ProbeBudget,
    classify_ssh_failure,
    load_saved_probe,
    parse_df_available_bytes,
    probe_remote,
    run_remote_readonly,
    save_probe,
)
from cloudalbumsync.sanitizers import redact_literal_tokens
from cloudalbumsync.sync_db import SYNC_STATE_DB_NAME, SyncStateStore
from cloudalbumsync.transfer import (
    LAST_BACKUP_STAMP,
    MARKER_FILENAME,
    parse_remote_marker,
    read_remote_library_marker,
    verify_remote_library_marker,
)

LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
OTHER_UUID = "99999999-8888-4777-8666-555555555555"
DF_OUT = (
    "Filesystem     1024-blocks      Used Available Capacity Mounted on\n"
    "/dev/md0        1000000000 400000000 600000000      40% /volume1\n"
)
MARKER_OK = json.dumps({"library_uuid": LIB_UUID, "created_at": 1.0})
TRUSTED = "cloudalbumsync.transfer.resolve_trusted_binary"

ISSUED_REMOTE_COMMANDS: list[list[str]] = []


def _cfg(root: Path, *, host: str = "nas.example.invalid", user: str = "photos-sync") -> AppConfig:
    spool = root / "spool"
    state = root / "state"
    spool.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(host=host, user=user, remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="disabled"),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


def _proc(rc: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=out, stderr=err)


Step = subprocess.CompletedProcess[str] | BaseException


class FakeRunner:
    """Scripted SSH runner recording every remote argv it is asked to run."""

    def __init__(self, steps: list[Step], *, clock: FakeClock | None = None) -> None:
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self.clock = clock

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        remote = shlex.split(cmd[-1])
        ISSUED_REMOTE_COMMANDS.append(remote)
        self.calls.append({"cmd": cmd, "remote": remote, **kwargs})
        step = self.steps.pop(0)
        if self.clock is not None:
            self.clock.now += (
                float(kwargs.get("timeout", 0))
                if isinstance(step, subprocess.TimeoutExpired)
                else self.clock.per_call
            )
        if isinstance(step, BaseException):
            raise step
        return step

    @property
    def programs(self) -> list[str]:
        return [c["remote"][0] for c in self.calls]


class FakeClock:
    def __init__(self, per_call: float = 0.1) -> None:
        self.now = 1000.0
        self.per_call = per_call

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _trusted_ssh() -> Iterator[None]:
    with patch(TRUSTED, side_effect=lambda n: f"/usr/bin/{n}"):
        yield


def _probe(
    tmp_path: Path,
    steps: list[Step],
    *,
    expected: str | None = LIB_UUID,
    clock: FakeClock | None = None,
) -> tuple[RemoteProbeResult, FakeRunner]:
    runner = FakeRunner(steps, clock=clock)
    kwargs: dict[str, Any] = {"runner": runner}
    if clock is not None:
        kwargs["clock"] = clock
    return probe_remote(_cfg(tmp_path.resolve()), expected, **kwargs), runner


def _timeout() -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd="ssh", timeout=CALL_TIMEOUT_SECONDS)


# --- states -------------------------------------------------------------------------------


def test_probe_ok_reports_free_space(tmp_path: Path) -> None:
    result, runner = _probe(tmp_path, [_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT)])
    assert result.state == "ok"
    assert result.reachable is True
    assert result.partial is False
    assert result.free_bytes == 600000000 * 1024
    assert runner.programs == ["test", "cat", "df"]
    assert runner.calls[0]["remote"] == ["test", "-d", "/volume1/photos"]
    assert runner.calls[1]["remote"] == ["cat", f"/volume1/photos/{MARKER_FILENAME}"]
    assert runner.calls[2]["remote"] == ["df", "-Pk", "/volume1/photos"]
    for call in runner.calls:
        assert call["stdin"] is subprocess.DEVNULL
        assert "input" not in call
        assert "-o" in call["cmd"] and "BatchMode=yes" in call["cmd"]
    assert set(result.to_dict()) == {"state", "reachable", "partial", "free_bytes", "commands_run"}


@pytest.mark.parametrize(
    "first",
    [
        _proc(255, err="ssh: connect to host nas port 22: Connection refused"),
        _proc(255, err="ssh: Could not resolve hostname nas: nodename nor servname provided"),
        _proc(255, err=""),
        subprocess.TimeoutExpired(cmd="ssh", timeout=CALL_TIMEOUT_SECONDS),
        OSError("ssh vanished"),
    ],
)
def test_probe_offline_stops_after_first_call(tmp_path: Path, first: Step) -> None:
    result, runner = _probe(tmp_path, [first])
    expected_state = "unknown" if isinstance(first, OSError) else "offline"
    assert result.state == expected_state
    assert result.reachable is False
    assert len(runner.calls) == 1
    assert runner.calls[0]["timeout"] <= 12
    assert result.free_bytes is None


@pytest.mark.parametrize(
    "stderr",
    [
        "user@nas: Permission denied (publickey).",
        "Host key verification failed.",
        "@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@",
        "No ED25519 host key is known for nas and you have requested strict checking.",
        "Received disconnect: Too many authentication failures",
    ],
)
def test_probe_auth_failure(tmp_path: Path, stderr: str) -> None:
    result, runner = _probe(tmp_path, [_proc(255, err=stderr)])
    assert result.state == "auth_failed"
    assert len(runner.calls) == 1
    assert "nas" not in json.dumps(result.to_dict())


def test_probe_path_missing(tmp_path: Path) -> None:
    result, runner = _probe(tmp_path, [_proc(1)])
    assert result.state == "path_missing"
    assert result.reachable is True
    assert runner.programs == ["test"]


def test_probe_unexpected_test_exit_is_unknown(tmp_path: Path) -> None:
    result, runner = _probe(tmp_path, [_proc(127, err="sh: test: not found")])
    assert result.state == "unknown"
    assert result.reachable is True
    assert runner.programs == ["test"]


def test_probe_marker_missing_is_not_created(tmp_path: Path) -> None:
    err = f"cat: /volume1/photos/{MARKER_FILENAME}: No such file or directory"
    result, runner = _probe(tmp_path, [_proc(), _proc(1, err=err), _proc(out=DF_OUT)])
    assert result.state == "marker_missing"
    assert runner.programs == ["test", "cat", "df"]
    assert all(c["remote"][0] != "tee" for c in runner.calls)
    assert result.free_bytes == 600000000 * 1024


def test_probe_marker_mismatch(tmp_path: Path) -> None:
    body = json.dumps({"library_uuid": OTHER_UUID})
    result, _ = _probe(tmp_path, [_proc(), _proc(out=body), _proc(out=DF_OUT)])
    assert result.state == "marker_mismatch"
    assert OTHER_UUID not in json.dumps(result.to_dict())


@pytest.mark.parametrize("body", ["", " \n", "{not json", "{}", '{"library_uuid": ""}', "[1]"])
def test_probe_marker_corrupt(tmp_path: Path, body: str) -> None:
    result, _ = _probe(tmp_path, [_proc(), _proc(out=body), _proc(out=DF_OUT)])
    assert result.state == "marker_corrupt"


def test_probe_marker_unreadable_is_unknown(tmp_path: Path) -> None:
    result, _ = _probe(
        tmp_path, [_proc(), _proc(1, err="cat: Permission denied"), _proc(out=DF_OUT)]
    )
    assert result.state == "unknown"
    assert result.reachable is True


def test_probe_ssh_failure_on_marker_read(tmp_path: Path) -> None:
    result, runner = _probe(tmp_path, [_proc(), _proc(255, err="Connection reset by peer")])
    assert result.state == "offline"
    assert runner.programs == ["test", "cat"]


def test_probe_unknown_local_library_still_reports_reachability(tmp_path: Path) -> None:
    result, runner = _probe(
        tmp_path, [_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT)], expected=None
    )
    assert result.state == "unknown"
    assert result.reachable is True
    assert result.free_bytes == 600000000 * 1024
    assert runner.programs == ["test", "cat", "df"]
    missing, _ = _probe(tmp_path, [_proc(), _proc(1), _proc(out=DF_OUT)], expected=None)
    assert missing.state == "marker_missing"


def test_probe_df_failures_keep_state_without_free_space(tmp_path: Path) -> None:
    for df_step in (_proc(1, err="df: no"), _proc(out="garbage"), _proc(255)):
        result, _ = _probe(tmp_path, [_proc(), _proc(out=MARKER_OK), df_step])
        assert result.state == "ok"
        assert result.free_bytes is None
        assert result.partial is False


def test_probe_later_timeout_marks_partial(tmp_path: Path) -> None:
    result, _ = _probe(tmp_path, [_proc(), _timeout()])
    assert result.state == "unknown"
    assert result.partial is True
    df_result, _ = _probe(tmp_path, [_proc(), _proc(out=MARKER_OK), _timeout()])
    assert df_result.state == "ok"
    assert df_result.partial is True
    assert df_result.free_bytes is None


def test_probe_states_are_closed_set(tmp_path: Path) -> None:
    assert set(PROBE_STATES) == {
        "ok",
        "offline",
        "auth_failed",
        "path_missing",
        "marker_missing",
        "marker_mismatch",
        "marker_corrupt",
        "unknown",
    }


def test_probe_invalid_remote_path_starts_no_ssh(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    bad = AppConfig(
        state_dir=cfg.state_dir,
        spool=cfg.spool,
        nas=NasConfig(host=cfg.nas.host, user=cfg.nas.user, remote_path="relative/../x"),
        immich=cfg.immich,
        photos=cfg.photos,
    )
    runner = FakeRunner([])
    result = probe_remote(bad, LIB_UUID, runner=runner)
    assert result.state == "unknown"
    assert runner.calls == []


def test_probe_untrusted_ssh_binary_is_unknown(tmp_path: Path) -> None:
    from cloudalbumsync.exceptions import UnsafePathError

    runner = FakeRunner([])
    with patch(TRUSTED, side_effect=UnsafePathError("no ssh")):
        result = probe_remote(_cfg(tmp_path.resolve()), LIB_UUID, runner=runner)
    assert result.state == "unknown"
    assert result.reachable is False
    assert runner.calls == []


# --- time budget --------------------------------------------------------------------------


def test_budget_shared_across_calls_and_marks_partial(tmp_path: Path) -> None:
    clock = FakeClock(per_call=11.0)
    result, runner = _probe(
        tmp_path, [_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT)], clock=clock
    )
    # 11 s + 11 s > 20 s: the df call must never start.
    assert runner.programs == ["test", "cat"]
    assert result.state == "ok"
    assert result.partial is True
    assert result.free_bytes is None
    assert runner.calls[0]["timeout"] == pytest.approx(CALL_TIMEOUT_SECONDS)
    assert runner.calls[1]["timeout"] == pytest.approx(PROBE_BUDGET_SECONDS - 11.0)


def test_budget_spent_before_marker_read(tmp_path: Path) -> None:
    clock = FakeClock(per_call=20.0)
    result, runner = _probe(tmp_path, [_proc()], clock=clock)
    assert runner.programs == ["test"]
    assert result.state == "unknown"
    assert result.reachable is True
    assert result.partial is True


def test_budget_object_is_reusable() -> None:
    clock = FakeClock()
    budget = ProbeBudget(5.0, clock=clock)
    assert budget.remaining() == pytest.approx(5.0)
    assert budget.call_timeout() == pytest.approx(5.0)
    clock.now += 3.0
    assert budget.call_timeout() == pytest.approx(2.0)
    clock.now += 10.0
    assert budget.remaining() == 0.0
    assert budget.spent is True
    big = ProbeBudget(clock=clock)
    assert big.call_timeout() == pytest.approx(CALL_TIMEOUT_SECONDS)
    assert CALL_TIMEOUT_SECONDS <= 12
    assert PROBE_BUDGET_SECONDS == 20


def test_helper_skips_when_budget_spent(tmp_path: Path) -> None:
    clock = FakeClock()
    budget = ProbeBudget(1.0, clock=clock)
    clock.now += 2.0
    runner = FakeRunner([])
    res = run_remote_readonly(
        _cfg(tmp_path.resolve()), ["test", "-d", "/x"], budget=budget, runner=runner
    )
    assert res.status == "skipped"
    assert runner.calls == []


# --- allow-list ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["tee", "/volume1/photos/x"],
        ["rm", "-rf", "/"],
        ["/bin/cat", "/etc/passwd"],
        ["sh", "-c", "cat x"],
        [],
    ],
)
def test_helper_rejects_programs_outside_allow_list(tmp_path: Path, argv: list[str]) -> None:
    runner = FakeRunner([])
    with pytest.raises(RemoteCommandNotAllowedError):
        run_remote_readonly(_cfg(tmp_path.resolve()), argv, budget=ProbeBudget(), runner=runner)
    assert runner.calls == []


# --- helpers ------------------------------------------------------------------------------


def test_classify_ssh_failure() -> None:
    assert classify_ssh_failure("Permission denied (publickey,password).") == "auth_failed"
    assert classify_ssh_failure("ssh: connect to host x: Operation timed out") == "offline"
    assert classify_ssh_failure("") == "offline"


def test_parse_df_available_bytes() -> None:
    assert parse_df_available_bytes(DF_OUT) == 600000000 * 1024
    assert parse_df_available_bytes("") is None
    assert parse_df_available_bytes("Filesystem\n/dev/x 1 2\n") is None
    assert parse_df_available_bytes("h\n/dev/x 1 2 nope 4% /v\n") is None
    assert parse_df_available_bytes("h\n/dev/x 1 2 -5 4% /v\n") is None


# --- transfer marker behaviour unchanged --------------------------------------------------


def test_parse_remote_marker_states() -> None:
    assert parse_remote_marker(_proc(out=MARKER_OK)).library_uuid == LIB_UUID
    assert parse_remote_marker(_proc(out=MARKER_OK)).state == "present"
    assert parse_remote_marker(_proc(1)).state == "missing"
    assert parse_remote_marker(_proc(0, out="  ")).state == "corrupt"
    assert parse_remote_marker(_proc(1, err="No such file or directory")).state == "missing"
    assert parse_remote_marker(_proc(1, err="Permission denied")).state == "unreadable"
    assert parse_remote_marker(_proc(2)).state == "unreadable"
    assert parse_remote_marker(_proc(out="{bad")).state == "corrupt"
    assert parse_remote_marker(_proc(out="{}")).state == "unidentified"


def test_read_remote_library_marker_is_read_only(tmp_path: Path) -> None:
    runner = MagicMock(return_value=_proc(1))
    marker = read_remote_library_marker(_cfg(tmp_path.resolve()), runner=runner)
    assert marker.state == "missing"
    assert runner.call_count == 1
    assert shlex.split(runner.call_args.args[0][-1])[0] == "cat"


def test_transfer_still_creates_marker_on_first_use(tmp_path: Path) -> None:
    # test -d, own marker, readlink, parent marker, subfolder listing, then the write.
    runner = MagicMock(
        side_effect=[_proc(), _proc(1), _proc(0, "/volume1/photos\n"), _proc(1), _proc(), _proc()]
    )
    verify_remote_library_marker(_cfg(tmp_path.resolve()), LIB_UUID, runner=runner)
    assert runner.call_count == 6
    write = runner.call_args_list[5]
    assert shlex.split(write.args[0][-1]) == ["tee", f"/volume1/photos/{MARKER_FILENAME}"]
    assert json.loads(write.kwargs["input"])["library_uuid"] == LIB_UUID


@pytest.mark.parametrize("body", ["", " \n"])
def test_transfer_refuses_empty_marker_without_overwriting(tmp_path: Path, body: str) -> None:
    from cloudalbumsync.exceptions import RemoteLibraryMismatchError

    runner = MagicMock(side_effect=[_proc(), _proc(out=body)])
    with pytest.raises(RemoteLibraryMismatchError, match="empty marker file"):
        verify_remote_library_marker(_cfg(tmp_path.resolve()), LIB_UUID, runner=runner)
    assert runner.call_count == 2


def test_transfer_marker_errors_unchanged(tmp_path: Path) -> None:
    from cloudalbumsync.exceptions import RemoteLibraryMismatchError, TransferError

    cfg = _cfg(tmp_path.resolve())
    with pytest.raises(RemoteLibraryMismatchError, match="Corrupt remote marker"):
        verify_remote_library_marker(
            cfg, LIB_UUID, runner=MagicMock(side_effect=[_proc(), _proc(out="{x")])
        )
    with pytest.raises(TransferError, match="exit=2"):
        verify_remote_library_marker(
            cfg, LIB_UUID, runner=MagicMock(side_effect=[_proc(), _proc(2)])
        )
    verify_remote_library_marker(
        cfg,
        LIB_UUID,
        runner=MagicMock(
            side_effect=[
                _proc(),
                _proc(out=MARKER_OK),
                _proc(0, "/volume1/photos\n"),
                _proc(1),
                _proc(),
            ]
        ),
    )


# --- health / doctor / status -------------------------------------------------------------


def _probe_result(state: str, **kw: Any) -> RemoteProbeResult:
    return RemoteProbeResult(state=state, reachable=state != "offline", **kw)


@pytest.mark.parametrize("state", [s for s in PROBE_STATES if s != "ok"])
def test_non_ok_probe_warns_transfer_layer(tmp_path: Path, state: str) -> None:
    cfg = _cfg(tmp_path.resolve())
    report = evaluate_health(cfg, nas_probe=_probe_result(state))
    transfer = next(layer for layer in report.layers if layer.layer == "transfer")
    assert transfer.status == "warn"
    assert report.overall == "warn"
    assert report.checks["nas_probe"]["state"] == state
    assert transfer.details["nas_probe"]["state"] == state


def test_ok_probe_keeps_transfer_ok(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    report = evaluate_health(cfg, nas_probe=_probe_result("ok", free_bytes=5 * 1024**3))
    transfer = next(layer for layer in report.layers if layer.layer == "transfer")
    assert transfer.status == "ok"
    assert report.checks["nas_probe"]["free_bytes"] == 5 * 1024**3
    assert "NAS probe=ok" in transfer.summary
    partial = evaluate_health(cfg, nas_probe=_probe_result("ok", partial=True))
    assert "partial" in next(x for x in partial.layers if x.layer == "transfer").summary
    assert "nas_probe" not in evaluate_health(cfg).checks


def _no_canary() -> Any:
    return (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": LIB_UUID},
        ),
    )


def test_doctor_without_flag_starts_no_ssh(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    canary_a, canary_b = _no_canary()
    with canary_a, canary_b, patch("cloudalbumsync.remote_probe.probe_remote") as probe:
        report = run_doctor(cfg)
    probe.assert_not_called()
    assert "nas_probe" not in report["checks"]


def test_doctor_with_flag_uses_library_uuid(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    runner = FakeRunner([_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT)])
    canary_a, canary_b = _no_canary()
    with canary_a, canary_b:
        report = run_doctor(cfg, probe_remote=True, runner=runner)
    assert report["checks"]["nas_probe"]["state"] == "ok"
    assert len(runner.calls) == 3


def test_doctor_unreadable_library_reports_unknown_identity(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    runner = FakeRunner([_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT)])
    with (
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            side_effect=CanaryFailedError("no FDA"),
        ),
    ):
        report = run_doctor(cfg, probe_remote=True, runner=runner)
    assert report["checks"]["nas_probe"]["state"] == "unknown"
    assert report["checks"]["nas_probe"]["reachable"] is True


def test_doctor_redacts_configured_nas_values(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve(), host="mynas", user="sync")
    leaky = HealthReport(
        overall="warn",
        generated_at=1.0,
        layers=(
            HealthLayerStatus(
                layer="transfer",
                status="warn",
                summary="mynas unreachable at /volume1/photos/cas for sync; 3 synced",
                details={"note": ["mynas:22", "sync"]},
            ),
        ),
    )
    canary_a, canary_b = _no_canary()
    with canary_a, canary_b, patch("cloudalbumsync.health.evaluate_health", return_value=leaky):
        report = run_doctor(cfg, redact=True)
    text = json.dumps(report)
    assert "mynas" not in text
    assert "/volume1/photos" not in text
    assert '"sync"' not in text and "for sync;" not in text
    assert "3 synced" in text
    assert "<HOST>" in text and "<USER>" in text and "<REMOTE_PATH>" in text


@pytest.mark.parametrize(
    ("host", "user"), [("transfer", "ok"), ("bridge", "warn"), ("spool", "marker_missing")]
)
def test_doctor_redaction_keeps_enum_fields(tmp_path: Path, host: str, user: str) -> None:
    cfg = _cfg(tmp_path.resolve(), host=host, user=user)
    probe = RemoteProbeResult(state="marker_missing", reachable=True)
    plain = evaluate_health(cfg, nas_probe=probe).to_dict()
    canary_a, canary_b = _no_canary()
    with (
        canary_a,
        canary_b,
        patch("cloudalbumsync.health.remote_probe.probe_remote", return_value=probe),
    ):
        report = run_doctor(cfg, redact=True, probe_remote=True)
    assert report["overall"] == plain["overall"]
    assert [(la["layer"], la["status"]) for la in report["layers"]] == [
        (la["layer"], la["status"]) for la in plain["layers"]
    ]
    assert report["checks"]["nas_probe"]["state"] == "marker_missing"


def test_redact_obj_enum_keys_still_scrub_sensitive_text() -> None:
    literals = {"sync": "<USER>"}
    out = _redact_obj(
        {"status": f"sync {LIB_UUID}", "note": "sync", "state": {"note": "sync"}}, literals
    )
    assert out == {"status": "sync <UUID>", "note": "<USER>", "state": {"note": "<USER>"}}


def test_redact_literal_tokens_matches_whole_tokens() -> None:
    values = {"sync": "<USER>", "mynas": "<HOST>", "/volume1/photos": "<REMOTE_PATH>"}
    out = redact_literal_tokens("sync synced resync mynas mynas2 /volume1/photos/x", values)
    assert out == "<USER> synced resync <HOST> mynas2 <REMOTE_PATH>/x"
    assert redact_literal_tokens("abc", {"": "<X>"}) == "abc"


def _cli_cfg(tmp_path: Path) -> Path:
    from cloudalbumsync.config import render_default_config

    root = tmp_path.resolve()
    path = root / "config.yaml"
    path.write_text(
        render_default_config()
        .replace("~/Library/Application Support/CloudAlbumSync", str(root / "state"))
        .replace("~/Library/Caches/CloudAlbumSync/spool", str(root / "spool")),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _ssh_guard() -> tuple[Any, list[list[str]]]:
    seen: list[list[str]] = []
    real: Callable[..., Any] = subprocess.run

    def guard(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and cmd and str(cmd[0]).endswith("ssh"):
            seen.append(cmd)
            ISSUED_REMOTE_COMMANDS.append(shlex.split(cmd[-1]))
            return _proc(255, err="Connection refused")
        return real(cmd, *args, **kwargs)

    return patch("subprocess.run", side_effect=guard), seen


def test_cli_status_and_doctor_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = _cli_cfg(tmp_path)
    guard, seen = _ssh_guard()
    canary_a, canary_b = _no_canary()
    with guard, canary_a, canary_b:
        assert main(["--config", str(cfg_path), "status", "--json"]) == 0
        assert "nas_probe" not in json.loads(capsys.readouterr().out)["checks"]
        assert main(["--config", str(cfg_path), "doctor", "--json"]) == 0
        capsys.readouterr()
        assert seen == []
        assert main(["status", "--sandbox", "--probe-remote"]) == 0
        capsys.readouterr()
        assert seen == []

        assert main(["--config", str(cfg_path), "status", "--json", "--probe-remote"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["checks"]["nas_probe"]["state"] == "offline"
        assert len(seen) == 1
        assert main(["--config", str(cfg_path), "status", "--probe-remote"]) == 0
        assert "[WARN] transfer" in capsys.readouterr().out
        assert main(["--config", str(cfg_path), "doctor", "--probe-remote", "--redact"]) == 0
        doc = json.loads(capsys.readouterr().out)
        assert doc["checks"]["nas_probe"]["state"] == "offline"
    assert len(seen) == 3


def test_cli_status_probe_with_unreadable_library(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _cli_cfg(tmp_path)
    fake = MagicMock(return_value=_probe_result("unknown"))
    with (
        patch("cloudalbumsync.cli.probe_remote", fake),
        patch(
            "cloudalbumsync.cli.verify_photos_library_schema",
            side_effect=CanaryFailedError("no FDA"),
        ),
    ):
        assert main(["--config", str(cfg_path), "status", "--json", "--probe-remote"]) == 0
    assert fake.call_args.args[1] is None
    assert json.loads(capsys.readouterr().out)["checks"]["nas_probe"]["state"] == "unknown"


# --- archive sample -----------------------------------------------------------------------

ASSET_UUID = "11111111-2222-4333-8444-555555555555"
AWKWARD = (
    "2024/07/05/\u00c9t\u00e9 (1)_ABCD1234.heic",
    '2024/07/05/it\'s "q" $HOME `id`.jpg',
    "2024/07/05/-dash.jpg",
    "-top.jpg",
)


def _seed(root: Path, files: dict[str, int | None], *, uuid: str = ASSET_UUID) -> AppConfig:
    """Record one synced asset whose files have the given baseline sizes (None: no baseline)."""
    cfg = _cfg(root)
    store = SyncStateStore(cfg.state_dir)
    store.upsert_synced_assets([SyncedAssetRecord(uuid, 1.0, "sig", tuple(files), 5.0)])
    store.replace_file_expectations(
        [
            FileExpectation(rel, uuid, size, 1, None, 5.0)
            for rel, size in files.items()
            if size is not None
        ]
    )
    return cfg


def _ok_steps(*more: Step) -> list[Step]:
    return [_proc(), _proc(out=MARKER_OK), _proc(out=DF_OUT), *more]


def _stat_out(sizes: dict[str, int]) -> str:
    return "".join(f"{size} /volume1/photos/{rel}\n" for rel, size in sizes.items())


@pytest.mark.parametrize(
    ("system", "template"),
    [
        ("Linux", ["stat", "-c", "%s %n", "--"]),
        ("FreeBSD", ["stat", "-f", "%z %N", "--"]),
    ],
)
def test_sample_checks_awkward_names(tmp_path: Path, system: str, template: list[str]) -> None:
    files: dict[str, int | None] = dict.fromkeys(AWKWARD, 10)
    cfg = _seed(tmp_path.resolve(), files)
    runner = FakeRunner(
        _ok_steps(_proc(out=f"{system}\n"), _proc(out=_stat_out(dict.fromkeys(AWKWARD, 10))))
    )
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.drift == RemoteDriftResult(state="ok", checked=4)
    assert runner.programs == ["test", "cat", "df", "uname", "stat"]
    assert runner.calls[3]["remote"] == ["uname", "-s"]
    sent = runner.calls[4]["remote"]
    assert sent[:4] == template
    assert sorted(sent[4:]) == sorted(f"/volume1/photos/{rel}" for rel in AWKWARD)
    assert runner.calls[4]["errors"] == "surrogateescape"


def test_sample_reports_missing_mismatch_and_no_baseline(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {"a.jpg": 10, "b.jpg": 10, "c.jpg": None, "d.jpg": 10})
    err = (
        "stat: can't stat '/volume1/photos/a.jpg': No such file or directory\n"
        "stat: can't stat '/volume1/photos/d.jpg': Permission denied\n"
    )
    stat = _proc(1, out=_stat_out({"b.jpg": 4, "c.jpg": 7}), err=err)
    result = probe_remote(cfg, LIB_UUID, runner=FakeRunner(_ok_steps(_proc(out="Linux\n"), stat)))
    assert result.state == "ok"
    assert result.partial is False
    assert result.drift == RemoteDriftResult(
        state="drift",
        checked=3,
        missing=1,
        size_mismatch=1,
        no_baseline=1,
        not_verified=1,
        examples=(DriftExample("missing", "a.jpg"), DriftExample("size_mismatch", "b.jpg")),
    )


def test_unsendable_names_are_not_verified_and_never_sent(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {"a.jpg": 1, "b\nc.jpg": 1, "d\\e.jpg": 1, "../x.jpg": 1})
    runner = FakeRunner(_ok_steps(_proc(out="Linux"), _proc(out=_stat_out({"a.jpg": 1}))))
    drift = probe_remote(cfg, LIB_UUID, runner=runner).drift
    assert drift == RemoteDriftResult(state="ok", checked=1, not_verified=3)
    assert runner.calls[-1]["remote"][4:] == ["/volume1/photos/a.jpg"]

    only_bad = _seed(tmp_path.resolve() / "bad", {"b\nc.jpg": 1})
    quiet = FakeRunner(_ok_steps())
    drift = probe_remote(only_bad, LIB_UUID, runner=quiet).drift
    assert drift == RemoteDriftResult(state="unknown", not_verified=1)


@pytest.mark.parametrize(
    "uname", [_proc(out="SunOS\n"), _proc(out=""), _proc(127, err="sh: uname: not found")]
)
def test_unrecognised_system_issues_no_file_commands(
    tmp_path: Path, uname: subprocess.CompletedProcess[str]
) -> None:
    cfg = _seed(tmp_path.resolve(), {"a.jpg": 1})
    runner = FakeRunner(_ok_steps(uname))
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.state == "ok"
    assert result.drift == RemoteDriftResult(state="unknown", not_verified=1)
    assert runner.programs == ["test", "cat", "df", "uname"]


def test_sample_skipped_unless_state_is_ok(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {"a.jpg": 1})
    runner = FakeRunner([_proc(), _proc(1), _proc(out=DF_OUT)])
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.state == "marker_missing"
    assert result.drift is None
    assert "drift" not in result.to_dict()


def test_spooled_files_are_left_out(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {"2024/a.jpg": 1, "2024/b.jpg": 1})
    (cfg.spool.dir / "2024").mkdir()
    (cfg.spool.dir / "2024" / "a.jpg").write_bytes(b"x")
    runner = FakeRunner(_ok_steps(_proc(out="Linux"), _proc(out=_stat_out({"2024/b.jpg": 1}))))
    drift = probe_remote(cfg, LIB_UUID, runner=runner).drift
    assert drift == RemoteDriftResult(state="ok", checked=1)
    assert runner.calls[-1]["remote"][4:] == ["/volume1/photos/2024/b.jpg"]

    (cfg.spool.dir / "2024" / "b.jpg").write_bytes(b"x")
    runner = FakeRunner(_ok_steps())
    assert probe_remote(cfg, LIB_UUID, runner=runner).drift is None


def test_old_database_without_expectations_checks_presence_only(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {"a.jpg": 1})
    with sqlite3.connect(cfg.state_dir / SYNC_STATE_DB_NAME) as conn:
        conn.execute("DROP TABLE file_expectations")
    conn.close()
    runner = FakeRunner(_ok_steps(_proc(out="Linux"), _proc(out=_stat_out({"a.jpg": 99}))))
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.drift == RemoteDriftResult(state="ok", checked=1, no_baseline=1)


def test_unreadable_database_reports_unknown_drift(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    (cfg.state_dir / SYNC_STATE_DB_NAME).write_bytes(b"not a database, just some text")
    runner = FakeRunner(_ok_steps())
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.state == "ok"
    assert result.drift == RemoteDriftResult(state="unknown")


def _seed_two_batches(root: Path) -> tuple[AppConfig, list[str]]:
    names = [f"2024/07/05/{'x' * 200}_{n:04d}.jpg" for n in range(200)]
    return _seed(root, dict.fromkeys(names, 1)), names


def _echo_stat(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return _proc(out="".join(f"1 {path}\n" for path in shlex.split(cmd[-1])[4:]))


class EchoRunner(FakeRunner):
    """Scripted runner that answers `stat` with size 1 for every path once steps run out."""

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if not self.steps:
            self.steps.append(_echo_stat(cmd))
        return super().__call__(cmd, **kwargs)


def test_probe_sample_follows_the_iso_week(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    SyncStateStore(cfg.state_dir).upsert_synced_assets(
        [
            SyncedAssetRecord(f"{n:08X}-2222-4333-8444-555555555555", 1.0, "s", (f"{n}.jpg",), 5.0)
            for n in range(500)
        ]
    )
    sunday = 1_804_982_400.0  # 2027-03-14T00:00Z; the next day starts a new ISO week
    sent: list[set[str]] = []
    for now_ts in (sunday, sunday + 3600, sunday + 86400):
        runner = EchoRunner(_ok_steps(_proc(out="Linux")))
        result = probe_remote(cfg, LIB_UUID, runner=runner, now_ts=now_ts)
        assert result.drift is not None
        assert result.drift.no_baseline == result.drift.checked >= 200
        sent.append({p for c in runner.calls[4:] for p in c["remote"][4:]})
    assert sent[0] == sent[1] != sent[2]


def test_large_sample_is_split_into_batches(tmp_path: Path) -> None:
    cfg, names = _seed_two_batches(tmp_path.resolve())
    runner = EchoRunner(_ok_steps(_proc(out="Linux")))
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert runner.programs[4:] == ["stat", "stat"]
    assert result.drift == RemoteDriftResult(state="ok", checked=len(names))


def test_budget_exhaustion_keeps_partial_counts(tmp_path: Path) -> None:
    cfg, names = _seed_two_batches(tmp_path.resolve())
    runner = EchoRunner(_ok_steps(_proc(out="Linux")), clock=FakeClock(per_call=4.0))
    assert runner.clock is not None
    result = probe_remote(cfg, LIB_UUID, runner=runner, clock=runner.clock)
    # Five 4 s calls spend the 20 s budget, so the second batch never starts.
    assert runner.programs == ["test", "cat", "df", "uname", "stat"]
    assert result.partial is True
    assert result.drift is not None
    assert result.drift.state == "ok"
    assert 0 < result.drift.checked < len(names)
    assert result.drift.checked + result.drift.not_verified == len(names)


@pytest.mark.parametrize("step", [_timeout(), _proc(255, err="Connection reset by peer")])
def test_sample_call_failure_stops_the_comparison(tmp_path: Path, step: Step) -> None:
    cfg, names = _seed_two_batches(tmp_path.resolve())
    runner = FakeRunner(_ok_steps(_proc(out="Linux"), step))
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.drift == RemoteDriftResult(state="unknown", not_verified=len(names))
    assert result.partial is isinstance(step, subprocess.TimeoutExpired)

    detect = FakeRunner(_ok_steps(step))
    result = probe_remote(cfg, LIB_UUID, runner=detect)
    assert detect.programs[-1] == "uname"
    assert result.partial is isinstance(step, subprocess.TimeoutExpired)


@pytest.mark.parametrize(
    ("drift", "status"),
    [
        (RemoteDriftResult(state="drift", checked=2, missing=1), "warn"),
        (RemoteDriftResult(state="drift", checked=2, size_mismatch=1), "warn"),
        (RemoteDriftResult(state="ok", checked=2, no_baseline=2, not_verified=1), "ok"),
        (RemoteDriftResult(state="unknown", not_verified=2), "ok"),
    ],
)
def test_drift_sets_transfer_status(tmp_path: Path, drift: RemoteDriftResult, status: str) -> None:
    report = evaluate_health(_cfg(tmp_path.resolve()), nas_probe=_probe_result("ok", drift=drift))
    transfer = next(layer for layer in report.layers if layer.layer == "transfer")
    assert transfer.status == status
    assert f"{drift.missing} missing" in transfer.summary
    assert f"{drift.not_verified} not verified" in transfer.summary
    assert report.checks["nas_probe"]["drift"]["no_baseline"] == drift.no_baseline


def test_doctor_shows_examples_and_redacts_them(tmp_path: Path) -> None:
    name = "2024/07/05/Anna birthday_ABCD1234.heic"
    cfg = _seed(tmp_path.resolve(), {name: 10})
    err = f"stat: cannot statx '/volume1/photos/{name}': No such file or directory\n"
    reports = []
    for redact in (False, True):
        runner = FakeRunner(_ok_steps(_proc(out="Linux"), _proc(1, err=err)))
        canary_a, canary_b = _no_canary()
        with canary_a, canary_b:
            reports.append(run_doctor(cfg, redact=redact, probe_remote=True, runner=runner))
    plain, redacted = reports
    assert plain["checks"]["nas_probe"]["drift"]["examples"] == [
        {"issue": "missing", "relpath": name}
    ]
    assert redacted["checks"]["nas_probe"]["drift"]["examples"] == [
        {"issue": "missing", "relpath": "2024/07/05/<FILE>.heic"}
    ]
    assert "Anna" not in json.dumps(redacted)


# --- sidecar hashes ------------------------------------------------------------------------

XMP = "2024/07/05/Anna_ABCD1234.heic.xmp"
PHOTO = "2024/07/05/Anna_ABCD1234.heic"
EXPORTED = b"<x:xmpmeta>exported</x:xmpmeta>"
EDITED = b"<x:xmpmeta>immich!!</x:xmpmeta>"


def _digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _record(cfg: AppConfig, bodies: dict[str, bytes], *, at: float = 5.0) -> None:
    """Record a transfer of `bodies`, hashing only the sidecars as `cas transfer` does."""
    store = SyncStateStore(cfg.state_dir)
    store.upsert_synced_assets([SyncedAssetRecord(ASSET_UUID, 1.0, "sig", tuple(bodies), at)])
    store.replace_file_expectations(
        [
            FileExpectation(
                rel,
                ASSET_UUID,
                len(body),
                1,
                _digest(body) if rel.lower().endswith(".xmp") else None,
                at,
            )
            for rel, body in bodies.items()
        ]
    )


class NasRunner(FakeRunner):
    """Answers every probe command from an in-memory archive; `on_hash` runs before hashing."""

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        system: str = "Linux",
        hash_step: Step | None = None,
        on_hash: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(_ok_steps(_proc(out=f"{system}\n")))
        self.files = {f"/volume1/photos/{rel}": body for rel, body in files.items()}
        self.hash_step = hash_step
        self.on_hash = on_hash

    def _answer(self, argv: list[str]) -> Step:
        paths = argv[argv.index("--") + 1 :]
        found = [(path, self.files[path]) for path in paths if path in self.files]
        if argv[0] == "stat":
            err = "".join(
                f"stat: can't stat '{path}': No such file or directory\n"
                for path in paths
                if path not in self.files
            )
            out = "".join(f"{len(body)} {path}\n" for path, body in found)
            return _proc(1 if err else 0, out, err)
        if self.on_hash is not None:
            self.on_hash()
        if self.hash_step is not None:
            return self.hash_step
        gap = "  " if argv[0] == "sha256sum" else " "
        return _proc(out="".join(f"{_digest(body)}{gap}{path}\n" for path, body in found))

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if not self.steps:
            self.steps.append(self._answer(shlex.split(cmd[-1])))
        return super().__call__(cmd, **kwargs)

    @property
    def hash_calls(self) -> list[list[str]]:
        return [c["remote"] for c in self.calls if c["remote"][0].startswith("sha256")]


def _drift(cfg: AppConfig, runner: FakeRunner) -> RemoteDriftResult:
    drift = probe_remote(cfg, LIB_UUID, runner=runner).drift
    assert drift is not None
    return drift


@pytest.mark.parametrize(
    ("system", "template"),
    [("Linux", ["sha256sum", "--"]), ("FreeBSD", ["sha256", "-r", "--"])],
)
def test_only_sidecars_are_hashed(tmp_path: Path, system: str, template: list[str]) -> None:
    cfg = _cfg(tmp_path.resolve())
    bodies = {PHOTO: b"pixels", XMP: EXPORTED, "2024/07/05/B \u00c9.XMP": EXPORTED}
    _record(cfg, bodies)
    runner = NasRunner(bodies, system=system)
    drift = _drift(cfg, runner)
    assert drift == RemoteDriftResult(
        state="ok", checked=3, sidecars=SidecarCheckResult(state="ok", checked=2)
    )
    (sent,) = runner.hash_calls
    assert sent[: len(template)] == template
    assert set(sent[len(template) :]) == {f"/volume1/photos/{r}" for r in bodies if r != PHOTO}


@pytest.mark.parametrize("remote", [EDITED, EXPORTED + b" longer"], ids=["same-size", "resized"])
def test_changed_sidecar_is_counted_once(tmp_path: Path, remote: bytes) -> None:
    assert len(EDITED) == len(EXPORTED)
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {PHOTO: b"pixels", XMP: EXPORTED})
    drift = _drift(cfg, NasRunner({PHOTO: b"pix", XMP: remote}))
    assert drift == RemoteDriftResult(
        state="drift",
        checked=2,
        size_mismatch=1,  # the photo only
        examples=(DriftExample("size_mismatch", PHOTO), DriftExample("sidecar_changed", XMP)),
        sidecars=SidecarCheckResult(state="changed", checked=1, changed=1),
    )


def test_reexported_sidecar_uses_its_new_hash(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {XMP: EXPORTED})
    _record(cfg, {XMP: EDITED}, at=6.0)
    assert _drift(cfg, NasRunner({XMP: EDITED})).sidecars == SidecarCheckResult("ok", checked=1)
    assert _drift(cfg, NasRunner({XMP: EXPORTED})).sidecars.changed == 1


@pytest.mark.parametrize("hash_step", [None, _proc(127)], ids=["hashed", "no-hash-tool"])
@pytest.mark.parametrize("event", ["replaced", "spooled"])
def test_sidecar_reexported_mid_probe_is_not_flagged(
    tmp_path: Path, event: str, hash_step: Step | None
) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {XMP: EXPORTED})
    newer = EXPORTED + b" newer"

    def flush() -> None:
        if event == "replaced":
            _record(cfg, {XMP: newer}, at=6.0)
            return
        waiting = cfg.spool.dir / XMP
        waiting.parent.mkdir(parents=True)
        waiting.write_bytes(newer)

    drift = _drift(cfg, NasRunner({XMP: newer}, hash_step=hash_step, on_hash=flush))
    assert drift == RemoteDriftResult(
        state="ok", checked=1, sidecars=SidecarCheckResult(state="unknown", not_verified=1)
    )


def test_sidecar_already_in_spool_is_not_hashed(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {PHOTO: b"pixels", XMP: EXPORTED})
    waiting = cfg.spool.dir / XMP
    waiting.parent.mkdir(parents=True)
    waiting.write_bytes(EDITED)
    runner = NasRunner({PHOTO: b"pixels", XMP: EDITED})
    assert _drift(cfg, runner) == RemoteDriftResult(state="ok", checked=1)
    assert runner.hash_calls == []


def test_recheck_failure_never_confirms_a_change(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {XMP: EXPORTED})
    db = cfg.state_dir / SYNC_STATE_DB_NAME

    def corrupt() -> None:
        db.write_bytes(b"not a database, just some text")

    drift = _drift(cfg, NasRunner({XMP: EXPORTED + b"!"}, on_hash=corrupt))
    # The size mismatch was already established, so it is still reported.
    assert drift.size_mismatch == 1
    assert drift.sidecars == SidecarCheckResult(state="unknown", not_verified=1)


def test_no_recorded_hash_makes_the_check_not_available(tmp_path: Path) -> None:
    cfg = _seed(tmp_path.resolve(), {XMP: len(EXPORTED), "b.xmp": None})
    runner = NasRunner({XMP: EDITED, "b.xmp": EDITED})
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.drift == RemoteDriftResult(state="ok", checked=2, no_baseline=1)
    assert result.to_dict()["drift"]["sidecars"]["state"] == "not_available"
    assert runner.hash_calls == []
    transfer = _transfer_layer(cfg, result)
    assert "sidecars not_available" in transfer.summary


@pytest.mark.parametrize(
    ("system", "step"),
    [
        ("Linux", _proc(127, err="sh: sha256sum: not found")),
        ("Linux", _proc(1, err="sha256sum: Permission denied")),
        ("Linux", _proc(255, err="Connection reset by peer")),
        ("Linux", _timeout()),
        ("Darwin", None),
    ],
)
def test_unusable_hash_tool_keeps_other_results(
    tmp_path: Path, system: str, step: Step | None
) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {PHOTO: b"pixels", XMP: EXPORTED})
    runner = NasRunner({XMP: EXPORTED + b"!"}, system=system, hash_step=step)
    result = probe_remote(cfg, LIB_UUID, runner=runner)
    assert result.state == "ok"
    assert result.free_bytes == 600000000 * 1024
    assert result.partial is isinstance(step, subprocess.TimeoutExpired)
    assert result.drift is not None
    assert (result.drift.missing, result.drift.size_mismatch) == (1, 1)
    assert result.drift.sidecars == SidecarCheckResult(state="unknown", not_verified=1)
    assert len(runner.hash_calls) == (0 if system == "Darwin" else 1)


def test_missing_hash_tool_is_tried_only_once(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    bodies = {f"2024/07/05/{'x' * 200}_{n:04d}.xmp": EXPORTED for n in range(200)}
    _record(cfg, bodies)
    runner = NasRunner(bodies, hash_step=_proc(127))
    assert _drift(cfg, runner).sidecars == SidecarCheckResult("unknown", not_verified=200)
    assert len(runner.hash_calls) == 1


def _transfer_layer(cfg: AppConfig, probe: RemoteProbeResult) -> HealthLayerStatus:
    # A fresh DR backup stamp leaves the probe as the only possible reason for a warning.
    (cfg.state_dir / LAST_BACKUP_STAMP).write_text("1000.0", encoding="utf-8")
    report = evaluate_health(cfg, nas_probe=probe, now_ts=1000.0)
    return next(layer for layer in report.layers if layer.layer == "transfer")


@pytest.mark.parametrize(
    ("sidecars", "status"),
    [
        (SidecarCheckResult("changed", checked=3, changed=2), "warn"),
        (SidecarCheckResult("ok", checked=3), "ok"),
        (SidecarCheckResult("unknown", not_verified=3), "ok"),
        (SidecarCheckResult(), "ok"),
    ],
)
def test_sidecars_set_transfer_status(
    tmp_path: Path, sidecars: SidecarCheckResult, status: str
) -> None:
    drift = RemoteDriftResult(
        state="drift" if sidecars.changed else "ok", checked=3, sidecars=sidecars
    )
    transfer = _transfer_layer(_cfg(tmp_path.resolve()), _probe_result("ok", drift=drift))
    assert transfer.status == status
    assert f"sidecars {sidecars.state}" in transfer.summary
    assert ("2 changed" in transfer.summary) is bool(sidecars.changed)
    cause = "likely cause: an Immich library mounted read-write"
    assert (cause in transfer.summary) is bool(sidecars.changed)


def test_doctor_redacts_changed_sidecar_names(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _record(cfg, {XMP: EXPORTED})
    canary_a, canary_b = _no_canary()
    with canary_a, canary_b:
        report = run_doctor(cfg, redact=True, probe_remote=True, runner=NasRunner({XMP: EDITED}))
    drift = report["checks"]["nas_probe"]["drift"]
    assert drift["examples"] == [{"issue": "sidecar_changed", "relpath": "2024/07/05/<FILE>.xmp"}]
    assert drift["sidecars"]["state"] == "changed"
    assert "Anna" not in json.dumps(report)


# --- saved result --------------------------------------------------------------------------

NOW = 1_800_000_000.0
FOUND = RemoteDriftResult(
    state="drift",
    checked=9,
    missing=1,
    not_verified=2,
    examples=(DriftExample("missing", PHOTO), DriftExample("sidecar_changed", XMP)),
    sidecars=SidecarCheckResult("changed", checked=4, changed=2),
)
WITH_DRIFT = RemoteProbeResult(
    state="ok", reachable=True, free_bytes=7, commands_run=5, drift=FOUND
)


def _doctor(cfg: AppConfig, **kwargs: Any) -> dict[str, Any]:
    canary_a, canary_b = _no_canary()
    with canary_a, canary_b:
        return run_doctor(cfg, **kwargs)


def test_saved_probe_round_trip_holds_no_paths(tmp_path: Path) -> None:
    state_dir = tmp_path.resolve() / "state"
    assert save_probe(state_dir, WITH_DRIFT, now_ts=NOW) == ""
    path = state_dir / REMOTE_PROBE_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert "Anna" not in text and "examples" not in text and "/" not in text
    saved = load_saved_probe(state_dir)
    assert saved is not None and saved.checked_at == NOW
    assert saved.result == replace(WITH_DRIFT, drift=replace(FOUND, examples=()))


@pytest.mark.parametrize("state", PROBE_STATES)
def test_every_state_can_be_saved_and_loaded(tmp_path: Path, state: str) -> None:
    result = _probe_result(state, partial=True)
    save_probe(tmp_path.resolve(), result, now_ts=NOW)
    saved = load_saved_probe(tmp_path.resolve())
    assert saved is not None and saved.result == result


def _altered(section: str, key: str, value: Any) -> str:
    raw: dict[str, Any] = {
        "state": "ok",
        "reachable": True,
        "partial": False,
        "free_bytes": None,
        "commands_run": 1,
        "checked_at": NOW,
        "drift": {
            "state": "ok",
            "checked": 1,
            "missing": 0,
            "size_mismatch": 0,
            "no_baseline": 0,
            "not_verified": 0,
            "sidecars": {"state": "ok", "checked": 1, "changed": 0, "not_verified": 0},
        },
    }
    target = raw
    for part in filter(None, section.split(".")):
        target = target[part]
    target[key] = value
    return json.dumps(raw)


def test_unaltered_record_is_valid(tmp_path: Path) -> None:
    path = tmp_path.resolve() / REMOTE_PROBE_FILE
    path.write_text(_altered("", "state", "ok"), encoding="utf-8")
    assert load_saved_probe(path.parent) is not None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        "{}",
        "[" * 100_000,
        " " * (70 * 1024) + "{}",
        _altered("", "state", "bogus"),
        _altered("", "state", []),
        _altered("", "reachable", 1),
        _altered("", "partial", "no"),
        _altered("", "free_bytes", -1),
        _altered("", "commands_run", True),
        _altered("", "checked_at", float("nan")),
        _altered("", "checked_at", "now"),
        _altered("", "checked_at", 10**400),
        _altered("", "drift", []),
        _altered("drift", "state", "bogus"),
        _altered("drift", "missing", "1"),
        _altered("drift", "sidecars", None),
        _altered("drift.sidecars", "state", "bogus"),
        _altered("drift.sidecars", "changed", 2),
    ],
)
def test_corrupt_saved_probe_is_not_available(tmp_path: Path, content: str) -> None:
    cfg = _cfg(tmp_path.resolve())
    (cfg.state_dir / REMOTE_PROBE_FILE).write_text(content, encoding="utf-8")
    assert _doctor(cfg)["checks"]["last_nas_probe"] == {"state": "not_available"}


def test_missing_or_symlinked_saved_probe_is_not_available(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    assert _doctor(cfg)["checks"]["last_nas_probe"] == {"state": "not_available"}
    assert load_saved_probe(tmp_path.resolve() / "absent") is None
    save_probe(tmp_path.resolve() / "elsewhere", WITH_DRIFT)
    (cfg.state_dir / REMOTE_PROBE_FILE).symlink_to(
        tmp_path.resolve() / "elsewhere" / REMOTE_PROBE_FILE
    )
    assert _doctor(cfg)["checks"]["last_nas_probe"] == {"state": "not_available"}


@pytest.mark.parametrize("redact", [False, True])
def test_doctor_without_flag_shows_saved_result_as_history(tmp_path: Path, redact: bool) -> None:
    cfg = _cfg(tmp_path.resolve())
    before = _doctor(cfg)
    save_probe(cfg.state_dir, WITH_DRIFT, now_ts=time.time() - 7200)
    with patch("cloudalbumsync.remote_probe.probe_remote") as probe:
        report = _doctor(cfg, redact=redact)
    probe.assert_not_called()
    last = report["checks"]["last_nas_probe"]
    assert last["age_seconds"] == pytest.approx(7200, abs=60)
    assert last["drift"]["sidecars"]["changed"] == 2
    assert last["hints"] == probe_hints(WITH_DRIFT)
    assert "nas_probe" not in report["checks"]
    assert [la["status"] for la in report["layers"]] == [la["status"] for la in before["layers"]]
    assert "probe" not in json.dumps(evaluate_health(cfg).to_dict())


@pytest.mark.parametrize("redact", [False, True])
@pytest.mark.parametrize("state", [s for s in PROBE_STATES if s != "ok"])
def test_doctor_hint_for_a_live_probe(tmp_path: Path, state: str, redact: bool) -> None:
    # Host and user are ordinary words here; fixed hint text must still come through whole.
    cfg = _cfg(tmp_path.resolve(), host="NAS", user="the")
    with patch(
        "cloudalbumsync.health.remote_probe.probe_remote", return_value=_probe_result(state)
    ):
        checks = _doctor(cfg, redact=redact, probe_remote=True)["checks"]
    key = f"nas_probe.{state}"
    assert checks["nas_probe"]["hints"] == [{"finding": key, "hint": HINTS[key]}]
    assert "last_nas_probe" not in checks
    saved = load_saved_probe(cfg.state_dir)
    assert saved is not None and saved.result.state == state


def test_failed_save_is_reported_without_a_path(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    with (
        patch("cloudalbumsync.health.remote_probe.probe_remote", return_value=_probe_result("ok")),
        patch(
            "cloudalbumsync.remote_probe.PinnedDir.write_atomic",
            side_effect=PermissionError(13, "denied", str(cfg.state_dir)),
        ),
    ):
        check = _doctor(cfg, probe_remote=True)["checks"]["nas_probe"]
    assert check["state"] == "ok"
    assert check["save_problem"] == f"could not save {REMOTE_PROBE_FILE}: PermissionError"


def test_cli_status_saves_the_probe_and_reports_a_failed_save(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _cli_cfg(tmp_path)
    state_dir = tmp_path.resolve() / "state"
    argv = ["--config", str(cfg_path), "status", "--json", "--probe-remote"]
    with patch("cloudalbumsync.cli.probe_remote", return_value=WITH_DRIFT):
        assert main(argv) == 0
        assert load_saved_probe(state_dir) is not None
        assert capsys.readouterr().err == ""
        with patch("cloudalbumsync.cli.save_probe", return_value="could not save"):
            assert main(argv) == 0
    captured = capsys.readouterr()
    assert captured.err == "Note: could not save\n"
    assert json.loads(captured.out)["checks"]["nas_probe"]["state"] == "ok"


def test_saved_failure_does_not_count_as_a_failed_check(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    save_probe(cfg.state_dir, _probe_result("offline"))
    last = _doctor(cfg)["checks"]["last_nas_probe"]
    assert last["state"] == "offline"
    assert not _has_error_check({"last_nas_probe": last})
    assert _has_error_check({"nas_probe": last})


# --- bridge mount warning -------------------------------------------------------------------

REMINDER = "Ensure Immich external library is mounted :ro to prevent XMP sidecar ping-pong."


def test_bridge_warning_cites_changed_sidecars(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    save_probe(cfg.state_dir, WITH_DRIFT, now_ts=time.time() - 7200)
    (warning,) = _bridge_warnings(cfg, frozenset())
    assert "2 of 4 sampled XMP sidecars" in warning
    assert "2.0h ago" in warning and ":ro" in warning


@pytest.mark.parametrize(
    "result",
    [
        None,
        _probe_result("offline"),
        _probe_result("ok"),
        _probe_result("ok", drift=RemoteDriftResult(state="drift", checked=1, missing=1)),
    ],
)
def test_bridge_reminder_is_unchanged_without_that_finding(
    tmp_path: Path, result: RemoteProbeResult | None
) -> None:
    cfg = _cfg(tmp_path.resolve())
    if result is not None:
        save_probe(cfg.state_dir, result)
    assert _bridge_warnings(cfg, frozenset()) == (REMINDER,)


def test_expect_readonly_mount_false_silences_both(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    cfg = replace(cfg, immich=replace(cfg.immich, expect_readonly_mount=False))
    assert _bridge_warnings(cfg, frozenset()) == ()
    save_probe(cfg.state_dir, WITH_DRIFT)
    assert _bridge_warnings(cfg, frozenset()) == ()


def test_zz_every_issued_command_is_on_allow_list() -> None:
    # Last test in the module: covers every probe scenario above (pytest keeps file order).
    assert ISSUED_REMOTE_COMMANDS, "probe scenarios issued no commands"
    hash_tools = {"sha256sum", "sha256"}
    assert {"test", "cat", "df", "uname", "stat"} | hash_tools == READ_ONLY_PROGRAMS
    hashed = [argv for argv in ISSUED_REMOTE_COMMANDS if argv[0] in hash_tools]
    assert hashed
    for argv in hashed:
        paths = argv[argv.index("--") + 1 :]
        assert paths and all(path.lower().endswith(".xmp") for path in paths)
    for argv in ISSUED_REMOTE_COMMANDS:
        assert argv[0] in READ_ONLY_PROGRAMS, argv
