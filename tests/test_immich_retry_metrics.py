"""Immich request counters, bounded retry waits, and their `bridge` JSON output (#15)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import _run_bridge_phase, main
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.immich import MAX_RETRY_WAIT_SECONDS, ImmichClient
from cloudalbumsync.models import (
    AppConfig,
    BridgeRunResult,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    TransferRunResult,
)
from tests.immich_benchmark import BASE_URL, LibrarySpec, SyntheticImmichServer

NOW = 1_800_000_000.0
SMALL = LibrarySpec(name="small", seed=3, library_assets=130, other_assets=20, albums=2)
METRICS = ("immich_requests", "immich_retries", "immich_request_seconds")

Step = httpx.Response | httpx.HTTPError


@pytest.fixture(autouse=True)
def sleeps() -> Iterator[list[float]]:
    waits: list[float] = []
    with (
        patch("cloudalbumsync.immich.time.sleep", side_effect=waits.append),
        patch("cloudalbumsync.immich.time.time", return_value=NOW),
    ):
        yield waits


def _client(*steps: Step) -> ImmichClient:
    """Client whose server answers with `steps` in order and fails the test on extra requests."""
    remaining = iter(steps)

    def handler(_request: httpx.Request) -> httpx.Response:
        step = next(remaining)
        if isinstance(step, httpx.HTTPError):
            raise step
        return step

    return ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler))


def _busy(status: int = 429, retry_after: str | None = None) -> httpx.Response:
    return httpx.Response(status, headers={"Retry-After": retry_after} if retry_after else {})


def _ok() -> httpx.Response:
    return httpx.Response(200, json=[{"id": "a1"}])


@pytest.mark.parametrize("status", [429, 500, 501, 502, 503, 504, 599])
def test_retryable_status_waits_longer_each_time(status: int, sleeps: list[float]) -> None:
    with _client(_busy(status), _busy(status), _ok()) as client:
        assert client.list_albums() == [{"id": "a1"}]
        assert (client.stats.requests, client.stats.retries) == (3, 2)
    assert len(sleeps) == 2
    assert 0 < sleeps[0] < sleeps[1]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 422])
def test_other_4xx_is_not_retried(status: int, sleeps: list[float]) -> None:
    with _client(_busy(status, "1")) as client:
        with pytest.raises(ImmichApiError, match=f"HTTP {status}"):
            client.list_albums()
        assert (client.stats.requests, client.stats.retries) == (1, 0)
    assert sleeps == []


def test_retries_stop_after_three_attempts(sleeps: list[float]) -> None:
    with _client(_busy(500), _busy(500), _busy(500)) as client:
        with pytest.raises(ImmichApiError, match="HTTP 500"):
            client.list_albums()
        assert (client.stats.requests, client.stats.retries) == (3, 2)
    assert len(sleeps) == 2


def test_connection_errors_count_as_requests(sleeps: list[float]) -> None:
    with _client(httpx.ConnectError("boom"), _ok()) as client:
        client.list_albums()
        assert (client.stats.requests, client.stats.retries) == (2, 1)
    assert sleeps == [0.5]


def _http_date(offset: float) -> str:
    return format_datetime(datetime.fromtimestamp(NOW + offset, UTC), usegmt=True)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("4", 4.0),
        (" 4 ", 4.0),
        (_http_date(7), 7.0),
        # Header asks for less than the normal delay, or lies in the past: keep the normal delay.
        ("0", 0.5),
        (_http_date(-60), 0.5),
        # Unparseable values count as absent.
        ("soon", 0.5),
        ("-5", 0.5),
        ("1.5", 0.5),
        ("Fri, 99 Foo 2026 00:00:00 GMT", 0.5),
    ],
)
def test_retry_after_forms(header: str, expected: float, sleeps: list[float]) -> None:
    with _client(_busy(429, header), _ok()) as client:
        client.list_albums()
    assert sleeps == [expected]


def test_retry_after_date_without_zone_is_utc(sleeps: list[float]) -> None:
    header = datetime.fromtimestamp(NOW + 3, UTC).strftime("%a %b %d %H:%M:%S %Y")
    with _client(_busy(503, header), _ok()) as client:
        client.list_albums()
    assert sleeps == [3.0]


@pytest.mark.parametrize("header", ["11", "3600", "9" * 5000, _http_date(3600)])
def test_retry_after_beyond_bound_fails_without_sleeping(header: str, sleeps: list[float]) -> None:
    with _client(_busy(429, header)) as client, pytest.raises(ImmichApiError, match="HTTP 429"):
        client.list_albums()
    assert sleeps == []


def test_wait_bound_covers_all_retries_of_one_request(sleeps: list[float]) -> None:
    with _client(_busy(429, "6"), _busy(429, "6")) as client, pytest.raises(ImmichApiError):
        client.list_albums()
    assert sleeps == [6.0]
    assert sum(sleeps) <= MAX_RETRY_WAIT_SECONDS


def test_wait_budget_is_per_request(sleeps: list[float]) -> None:
    with _client(_busy(429, "10"), _ok(), _busy(429, "10"), _ok()) as client:
        client.list_albums()
        client.list_albums()
        assert (client.stats.requests, client.stats.retries) == (4, 2)
    assert sleeps == [10.0, 10.0]


def test_request_seconds_add_up_without_retry_waits() -> None:
    clock = [0.0]
    steps = iter([_busy(503), _ok()])

    def handler(_request: httpx.Request) -> httpx.Response:
        clock[0] += 0.25
        return next(steps)

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    with (
        patch("cloudalbumsync.immich.time.perf_counter", side_effect=lambda: clock[0]),
        patch("cloudalbumsync.immich.time.sleep", side_effect=sleep),
        ImmichClient(BASE_URL, "tok_ok", transport=httpx.MockTransport(handler)) as client,
    ):
        client.list_albums()
        assert client.stats.seconds == 0.5
    assert clock == [1.0]


def test_invalid_json_is_not_retried(sleeps: list[float]) -> None:
    with (
        _client(httpx.Response(200, text="<html>")) as client,
        pytest.raises(ImmichApiError, match="invalid JSON"),
    ):
        client.list_albums()
    assert sleeps == []


def _cfg(root: Path, *, mode: str = "immich_api") -> AppConfig:
    state, spool = root / "state", root / "spool"
    state.mkdir()
    spool.mkdir()
    conn = sqlite3.connect(state / "export.db")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.commit()
    conn.close()
    queue = root / "queue.jsonl"
    queue.write_text("", encoding="utf-8")
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode=mode, url=BASE_URL, external_root="/ext", queue_path=queue),
        photos=PhotosConfig(library_path=root / "Photos.photoslibrary"),
    )


@pytest.fixture
def bridge_env() -> Iterator[SyntheticImmichServer]:
    """Patch macOS-only steps and serve a small library whose first request is answered 503."""
    server = SyntheticImmichServer(SMALL, "2.x")
    failures = [_busy(503)]
    clock = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        clock[0] += 0.25
        return failures.pop() if failures else server.handle(request)

    def factory(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
        return ImmichClient(
            url, key, timeout_seconds=timeout_seconds, transport=httpx.MockTransport(handler)
        )

    cli = "cloudalbumsync.cli."
    with (
        patch("cloudalbumsync.immich.time.perf_counter", side_effect=lambda: clock[0]),
        patch(cli + "verify_system_photo_library"),
        patch(cli + "check_photos_automation_tcc"),
        patch(cli + "verify_photos_library_schema", return_value={"library_uuid": "LIB"}),
        patch(cli + "refresh_photos_snapshot", return_value=({}, True, True)),
        patch(cli + "run_transfer", return_value=TransferRunResult(status="ok")),
        patch(cli + "apply_jxa_batches", return_value=(0, 0)),
        patch(cli + "run_photokit_removals", return_value=0),
        patch(cli + "resolve_config_api_key", return_value="tok_ok"),
        patch(cli + "ImmichClient", side_effect=factory),
    ):
        yield server


def _bridge_json(cfg: AppConfig, argv: list[str], out: Callable[[], str]) -> dict[str, Any]:
    with patch("cloudalbumsync.cli.load_config", return_value=cfg):
        assert main(argv) == 0
    text = out()
    document: dict[str, Any] = json.loads(text[text.index('{\n  "bridge"') :])
    bridge: dict[str, Any] = document["bridge"]
    return bridge


@pytest.mark.parametrize("argv", [["bridge"], ["bridge", "--dry-run"], ["flush"]])
def test_bridge_json_reports_metrics(
    argv: list[str],
    tmp_path: Path,
    bridge_env: SyntheticImmichServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bridge = _bridge_json(_cfg(tmp_path.resolve()), argv, lambda: capsys.readouterr().out)
    # 1 album list + 2 album details + 1 version + 1 search page, plus 1 offline
    # canary query on live runs, plus the 503 that was retried.
    canary = int("--dry-run" not in argv)
    assert sum(bridge_env.requests.values()) == 5 + canary
    assert bridge["immich_requests"] == 6 + canary
    assert bridge["immich_retries"] == 1
    assert bridge["immich_request_seconds"] == 1.5 + 0.25 * canary


@pytest.mark.parametrize("mode", ["jsonl_queue", "disabled"])
def test_metrics_are_zero_without_the_api(
    mode: str,
    tmp_path: Path,
    bridge_env: SyntheticImmichServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _cfg(tmp_path.resolve(), mode=mode)
    for argv in (["bridge"], ["flush"]):
        bridge = _bridge_json(cfg, argv, lambda: capsys.readouterr().out)
        assert [bridge[name] for name in METRICS] == [0, 0, 0.0]
    assert not bridge_env.requests


def test_metrics_are_zero_when_writeback_is_off_and_by_default(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    off = replace(cfg, photos=replace(cfg.photos, writeback_enabled=False))
    for result in (_run_bridge_phase(off), BridgeRunResult(status="ok")):
        assert [result.to_dict()[name] for name in METRICS] == [0, 0, 0.0]


def test_parse_retry_after_rejects_empty_and_none() -> None:
    from unittest.mock import patch

    from cloudalbumsync.immich import _parse_retry_after

    assert _parse_retry_after(None) is None
    assert _parse_retry_after("") is None
    assert _parse_retry_after("   ") is None
    with patch("cloudalbumsync.immich.parsedate_to_datetime", return_value=None):
        assert _parse_retry_after("not-a-date") is None
