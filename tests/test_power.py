"""Hermetic tests for the `pmset` power-state reader."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.exceptions import UnsafePathError
from cloudalbumsync.power import (
    PowerState,
    parse_low_power_mode,
    parse_power_source,
    read_power_state,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pmset"
PMSET = "/usr/bin/pmset"
UNKNOWN = PowerState(source="unknown", low_power_mode="unknown")


def _sample(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakePmset:
    """Runner stub that answers `pmset -g batt` and `pmset -g` and records each call."""

    def __init__(
        self,
        batt: str | Exception = "",
        settings: str | Exception = "",
        returncode: int = 0,
    ) -> None:
        self.batt = batt
        self.settings = settings
        self.returncode = returncode
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, kwargs))
        answer = self.batt if argv[1:] == ["-g", "batt"] else self.settings
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, self.returncode, stdout=answer, stderr="")


@pytest.fixture
def on_macos() -> Iterator[None]:
    with (
        patch("cloudalbumsync.power.sys.platform", "darwin"),
        patch("cloudalbumsync.power.resolve_trusted_binary", return_value=PMSET),
    ):
        yield


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("batt_ac.txt", "ac"),
        ("batt_battery.txt", "battery"),
        ("batt_desktop.txt", "ac"),
        ("batt_unrecognized.txt", "unknown"),
        ("unrecognized.txt", "unknown"),
    ],
)
def test_power_source_from_sample(fixture: str, expected: str) -> None:
    assert parse_power_source(_sample(fixture)) == expected


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("  Now drawing from 'AC Power'\n", "ac"),
        ("\n\n  Now drawing from 'Battery Power'\n -InternalBattery-0", "battery"),
    ],
)
def test_power_source_ignores_leading_whitespace_and_blank_lines(
    output: str, expected: str
) -> None:
    assert parse_power_source(output) == expected


@pytest.mark.parametrize(
    "output", ["", "\n", "AC Power", "Now drawing from ''", "Now drawing from 'ac power'"]
)
def test_power_source_is_unknown_for_other_text(output: str) -> None:
    assert parse_power_source(output) == "unknown"


@pytest.mark.parametrize(
    ("fixture", "expected"),
    [
        ("settings_lowpowermode_on.txt", "on"),
        ("settings_lowpowermode_off.txt", "off"),
        ("settings_powermode_automatic.txt", "off"),
        ("settings_powermode_low.txt", "on"),
        ("settings_powermode_high.txt", "off"),
        ("settings_no_key.txt", "unknown"),
        ("unrecognized.txt", "unknown"),
    ],
)
def test_low_power_mode_from_sample(fixture: str, expected: str) -> None:
    assert parse_low_power_mode(_sample(fixture)) == expected


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("lowpowermode 0\npowermode 1\n", "on"),
        ("lowpowermode 1\npowermode 0\n", "on"),
        ("lowpowermode 0\npowermode 2\n", "off"),
        ("\tpowermode\t \t1  \n", "on"),
        ("powermode 10\n", "off"),
        ("powermode " + "9" * 5000, "off"),
        ("xpowermode 1\npowermodes 1\n", "unknown"),
        ("lowpowermode\npowermode maybe\n", "unknown"),
        ("", "unknown"),
    ],
)
def test_low_power_mode_matches_whole_key_and_value(output: str, expected: str) -> None:
    assert parse_low_power_mode(output) == expected


def test_power_state_is_frozen() -> None:
    with pytest.raises(FrozenInstanceError):
        UNKNOWN.source = "ac"  # type: ignore[misc]


@pytest.mark.usefixtures("on_macos")
def test_read_power_state_combines_both_reports() -> None:
    runner = FakePmset(_sample("batt_battery.txt"), _sample("settings_lowpowermode_on.txt"))
    assert read_power_state(runner=runner) == PowerState(source="battery", low_power_mode="on")


@pytest.mark.usefixtures("on_macos")
def test_pmset_calls_are_hardened() -> None:
    runner = FakePmset()
    read_power_state(runner=runner)
    assert [argv for argv, _ in runner.calls] == [[PMSET, "-g", "batt"], [PMSET, "-g"]]
    for _, kwargs in runner.calls:
        assert kwargs["shell"] is False
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert 0 < kwargs["timeout"] <= 5


@pytest.mark.usefixtures("on_macos")
def test_default_runner_is_subprocess_run() -> None:
    fake = FakePmset(_sample("batt_ac.txt"), _sample("settings_powermode_high.txt"))
    with patch("cloudalbumsync.power.subprocess.run", side_effect=fake):
        assert read_power_state() == PowerState(source="ac", low_power_mode="off")
    assert len(fake.calls) == 2


def test_off_macos_starts_no_process() -> None:
    runner = FakePmset(_sample("batt_ac.txt"), _sample("settings_lowpowermode_on.txt"))
    with (
        patch("cloudalbumsync.power.sys.platform", "linux"),
        patch("cloudalbumsync.power.resolve_trusted_binary") as resolver,
    ):
        assert read_power_state(runner=runner) == UNKNOWN
    resolver.assert_not_called()
    assert runner.calls == []


def test_missing_pmset_gives_unknown() -> None:
    runner = FakePmset(_sample("batt_ac.txt"), _sample("settings_lowpowermode_on.txt"))
    with (
        patch("cloudalbumsync.power.sys.platform", "darwin"),
        patch(
            "cloudalbumsync.power.resolve_trusted_binary",
            side_effect=UnsafePathError("Trusted executable not found: pmset"),
        ) as resolver,
    ):
        assert read_power_state(runner=runner) == UNKNOWN
    resolver.assert_called_with("pmset")
    assert runner.calls == []


@pytest.mark.usefixtures("on_macos")
def test_non_zero_exit_gives_unknown() -> None:
    runner = FakePmset(
        _sample("batt_ac.txt"), _sample("settings_lowpowermode_on.txt"), returncode=1
    )
    assert read_power_state(runner=runner) == UNKNOWN


@pytest.mark.usefixtures("on_macos")
@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired([PMSET], 3.0),
        FileNotFoundError(PMSET),
        PermissionError(PMSET),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_failed_call_gives_unknown(error: Exception) -> None:
    assert read_power_state(runner=FakePmset(error, error)) == UNKNOWN


@pytest.mark.usefixtures("on_macos")
def test_one_failed_call_keeps_the_other_value() -> None:
    timeout = subprocess.TimeoutExpired([PMSET], 3.0)
    settings = _sample("settings_lowpowermode_off.txt")
    assert read_power_state(runner=FakePmset(timeout, settings)) == PowerState("unknown", "off")
    batt = _sample("batt_ac.txt")
    assert read_power_state(runner=FakePmset(batt, timeout)) == PowerState("ac", "unknown")


@pytest.mark.usefixtures("on_macos")
def test_unexpected_output_gives_unknown() -> None:
    text = _sample("unrecognized.txt")
    assert read_power_state(runner=FakePmset(text, text)) == UNKNOWN
