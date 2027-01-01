"""Tests for the interpreter code-signing identity capture, baseline and comparison."""

from __future__ import annotations

import json
import os
import platform
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync import tcc_identity as ti
from cloudalbumsync.exceptions import UnsafePathError
from cloudalbumsync.tcc_identity import (
    BASELINE_FILE,
    BaselineLoad,
    BaselineStatus,
    CaptureStatus,
    IdentityCapture,
    IdentityOutcome,
    InterpreterIdentity,
    capture_identity,
    compare_identity,
    load_baseline,
    parse_codesign_output,
    save_baseline,
)

ADHOC_CDHASH = "7f1c" + "0a" * 18
DEVID_CDHASH = "3b9e" + "c4" * 18
DEVID_TEAM = "ABCDE12345"
FRAMEWORK_ROOT = "/opt/homebrew/Cellar/python@3.12/3.12.8/Frameworks/Python.framework/Versions/3.12"
DEVID_DR = (
    'identifier "org.python.python" and anchor apple generic and certificate '
    "1[field.1.2.840.113635.100.6.2.6] /* exists */ and certificate "
    "leaf[field.1.2.840.113635.100.6.1.13] /* exists */ and certificate "
    f"leaf[subject.OU] = {DEVID_TEAM}"
)

ADHOC_STDERR = f"""Executable={FRAMEWORK_ROOT}/bin/python3.12
Identifier=python3.12
Format=Mach-O thin (arm64)
CodeDirectory v=20400 size=530 flags=0x20002(adhoc,linker-signed) hashes=13+0 location=embedded
Hash type=sha256 size=32
CandidateCDHash sha256={ADHOC_CDHASH}
CandidateCDHashFull sha256={ADHOC_CDHASH}{"00" * 12}
Hash choices=sha256
CMSDigest={ADHOC_CDHASH}{"00" * 12}
CMSDigestType=2
CDHash={ADHOC_CDHASH}
Signature=adhoc
Info.plist=not bound
TeamIdentifier=not set
Sealed Resources=none
Internal requirements count=0 size=12
"""
ADHOC_STDOUT = f'# designated => cdhash H"{ADHOC_CDHASH}"\n'

DEVID_STDERR = f"""Executable=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12
Identifier=org.python.python
Format=Mach-O universal (x86_64 arm64)
CodeDirectory v=20500 size=1190 flags=0x10000(runtime) hashes=26+7 location=embedded
CDHash={DEVID_CDHASH}
Signature size=9045
Authority=Developer ID Application: Example Foundation ({DEVID_TEAM})
Authority=Developer ID Certification Authority
Authority=Apple Root CA
Timestamp=1 Jan 2026 at 00:00:00
Info.plist=not bound
TeamIdentifier={DEVID_TEAM}
Runtime Version=14.0.0
Sealed Resources=none
Internal requirements count=1 size=180
"""
DEVID_STDOUT = f"designated => {DEVID_DR}\n"

UNSIGNED_STDERR = f"{FRAMEWORK_ROOT}/bin/python3.12: code object is not signed at all\n"


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> Any:
    return subprocess.CompletedProcess(
        args=["codesign"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _identity(**overrides: Any) -> InterpreterIdentity:
    base = InterpreterIdentity(
        executable=f"{FRAMEWORK_ROOT}/bin/python3.12",
        python_version="3.12.8",
        app_executable=f"{FRAMEWORK_ROOT}/Resources/Python.app/Contents/MacOS/Python",
        cdhash=DEVID_CDHASH,
        designated_requirement=DEVID_DR,
        team_id=DEVID_TEAM,
    )
    return replace(base, **overrides)


@pytest.fixture
def darwin() -> Iterator[None]:
    with (
        patch("cloudalbumsync.tcc_identity.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.tcc_identity.resolve_trusted_binary",
            return_value="/usr/bin/codesign",
        ),
    ):
        yield


def _capture_with(proc: Any, tmp_path: Path) -> IdentityCapture:
    exe = tmp_path.resolve() / "python3.12"
    exe.write_text("")
    with patch("cloudalbumsync.tcc_identity.subprocess.run", return_value=proc) as run_mock:
        result = capture_identity(executable=str(exe), base_prefix=str(tmp_path), framework_name="")
    args, kwargs = run_mock.call_args
    argv = args[0]
    assert argv[0] == "/usr/bin/codesign"
    assert argv[-1] == str(exe)
    assert kwargs.get("shell", False) is False
    assert kwargs["timeout"] > 0
    return result


# --- parsing -----------------------------------------------------------------------------


def test_parse_adhoc_output() -> None:
    parsed = parse_codesign_output(ADHOC_STDERR + ADHOC_STDOUT)
    assert parsed == (ADHOC_CDHASH, f'cdhash H"{ADHOC_CDHASH}"', "")


def test_parse_developer_id_output() -> None:
    parsed = parse_codesign_output(DEVID_STDERR + DEVID_STDOUT)
    assert parsed == (DEVID_CDHASH, DEVID_DR, DEVID_TEAM)


@pytest.mark.parametrize(
    "text",
    [
        "",
        ADHOC_STDOUT,  # no CDHash line
        ADHOC_STDERR,  # no designated requirement line
        ADHOC_STDERR.replace(ADHOC_CDHASH, "zz-not-hex") + ADHOC_STDOUT,
        ADHOC_STDERR + "designated => \n",
    ],
)
def test_parse_unexpected_output_raises_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        parse_codesign_output(text)


def test_parse_strips_only_trailing_spaces_and_tabs() -> None:
    text = f"CDHash={ADHOC_CDHASH}\nTeamIdentifier=A  B \t\n#\tdesignated => anchor  apple\t \n"
    assert parse_codesign_output(text) == (ADHOC_CDHASH, "anchor  apple", "A  B")


@pytest.mark.parametrize("prefix", ["TeamIdentifier=", "designated => "])
def test_parse_long_whitespace_run_takes_linear_time(prefix: str) -> None:
    value = "a" + " " * 50_000 + "b"
    text = f"{ADHOC_STDOUT}CDHash={ADHOC_CDHASH}\n"
    text = f"{prefix}{value}\n{text}"
    start = time.process_time()
    parsed = parse_codesign_output(text)
    assert time.process_time() - start < 1.0  # quadratic backtracking needs several seconds
    assert value in parsed


# --- capture -----------------------------------------------------------------------------


@pytest.mark.usefixtures("darwin")
def test_capture_adhoc_identity(tmp_path: Path) -> None:
    result = _capture_with(_proc(stdout=ADHOC_STDOUT, stderr=ADHOC_STDERR), tmp_path)
    assert result.status is CaptureStatus.AVAILABLE
    assert result.reason == ""
    identity = result.identity
    assert identity is not None
    assert identity.executable == str(tmp_path.resolve() / "python3.12")
    assert identity.python_version == platform.python_version()
    assert identity.app_executable == ""
    assert identity.cdhash == ADHOC_CDHASH
    assert identity.team_id == ""
    assert identity.is_adhoc is True
    assert identity.to_dict()["is_adhoc"] is True


@pytest.mark.usefixtures("darwin")
def test_capture_developer_id_identity(tmp_path: Path) -> None:
    result = _capture_with(_proc(stdout=DEVID_STDOUT, stderr=DEVID_STDERR), tmp_path)
    assert result.status is CaptureStatus.AVAILABLE
    assert result.identity is not None
    assert result.identity.designated_requirement == DEVID_DR
    assert result.identity.team_id == DEVID_TEAM
    assert result.identity.is_adhoc is False


@pytest.mark.usefixtures("darwin")
def test_capture_unsigned_is_unavailable(tmp_path: Path) -> None:
    result = _capture_with(_proc(stderr=UNSIGNED_STDERR, returncode=1), tmp_path)
    assert result.status is CaptureStatus.UNAVAILABLE
    assert result.identity is None
    assert "not code-signed" in result.reason


@pytest.mark.usefixtures("darwin")
def test_capture_nonzero_exit_is_unavailable(tmp_path: Path) -> None:
    result = _capture_with(_proc(stderr="codesign: internal error\n", returncode=3), tmp_path)
    assert result.status is CaptureStatus.UNAVAILABLE
    assert "exited 3" in result.reason
    assert "internal error" in result.reason


@pytest.mark.usefixtures("darwin")
def test_capture_unexpected_output_is_unavailable(tmp_path: Path) -> None:
    result = _capture_with(_proc(stdout="garbage\n", stderr="more garbage\n"), tmp_path)
    assert result.status is CaptureStatus.UNAVAILABLE
    assert "unexpected codesign output" in result.reason


@pytest.mark.usefixtures("darwin")
@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(cmd="codesign", timeout=10.0),
        OSError("exec format error"),
    ],
)
def test_capture_subprocess_failures_are_unavailable(exc: Exception, tmp_path: Path) -> None:
    with patch("cloudalbumsync.tcc_identity.subprocess.run", side_effect=exc):
        result = capture_identity(
            executable=str(tmp_path), base_prefix=str(tmp_path), framework_name=""
        )
    assert result.status is CaptureStatus.UNAVAILABLE
    assert result.identity is None
    assert "codesign" in result.reason


def test_capture_missing_codesign_is_unavailable() -> None:
    with (
        patch("cloudalbumsync.tcc_identity.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.tcc_identity.resolve_trusted_binary",
            side_effect=UnsafePathError("not found"),
        ),
        patch("cloudalbumsync.tcc_identity.subprocess.run") as run_mock,
    ):
        result = capture_identity()
    run_mock.assert_not_called()
    assert result.status is CaptureStatus.UNAVAILABLE
    assert "codesign not found" in result.reason


def test_capture_non_macos_is_unavailable() -> None:
    with (
        patch("cloudalbumsync.tcc_identity.sys.platform", "linux"),
        patch("cloudalbumsync.tcc_identity.subprocess.run") as run_mock,
    ):
        result = capture_identity()
    run_mock.assert_not_called()
    assert result.status is CaptureStatus.UNAVAILABLE
    assert "macOS" in result.reason
    assert result.to_dict() == {"status": "unavailable", "identity": None, "reason": result.reason}


@pytest.mark.usefixtures("darwin")
def test_capture_resolves_venv_symlink_and_framework_app(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    real = root / "framework" / "bin" / "python3.12"
    real.parent.mkdir(parents=True)
    real.write_text("")
    app = root / "framework" / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    app.parent.mkdir(parents=True)
    app.write_text("")
    venv_python = root / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(real)
    proc = _proc(stdout=ADHOC_STDOUT, stderr=ADHOC_STDERR)
    with patch("cloudalbumsync.tcc_identity.subprocess.run", return_value=proc) as run_mock:
        result = capture_identity(
            executable=str(venv_python),
            base_prefix=str(root / "framework"),
            framework_name="Python",
        )
    assert run_mock.call_args[0][0][-1] == str(real)
    assert result.identity is not None
    assert result.identity.executable == str(real)
    assert result.identity.app_executable == str(app)


@pytest.mark.usefixtures("darwin")
def test_capture_framework_without_app_bundle_records_empty(tmp_path: Path) -> None:
    proc = _proc(stdout=ADHOC_STDOUT, stderr=ADHOC_STDERR)
    with patch("cloudalbumsync.tcc_identity.subprocess.run", return_value=proc):
        result = capture_identity(
            executable=str(tmp_path), base_prefix=str(tmp_path), framework_name="Python"
        )
    assert result.identity is not None
    assert result.identity.app_executable == ""


# --- baseline ----------------------------------------------------------------------------


def test_save_and_load_baseline_round_trip(tmp_path: Path) -> None:
    state_dir = tmp_path.resolve() / "state"
    identity = _identity()
    path = save_baseline(state_dir, identity)
    assert path == state_dir / BASELINE_FILE
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    loaded = load_baseline(state_dir)
    assert loaded.status is BaselineStatus.LOADED
    assert loaded.identity == identity
    assert loaded.reason == ""


def test_load_missing_baseline(tmp_path: Path) -> None:
    loaded = load_baseline(tmp_path.resolve())
    assert loaded.status is BaselineStatus.MISSING
    assert loaded.identity is None


def test_load_baseline_missing_state_dir(tmp_path: Path) -> None:
    loaded = load_baseline(tmp_path.resolve() / "does-not-exist")
    assert loaded.status is BaselineStatus.MISSING


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"schema_version": 99, "identity": {}}),
        json.dumps({"schema_version": 1, "identity": "nope"}),
        json.dumps({"schema_version": 1, "identity": {"executable": "/x"}}),
        json.dumps({"schema_version": 1, "identity": {**_identity().to_dict(), "cdhash": 5}}),
        "\udcff",
    ],
)
def test_load_corrupt_or_wrong_shape_baseline(content: str, tmp_path: Path) -> None:
    state_dir = tmp_path.resolve()
    (state_dir / BASELINE_FILE).write_text(content, encoding="utf-8", errors="surrogateescape")
    loaded = load_baseline(state_dir)
    assert loaded.status is BaselineStatus.UNREADABLE
    assert loaded.identity is None
    assert loaded.reason


def test_load_oversized_baseline_is_unreadable(tmp_path: Path) -> None:
    state_dir = tmp_path.resolve()
    (state_dir / BASELINE_FILE).write_text(" " * (ti.MAX_BASELINE_BYTES + 1))
    loaded = load_baseline(state_dir)
    assert loaded.status is BaselineStatus.UNREADABLE
    assert "too large" in loaded.reason


def test_load_symlinked_baseline_is_unreadable(tmp_path: Path) -> None:
    state_dir = tmp_path.resolve()
    target = state_dir / "elsewhere.json"
    save_baseline(state_dir, _identity())
    (state_dir / BASELINE_FILE).rename(target)
    (state_dir / BASELINE_FILE).symlink_to(target)
    loaded = load_baseline(state_dir)
    assert loaded.status is BaselineStatus.UNREADABLE


# --- comparison --------------------------------------------------------------------------


def _available(identity: InterpreterIdentity) -> IdentityCapture:
    return IdentityCapture(status=CaptureStatus.AVAILABLE, identity=identity, reason="")


def _loaded(identity: InterpreterIdentity) -> BaselineLoad:
    return BaselineLoad(status=BaselineStatus.LOADED, identity=identity, reason="")


def test_compare_unavailable_capture() -> None:
    capture = IdentityCapture(status=CaptureStatus.UNAVAILABLE, identity=None, reason="no mac")
    result = compare_identity(capture, _loaded(_identity()))
    assert result.outcome is IdentityOutcome.UNAVAILABLE
    assert result.reason == "no mac"
    assert result.is_drift is False


def test_compare_no_baseline() -> None:
    baseline = BaselineLoad(status=BaselineStatus.MISSING, identity=None, reason="")
    result = compare_identity(_available(_identity()), baseline)
    assert result.outcome is IdentityOutcome.NO_BASELINE
    assert result.current == _identity()


def test_compare_unreadable_baseline() -> None:
    baseline = BaselineLoad(status=BaselineStatus.UNREADABLE, identity=None, reason="bad json")
    result = compare_identity(_available(_identity()), baseline)
    assert result.outcome is IdentityOutcome.UNREADABLE
    assert result.reason == "bad json"


def test_compare_unchanged() -> None:
    result = compare_identity(_available(_identity()), _loaded(_identity()))
    assert result.outcome is IdentityOutcome.UNCHANGED
    assert result.changed_fields == ()
    assert result.cdhash_changed is False


def test_compare_cdhash_only_change_is_not_drift() -> None:
    current = _identity(cdhash=ADHOC_CDHASH)
    result = compare_identity(_available(current), _loaded(_identity()))
    assert result.outcome is IdentityOutcome.UNCHANGED
    assert result.cdhash_changed is True
    assert result.is_drift is False


def test_compare_path_change_is_drift() -> None:
    current = _identity(executable=FRAMEWORK_ROOT.replace("3.12.8", "3.12.9") + "/bin/python3.12")
    result = compare_identity(_available(current), _loaded(_identity()))
    assert result.outcome is IdentityOutcome.DRIFT
    assert result.changed_fields == ("executable",)
    assert result.is_drift is True


def test_compare_requirement_change_is_drift() -> None:
    adhoc_dr = f'cdhash H"{ADHOC_CDHASH}"'
    current = _identity(designated_requirement=adhoc_dr, cdhash=ADHOC_CDHASH)
    result = compare_identity(_available(current), _loaded(_identity()))
    assert result.outcome is IdentityOutcome.DRIFT
    assert result.changed_fields == ("designated_requirement",)
    assert result.cdhash_changed is True
    payload = result.to_dict()
    assert payload["outcome"] == "drift"
    assert payload["current"]["is_adhoc"] is True
    assert payload["baseline"]["is_adhoc"] is False


def test_compare_both_changed_is_drift() -> None:
    current = _identity(executable="/usr/local/bin/python3.13", designated_requirement="x")
    result = compare_identity(_available(current), _loaded(_identity()))
    assert result.changed_fields == ("executable", "designated_requirement")


def test_is_adhoc_flag_variants() -> None:
    assert _identity(designated_requirement=f'cdhash H"{ADHOC_CDHASH}"').is_adhoc is True
    assert _identity(designated_requirement=f'cdhash H"{ADHOC_CDHASH.upper()}"').is_adhoc is True
    assert _identity().is_adhoc is False
    combined = f'cdhash H"{ADHOC_CDHASH}" or cdhash H"{DEVID_CDHASH}"'
    assert _identity(designated_requirement=combined).is_adhoc is False


def test_capture_identity_handles_symlink_loop_resolve_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(ti, "resolve_trusted_binary", lambda _name: Path("/usr/bin/codesign"))

    def _boom(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("Symlink loop from '/tmp/loop'")

    monkeypatch.setattr(Path, "resolve", _boom)
    result = capture_identity(executable="/tmp/loop")
    assert result.status is CaptureStatus.UNAVAILABLE
    assert "cannot resolve interpreter path" in result.reason


def test_load_baseline_handles_deeply_nested_json(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    deep = ("[" * 1500) + ("]" * 1500)
    (state_dir / "tcc_identity.json").write_text(deep, encoding="utf-8")
    os.chmod(state_dir / "tcc_identity.json", 0o600)
    loaded = load_baseline(state_dir)
    assert loaded.status is BaselineStatus.UNREADABLE
    assert "unreadable" in loaded.reason


# --- real macOS --------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS codesign")
def test_capture_running_interpreter_with_real_codesign() -> None:
    result = capture_identity()
    assert result.status is CaptureStatus.AVAILABLE, result.reason
    assert result.identity is not None
    assert result.identity.cdhash
    assert result.identity.designated_requirement
    assert result.identity.executable == str(Path(sys.executable).resolve())


@pytest.mark.usefixtures("darwin")
@pytest.mark.parametrize("method", ["is_file", "resolve"])
@pytest.mark.parametrize(
    "error", [RuntimeError("Symlink loop"), OSError(40, "ELOOP"), PermissionError(13, "denied")]
)
def test_capture_survives_framework_app_lookup_errors(
    method: str, error: Exception, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = tmp_path / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
    app.parent.mkdir(parents=True)
    app.write_text("")
    original = getattr(Path, method)

    def _fail_for_app(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == app:
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, method, _fail_for_app)
    proc = _proc(stdout=ADHOC_STDOUT, stderr=ADHOC_STDERR)
    with patch("cloudalbumsync.tcc_identity.subprocess.run", return_value=proc):
        result = capture_identity(
            executable=str(tmp_path), base_prefix=str(tmp_path), framework_name="Python"
        )
    assert result.status is CaptureStatus.AVAILABLE
    assert result.identity is not None
    assert result.identity.app_executable == ""


def test_framework_app_path_survives_resolve_errors(tmp_path: Path) -> None:
    from unittest.mock import patch

    from cloudalbumsync.tcc_identity import _framework_app_path

    with patch("pathlib.Path.is_file", side_effect=OSError("ELOOP")):
        assert _framework_app_path(str(tmp_path), "Python.framework") == ""
