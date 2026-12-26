"""The network policy: the Swift helper, its cache, the gate rule, and holds on hotspots."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from cloudalbumsync import mcp_server
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import MetadataBridgeError, UnsafePathError
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    HoldPolicy,
    NetworkConfig,
    PowerConfig,
    SpoolRunResult,
    TransferRunResult,
)
from cloudalbumsync.network_cost import (
    HELPER_TIMEOUT_SECONDS,
    NETWORK_HELPER,
    NetworkState,
    parse_network_state,
    read_network_state,
)
from cloudalbumsync.pause import save_pause
from cloudalbumsync.photos_jxa import ALBUM_REMOVE_HELPER, HELPER_INFO_PLIST
from cloudalbumsync.power import PowerState
from cloudalbumsync.run_gate import EXPORT_HOLD_FILE, GateMode, RunGate, evaluate_run_gate
from cloudalbumsync.swift_helper import (
    COMPILE_TIMEOUT_SECONDS,
    compile_swift_helper,
    find_swift_helper,
)

NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
DAY = 24 * 3600.0
NORMAL = NetworkState(expensive=False, constrained=False)
HOTSPOT = NetworkState(expensive=True, constrained=False)
LOW_DATA = NetworkState(expensive=False, constrained=True)
BATTERY = PowerState("battery", "off")
NOTICE = "exports held since 2027-01-15 (on a hotspot or in Low Data Mode)"


# --------------------------------------------------------------------------- helper output


@pytest.mark.parametrize("expensive", [True, False])
@pytest.mark.parametrize("constrained", [True, False])
def test_helper_output_is_read(expensive: bool, constrained: bool) -> None:
    text = json.dumps({"expensive": expensive, "constrained": constrained})
    assert parse_network_state(text + "\n") == NetworkState(expensive, constrained)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "true",
        "[]",
        "{not json",
        "[" * 100_000,
        '{"expensive": true}',
        '{"expensive": 1, "constrained": 0}',
        '{"expensive": "true", "constrained": false}',
        '{"expensive": null, "constrained": false}',
        '{"expensive": true, "constrained": false, "interface": "en0"}',
        '{"expensive": true, "constrained": false}\nmore',
    ],
    ids=lambda text: text[:45],
)
def test_any_other_output_is_refused(text: str) -> None:
    assert parse_network_state(text) is None


# --------------------------------------------------------------------------- fake macOS tools


@dataclass
class Mac:
    """A pretend Mac: answers `xcode-select`, `swiftc` and the compiled helper."""

    state_dir: Path
    developer_dir: Path
    output: str = '{"expensive": true, "constrained": false}\n'
    failures: dict[str, Exception | int] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        name = Path(cmd[0]).name
        if name.startswith("cas-network-cost-"):
            name = "helper"
            assert len(cmd) == 1
            assert kwargs["timeout"] == HELPER_TIMEOUT_SECONDS == 5.0
        self.calls.append(name)
        assert not kwargs.get("shell")
        assert kwargs["stdin"] == subprocess.DEVNULL
        failure = self.failures.get(name, 0)
        if isinstance(failure, Exception):
            raise failure
        stdout = {"xcode-select": f"{self.developer_dir}\n", "helper": self.output}.get(name, "")
        if name == "swiftc" and failure == 0:
            assert kwargs["timeout"] == COMPILE_TIMEOUT_SECONDS == 120
            assert "-warnings-as-errors" in cmd
            assert "__info_plist" not in cmd
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"binary")
        if failure and kwargs["check"]:
            raise subprocess.CalledProcessError(failure, cmd)
        return subprocess.CompletedProcess(cmd, failure, stdout=stdout, stderr="")

    def read(self, *, compile_helper: bool = True) -> NetworkState | None:
        self.calls.clear()
        return read_network_state(self.state_dir, compile_helper=compile_helper)

    @property
    def bin_files(self) -> list[Path]:
        folder = self.state_dir / "bin"
        return sorted(folder.iterdir()) if folder.exists() else []


@pytest.fixture
def mac(tmp_path: Path) -> Iterator[Mac]:
    root = tmp_path.resolve()
    developer_dir = root / "CommandLineTools"
    developer_dir.mkdir()
    fake = Mac(root / "state", developer_dir)
    with (
        patch("sys.platform", "darwin"),
        patch(
            "cloudalbumsync.network_cost.resolve_trusted_binary",
            side_effect=lambda name: f"/usr/bin/{name}",
        ),
        patch("subprocess.run", side_effect=fake),
    ):
        yield fake


def test_helper_is_compiled_once_and_then_reused(mac: Mac) -> None:
    assert mac.read() == HOTSPOT
    assert mac.calls == ["xcode-select", "swiftc", "helper"]
    (binary,) = mac.bin_files  # neither the source nor a partial build is left behind
    assert stat.S_IMODE(binary.stat().st_mode) == 0o700
    assert stat.S_IMODE(binary.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(mac.state_dir.stat().st_mode) == 0o700
    mac.output = '{"expensive": false, "constrained": true}'
    assert mac.read() == LOW_DATA
    assert mac.calls == ["helper"]


def test_helper_is_not_compiled_unless_asked(mac: Mac) -> None:
    assert mac.read(compile_helper=False) is None
    assert mac.calls == []
    assert not mac.state_dir.exists()
    mac.read()
    assert mac.read(compile_helper=False) == HOTSPOT
    assert mac.calls == ["helper"]


def test_nothing_runs_off_macos(mac: Mac) -> None:
    with patch("sys.platform", "linux"):
        assert mac.read() is None
    assert mac.calls == []
    assert not mac.state_dir.exists()


@pytest.mark.parametrize(
    "failure", [2, OSError("missing"), subprocess.TimeoutExpired("xcode-select", 5)], ids=str
)
def test_swiftc_is_not_started_without_command_line_tools(
    mac: Mac, failure: Exception | int
) -> None:
    # Without the tools, `/usr/bin/swiftc` is a stub that opens Apple's install dialog.
    mac.failures["xcode-select"] = failure
    assert mac.read() is None
    assert mac.calls == ["xcode-select"]


def test_swiftc_is_not_started_when_the_selected_tools_were_deleted(mac: Mac) -> None:
    mac.developer_dir.rmdir()
    assert mac.read() is None
    assert mac.calls == ["xcode-select"]


def test_untrusted_tools_count_as_unavailable(mac: Mac) -> None:
    with patch(
        "cloudalbumsync.network_cost.resolve_trusted_binary", side_effect=UnsafePathError("no")
    ):
        assert mac.read() is None
    assert mac.calls == []


@pytest.mark.parametrize(
    "failure", [1, OSError("exec"), subprocess.TimeoutExpired("swiftc", 120)], ids=str
)
def test_failed_compile_means_no_policy_and_leaves_nothing(
    mac: Mac, failure: Exception | int
) -> None:
    mac.failures["swiftc"] = failure
    assert mac.read() is None
    assert mac.calls == ["xcode-select", "swiftc"]
    assert mac.bin_files == []


@pytest.mark.parametrize(
    "failure",
    [
        1,
        OSError("exec"),
        subprocess.TimeoutExpired("helper", 5),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"),
    ],
    ids=str,
)
def test_failed_helper_means_no_policy(mac: Mac, failure: Exception | int) -> None:
    mac.failures["helper"] = failure
    assert mac.read() is None
    assert mac.calls[-1] == "helper"


def test_unexpected_helper_output_means_no_policy(mac: Mac) -> None:
    mac.output = "expensive"
    assert mac.read() is None


def test_state_dir_that_cannot_be_used_means_no_policy(mac: Mac) -> None:
    mac.state_dir.write_text("a file", encoding="utf-8")
    assert mac.read() is None
    assert "helper" not in mac.calls


def test_symlinked_cache_entry_is_replaced_not_run(mac: Mac) -> None:
    mac.read()
    (binary,) = mac.bin_files
    elsewhere = binary.rename(mac.state_dir / "elsewhere")
    binary.symlink_to(elsewhere)
    assert mac.read(compile_helper=False) is None
    assert mac.calls == []
    assert mac.read() == HOTSPOT
    assert mac.calls == ["xcode-select", "swiftc", "helper"]
    assert not binary.is_symlink()
    assert elsewhere.read_bytes() == b"binary"


# --------------------------------------------------------------------------- shared compile code


def test_album_helper_keeps_its_cache_name(tmp_path: Path) -> None:
    source = files("cloudalbumsync.templates").joinpath("AlbumRemoveHelper.swift")
    text = f"{source.read_text(encoding='utf-8')}\n{HELPER_INFO_PLIST}"
    digest = hashlib.sha256(text.encode()).hexdigest()[:12]

    def swiftc(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        output = Path(cmd[cmd.index("-o") + 1])
        # The linker signs with the output's file name, so it must match the final name.
        assert output.name == f"cas-album-remove-{digest}"
        output.write_bytes(b"binary")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    root = tmp_path.resolve()
    with patch("subprocess.run", side_effect=swiftc):
        binary = compile_swift_helper(root, ALBUM_REMOVE_HELPER, find_swiftc=lambda: "swiftc")
    assert binary == root / "bin" / f"cas-album-remove-{digest}"
    assert find_swift_helper(root, ALBUM_REMOVE_HELPER) == binary
    assert find_swift_helper(root, NETWORK_HELPER) is None


def test_compile_error_names_the_helper(tmp_path: Path) -> None:
    failed = subprocess.CompletedProcess(["swiftc"], 1, stdout="", stderr="boom")
    with (
        patch("subprocess.run", return_value=failed),
        pytest.raises(MetadataBridgeError, match="swiftc failed compiling AlbumRemoveHelper: boom"),
    ):
        compile_swift_helper(tmp_path.resolve(), ALBUM_REMOVE_HELPER, find_swiftc=lambda: "swiftc")


# --------------------------------------------------------------------------- the gate


def _gate(
    root: Path, on_expensive: HoldPolicy = "flush_only", on_battery: HoldPolicy = "flush_only"
) -> RunGate:
    return evaluate_run_gate(
        root,
        now_ts=NOW,
        power=PowerConfig(on_battery=on_battery),
        network=NetworkConfig(on_expensive=on_expensive),
    )


@pytest.mark.parametrize("state", [HOTSPOT, LOW_DATA, NORMAL, None], ids=str)
@pytest.mark.parametrize("policy", ["pause", "flush_only", "full"])
def test_gate_for_each_policy_and_connection(
    tmp_path: Path, network_state: MagicMock, policy: HoldPolicy, state: NetworkState | None
) -> None:
    network_state.return_value = state
    gate = _gate(tmp_path, policy)
    held = state in (HOTSPOT, LOW_DATA) and policy != "full"
    assert gate.mode == (policy if held else "full")
    assert gate.status == ("paused_network" if held else "")
    if policy == "full":
        network_state.assert_not_called()


@pytest.mark.parametrize(
    ("state", "detail"),
    [
        (HOTSPOT, "network=expensive"),
        (LOW_DATA, "network=constrained"),
        (NetworkState(True, True), "network=expensive, network=constrained"),
    ],
)
def test_gate_detail_names_the_kind_of_connection(
    tmp_path: Path, network_state: MagicMock, state: NetworkState, detail: str
) -> None:
    network_state.return_value = state
    assert _gate(tmp_path).detail == detail


@pytest.mark.parametrize(
    ("on_battery", "on_expensive", "mode", "status", "detail"),
    [
        ("pause", "flush_only", "pause", "paused_power", "power_source=battery"),
        ("flush_only", "pause", "pause", "paused_network", "network=expensive"),
        ("full", "flush_only", "flush_only", "paused_network", "network=expensive"),
        ("flush_only", "full", "flush_only", "paused_power", "power_source=battery"),
        (
            "flush_only",
            "flush_only",
            "flush_only",
            "paused_power",
            "power_source=battery, network=expensive",
        ),
    ],
)
def test_strictest_of_the_power_and_network_rules_wins(
    tmp_path: Path,
    power_state: MagicMock,
    network_state: MagicMock,
    on_battery: HoldPolicy,
    on_expensive: HoldPolicy,
    mode: GateMode,
    status: str,
    detail: str,
) -> None:
    power_state.return_value, network_state.return_value = BATTERY, HOTSPOT
    assert _gate(tmp_path, on_expensive, on_battery) == RunGate(mode, status, detail)


def test_user_pause_is_reported_ahead_of_a_network_hold(
    tmp_path: Path, network_state: MagicMock
) -> None:
    network_state.return_value = HOTSPOT
    save_pause(tmp_path, now_ts=NOW, hours=1)
    assert _gate(tmp_path, "pause").status == "paused_user"
    network_state.assert_not_called()


# --------------------------------------------------------------------------- the commands


@dataclass
class Cas:
    """Run `cas` with every phase mocked and a chosen `network.on_expensive`."""

    cfg_path: Path
    spool: MagicMock
    transfer: MagicMock
    bridge: MagicMock
    notify: MagicMock

    def __call__(self, *argv: str, on_expensive: str = "flush_only", now: float = NOW) -> int:
        text = self.cfg_path.read_text(encoding="utf-8")
        text = text.replace("on_expensive: flush_only", f"on_expensive: {on_expensive}")
        self.cfg_path.write_text(text, encoding="utf-8")
        with (
            patch("cloudalbumsync.cli.time.time", return_value=now),
            patch("cloudalbumsync.health.time.time", return_value=now),
        ):
            return main(["--config", str(self.cfg_path), *argv])

    def started(self) -> list[str]:
        return [n for n in ("spool", "transfer", "bridge") if getattr(self, n).called]

    @property
    def cfg(self) -> AppConfig:
        return load_config(self.cfg_path)

    @property
    def record(self) -> Path:
        return self.cfg.state_dir / EXPORT_HOLD_FILE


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
        patch(cli + "run_transfer", return_value=TransferRunResult("ok")) as transfer,
        patch(cli + "_run_bridge_phase", return_value=BridgeRunResult("ok")) as bridge,
        patch(cli + "send_notification") as notify,
    ):
        yield Cas(path, spool_run, transfer, bridge, notify)


@pytest.mark.parametrize("state", [HOTSPOT, LOW_DATA], ids=["hotspot", "low_data"])
@pytest.mark.parametrize(
    ("command", "on_expensive", "phases"),
    [
        ("sync", "flush_only", ["transfer", "bridge"]),
        ("export", "flush_only", []),
        ("flush", "flush_only", ["transfer", "bridge"]),
        ("sync", "pause", []),
        ("export", "pause", []),
        ("flush", "pause", []),
        ("sync", "full", ["spool", "transfer", "bridge"]),
        ("export", "full", ["spool"]),
        ("flush", "full", ["transfer", "bridge"]),
    ],
)
def test_metered_connection_holds_the_same_phases_as_battery(
    cas: Cas,
    network_state: MagicMock,
    capsys: pytest.CaptureFixture[str],
    state: NetworkState,
    command: str,
    on_expensive: str,
    phases: list[str],
) -> None:
    network_state.return_value = state
    assert cas(command, on_expensive=on_expensive) == 0
    assert cas.started() == phases
    held = on_expensive == "pause" or (on_expensive == "flush_only" and command != "flush")
    assert ("paused_network" in capsys.readouterr().out) is held
    assert cas.record.exists() is (held and command != "flush")
    cas.notify.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [
        ("sync", "--ignore-pause"),
        ("export", "--ignore-pause"),
        ("flush", "--ignore-pause"),
        ("sync", "--dry-run"),
        ("export", "--dry-run"),
        ("flush", "--dry-run"),
        ("transfer",),
        ("bridge",),
    ],
    ids=" ".join,
)
def test_overrides_and_unheld_commands_never_read_the_network(
    cas: Cas, network_state: MagicMock, capsys: pytest.CaptureFixture[str], argv: tuple[str, ...]
) -> None:
    network_state.return_value = HOTSPOT
    assert cas(*argv, on_expensive="pause") == 0
    assert cas.started()
    assert "paused_network" not in capsys.readouterr().out
    network_state.assert_not_called()


@pytest.mark.parametrize(
    ("on_expensive", "phases"),
    [("flush_only", ["spool", "transfer", "bridge"]), ("pause", ["spool"])],
)
def test_moving_to_a_hotspot_during_an_export(
    cas: Cas,
    network_state: MagicMock,
    capsys: pytest.CaptureFixture[str],
    on_expensive: str,
    phases: list[str],
) -> None:
    def export(*_args: object, gate: Callable[[], RunGate], **_kw: object) -> SpoolRunResult:
        assert gate().mode == "full"
        network_state.return_value = HOTSPOT
        return SpoolRunResult(gate().status)

    cas.spool.side_effect = export
    assert cas("sync", on_expensive=on_expensive) == 0
    assert '"paused_network"' in capsys.readouterr().out
    assert cas.started() == phases
    assert json.loads(cas.record.read_text(encoding="utf-8"))["status"] == "paused_network"
    # Compiling can take two minutes, so only the check at the start may do it.
    compiling = [call.kwargs["compile_helper"] for call in network_state.call_args_list]
    assert compiling == [True, False, False]


# --------------------------------------------------------------------------- notice and doctor


@pytest.mark.parametrize(("age", "status"), [(7 * DAY - 1, "ok"), (7 * DAY, "warn")])
def test_network_hold_has_the_notice_and_warning_of_a_power_hold(
    cas: Cas, network_state: MagicMock, age: float, status: str
) -> None:
    network_state.return_value = HOTSPOT
    assert cas("export") == 0
    layer = evaluate_health(cas.cfg, now_ts=NOW + age).layers[0]
    assert layer.summary.startswith(f"{NOTICE}; Spool ")
    assert layer.status == status


def _doctor_check(cfg: AppConfig) -> dict[str, str]:
    check = run_doctor(cfg)["checks"]["network_policy"]
    assert isinstance(check, dict)
    assert not _has_error_check({"network_policy": check})  # must not block the TCC baseline
    return check


def test_doctor_reports_whether_the_network_policy_is_active(cas: Cas, mac: Mac) -> None:
    missing = _doctor_check(cas.cfg)
    assert missing["status"] == "not_available"
    assert "no compiled helper" in missing["summary"]
    assert "not active" in missing["summary"]
    assert not (cas.cfg.state_dir / "bin").exists()

    assert cas.cfg.state_dir == mac.state_dir
    mac.read()
    assert _doctor_check(cas.cfg)["status"] == "ok"
    with patch("sys.platform", "linux"):
        assert "macOS" in _doctor_check(cas.cfg)["summary"]


def test_doctor_reports_a_policy_that_is_switched_off(cas: Cas, mac: Mac) -> None:
    assert cas("resume", on_expensive="full") == 0
    check = _doctor_check(cas.cfg)
    assert check["status"] == "ok"
    assert "full" in check["summary"]


@pytest.mark.parametrize("compiled", [True, False])
@pytest.mark.parametrize("output", ["status", "doctor", "mcp_status", "mcp_doctor"])
def test_status_doctor_and_mcp_never_compile_or_run_the_helper(
    cas: Cas, mac: Mac, network_state: MagicMock, output: str, compiled: bool
) -> None:
    if compiled:
        mac.read()
    before = mac.bin_files
    mac.calls.clear()
    with patch.object(mcp_server, "load_config", return_value=cas.cfg):
        if output == "mcp_status":
            mcp_server.get_health_status()
        elif output == "mcp_doctor":
            mcp_server.get_doctor_report()
        else:
            assert cas(output) == 0
    assert not {"xcode-select", "swiftc", "helper"} & set(mac.calls)
    network_state.assert_not_called()
    assert mac.bin_files == before


def test_nothing_but_the_two_flags_is_stored(cas: Cas, mac: Mac, network_state: MagicMock) -> None:
    mac.output = '{"expensive": true, "constrained": false, "ssid": "Private Hotspot"}'
    network_state.side_effect = read_network_state
    assert cas("export") == 0
    for folder, _dirs, names in os.walk(cas.cfg.state_dir):
        for name in names:
            assert b"Private Hotspot" not in (Path(folder) / name).read_bytes()
