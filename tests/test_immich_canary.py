"""Immich mount canary: offline spike, path mismatch and empty library detection (#33)."""

from __future__ import annotations

import json
import sqlite3
import stat
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import _run_bridge_phase
from cloudalbumsync.exceptions import ImmichApiError
from cloudalbumsync.health import evaluate_health, run_doctor
from cloudalbumsync.immich import (
    IMMICH_CANARY_FILE,
    MATCH_RATE_FLOOR,
    OFFLINE_PAGE_SIZE,
    OFFLINE_SHARE_THRESHOLD,
    ImmichClient,
    load_immich_canary,
    record_immich_canary,
)
from cloudalbumsync.models import (
    AppConfig,
    HealthLayerStatus,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
    SyncedAssetRecord,
)
from cloudalbumsync.remediation import canary_hints
from cloudalbumsync.sync_db import SyncStateStore

BASE_URL = "https://immich.example.invalid"
LIBRARY_SIZE = 100
Handler = Callable[[httpx.Request], httpx.Response]
Version = tuple[int, int, int]
VERSION_PATH, SEARCH_PATH = "/api/server/version", "/api/search/metadata"
FLAT_OFFLINE = {"isOffline": True, "page": 1, "size": OFFLINE_PAGE_SIZE}
STRUCTURED_OFFLINE = {"filter": {"isOffline": {"eq": True}}, "size": OFFLINE_PAGE_SIZE}
FLAT_OFFLINE_IN_ROOT = FLAT_OFFLINE | {"originalPath": "/ext/"}
STRUCTURED_OFFLINE_IN_ROOT = {
    "filter": {"isOffline": {"eq": True}, "originalPath": {"startsWith": "/ext/"}},
    "size": OFFLINE_PAGE_SIZE,
}


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


def _uuid(i: int) -> str:
    return f"{i:08d}-1111-4111-8111-111111111111"


def _assets(count: int, *, root: str = "/ext", name: str = "img") -> list[dict[str, Any]]:
    return [
        {"id": f"{name}-{i}", "originalPath": f"{root}/2026/{name}{i}.heic"} for i in range(count)
    ]


def _cfg(root: Path, *, mode: str = "immich_api", writeback: bool = True) -> AppConfig:
    state, spool = root / "state", root / "spool"
    state.mkdir()
    spool.mkdir()
    conn = sqlite3.connect(state / "export.db")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.executemany(
        "INSERT INTO export_data VALUES (?, ?)",
        [(_uuid(i), str(spool / f"2026/img{i}.heic")) for i in range(LIBRARY_SIZE)],
    )
    conn.commit()
    conn.close()
    return AppConfig(
        state_dir=state,
        spool=SpoolConfig(dir=spool, free_min_gb=0.0),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode=mode, url=BASE_URL, external_root="/ext"),
        photos=PhotosConfig(library_path=root / "P.photoslibrary", writeback_enabled=writeback),
    )


def _mark_synced(cfg: AppConfig) -> None:
    SyncStateStore(cfg.state_dir).upsert_synced_assets(
        [SyncedAssetRecord(_uuid(0), 1.0, "s", ("2026/img0.heic",), 2.0)]
    )


def _version_response(version: Version | None) -> httpx.Response:
    if version is None:
        return httpx.Response(404)
    return httpx.Response(200, json=dict(zip(("major", "minor", "patch"), version, strict=True)))


def _path_matches(path: str, wanted: str | dict[str, str] | None) -> bool:
    """Match like Immich: a flat search finds the text anywhere, a structured one at the start."""
    if isinstance(wanted, dict):
        return path.startswith(wanted["startsWith"])
    return wanted is None or wanted in path


def _server(
    live: list[dict[str, Any]],
    offline: list[dict[str, Any]] | httpx.Response,
    calls: list[dict[str, Any]],
    *,
    version: Version | None = None,
    paths: list[str] | None = None,
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if paths is not None:
            paths.append(request.url.path)
        if request.url.path == "/api/albums":
            return httpx.Response(200, json=[])
        if request.url.path == VERSION_PATH:
            return _version_response(version)
        body: dict[str, Any] = json.loads(request.content)
        calls.append(body)
        tree = body.get("filter", body)
        if tree.get("isOffline"):
            if isinstance(offline, httpx.Response):
                return offline
            # A flat offline search includes the trash; a structured one unless `trashedAt` is set.
            pool = [a for a in offline if "trashedAt" not in tree or not a.get("isTrashed")]
            pool = [a for a in pool if _path_matches(a["originalPath"], tree.get("originalPath"))]
        else:
            pool = live
        start = (body.get("page", 1) - 1) * body["size"]
        items = pool[start : start + body["size"]]
        return httpx.Response(200, json={"assets": {"items": items}})

    return handler


def _tick(
    cfg: AppConfig,
    live: list[dict[str, Any]],
    offline: list[dict[str, Any]] | httpx.Response,
    *,
    dry_run: bool = False,
    version: Version | None = None,
    paths: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Run one bridge tick against a mock Immich; return the search request bodies."""
    calls: list[dict[str, Any]] = []
    transport = httpx.MockTransport(_server(live, offline, calls, version=version, paths=paths))

    def factory(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
        return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

    with (
        patch("cloudalbumsync.cli.verify_system_photo_library"),
        patch("cloudalbumsync.cli.check_photos_automation_tcc"),
        patch("cloudalbumsync.cli.refresh_photos_snapshot", return_value=({}, True, True)),
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value="k"),
        patch("cloudalbumsync.cli.ImmichClient", side_effect=factory),
        patch("cloudalbumsync.cli.apply_jxa_batches", return_value=(0, 0)),
        patch("cloudalbumsync.cli.run_photokit_removals", return_value=0),
    ):
        result = _run_bridge_phase(cfg, dry_run=dry_run)
    assert result.status == ("dry_run" if dry_run else "ok")
    return calls


def _bridge(cfg: AppConfig, *, now_ts: float | None = None) -> HealthLayerStatus:
    report = evaluate_health(cfg, now_ts=now_ts)
    assert [layer.layer for layer in report.layers] == ["spool", "transfer", "bridge", "freshness"]
    return next(layer for layer in report.layers if layer.layer == "bridge")


def test_healthy_tick_records_counts_with_one_extra_request(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _mark_synced(cfg)
    outside = _assets(5, root="/other", name="else")
    calls = _tick(cfg, _assets(LIBRARY_SIZE) + outside, outside)

    offline_calls = [body for body in calls if "isOffline" in body]
    assert offline_calls == [FLAT_OFFLINE_IN_ROOT]
    path = cfg.state_dir / IMMICH_CANARY_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert "/ext" not in text and "img" not in text
    raw = json.loads(text)
    assert (raw["offline_count"], raw["live_count"], raw["matched_count"]) == (
        0,
        LIBRARY_SIZE,
        LIBRARY_SIZE,
    )
    layer = _bridge(cfg, now_ts=raw["checked_at"] + 7200)
    assert layer.status == "ok"
    assert "Immich canary ok" in layer.summary and "2.0h ago" in layer.summary
    assert layer.details["immich_canary"]["match_rate"] == 1.0
    assert layer.details["immich_canary"]["age_seconds"] == 7200


@pytest.mark.parametrize("extra", [0, 1])
def test_offline_spike_warns_only_above_threshold(tmp_path: Path, extra: int) -> None:
    cfg = _cfg(tmp_path.resolve())
    at_threshold = round(OFFLINE_SHARE_THRESHOLD * LIBRARY_SIZE)
    offline = at_threshold + extra
    _tick(cfg, _assets(LIBRARY_SIZE - offline), _assets(offline, name="gone"))
    layer = _bridge(cfg)
    assert layer.status == ("warn" if extra else "ok")
    assert ("offline spike" in layer.summary) is bool(extra)
    assert layer.details["immich_canary"]["offline_count"] == offline


def test_full_offline_page_is_a_spike_whatever_the_share(tmp_path: Path) -> None:
    state = tmp_path.resolve()
    record = record_immich_canary(
        state,
        offline=(OFFLINE_PAGE_SIZE, True),
        live_count=OFFLINE_PAGE_SIZE * 1000,
        matched_count=OFFLINE_PAGE_SIZE * 1000,
        synced_count=1,
    )
    assert record is not None and record.warnings == ("offline_spike",)

    root = state / "tick"
    root.mkdir()
    cfg = _cfg(root)
    calls = _tick(cfg, _assets(LIBRARY_SIZE), _assets(OFFLINE_PAGE_SIZE + 5, name="gone"))
    assert sum("isOffline" in body for body in calls) == 1
    layer = _bridge(cfg)
    assert layer.status == "warn"
    assert f"offline spike: at least {OFFLINE_PAGE_SIZE} " in layer.summary


@pytest.mark.parametrize("below", [0, 1])
def test_path_mismatch_warns_only_below_floor(tmp_path: Path, below: int) -> None:
    cfg = _cfg(tmp_path.resolve())
    matched = round(MATCH_RATE_FLOOR * LIBRARY_SIZE) - below
    _tick(cfg, _assets(matched) + _assets(LIBRARY_SIZE - matched, name="stray"), [])
    layer = _bridge(cfg)
    assert layer.status == ("warn" if below else "ok")
    assert ("path mismatch" in layer.summary) is bool(below)
    assert layer.details["immich_canary"]["matched_count"] == matched


@pytest.mark.parametrize("synced", [True, False])
def test_empty_library_warns_when_assets_were_synced(tmp_path: Path, synced: bool) -> None:
    cfg = _cfg(tmp_path.resolve())
    if synced:
        _mark_synced(cfg)
    _tick(cfg, _assets(3, root="/other"), [])
    layer = _bridge(cfg)
    assert layer.status == ("warn" if synced else "ok")
    assert ("no live assets" in layer.summary) is synced
    assert ("not scanned" in layer.summary) is synced
    assert layer.details["immich_canary"]["match_rate"] is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(403),
        httpx.Response(200, json={"assets": {}}),
        httpx.Response(200, json={"assets": {"items": [None]}}),
        httpx.Response(200, json=[]),
    ],
)
def test_failed_offline_request_is_unknown_and_not_retried(
    tmp_path: Path, response: httpx.Response
) -> None:
    cfg = _cfg(tmp_path.resolve())
    calls = _tick(cfg, _assets(LIBRARY_SIZE), response)
    assert sum("isOffline" in body for body in calls) == 1
    layer = _bridge(cfg)
    assert layer.status == "ok"
    assert "Immich canary unknown" in layer.summary
    assert layer.details["immich_canary"]["offline_count"] is None


def test_offline_network_error_is_not_retried() -> None:
    attempts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == VERSION_PATH:
            return httpx.Response(404)
        attempts.append(request.url.path)
        raise httpx.ConnectError("down")

    with (
        ImmichClient(BASE_URL, "k", transport=httpx.MockTransport(handler)) as client,
        pytest.raises(ImmichApiError),
    ):
        client.search_offline_assets()
    assert attempts == ["/api/search/metadata"]


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (None, FLAT_OFFLINE),
        ((2, 0, 0), FLAT_OFFLINE),
        ((3, 1, 9), FLAT_OFFLINE),
        ((3, 2, 0), STRUCTURED_OFFLINE),
        ((4, 0, 1), STRUCTURED_OFFLINE),
    ],
)
def test_offline_body_follows_the_server_version(
    version: Version | None, expected: dict[str, Any]
) -> None:
    calls: list[dict[str, Any]] = []
    transport = httpx.MockTransport(_server([], _assets(2), calls, version=version))
    with ImmichClient(BASE_URL, "k", transport=transport) as client:
        assert client.search_offline_assets() == _assets(2)
    assert calls == [expected]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, json={"assets": {}}),
        httpx.Response(200, json={"assets": {"items": [None]}}),
        httpx.Response(200, json=[]),
    ],
)
def test_structured_offline_search_raises_and_is_not_retried(response: httpx.Response) -> None:
    calls: list[dict[str, Any]] = []
    transport = httpx.MockTransport(_server([], response, calls, version=(3, 2, 0)))
    with (
        ImmichClient(BASE_URL, "k", transport=transport) as client,
        pytest.raises(ImmichApiError),
    ):
        client.search_offline_assets()
    assert calls == [STRUCTURED_OFFLINE]


@pytest.mark.parametrize("version", [None, (3, 1, 9), (3, 2, 0)], ids=str)
def test_tick_counts_trashed_offline_assets_without_more_requests(
    tmp_path: Path, version: Version | None
) -> None:
    cfg = _cfg(tmp_path.resolve())
    offline = [asset | {"isTrashed": True} for asset in _assets(7, name="gone")]
    paths: list[str] = []
    with patch("cloudalbumsync.immich.time.time", return_value=1000.0):
        calls = _tick(cfg, _assets(LIBRARY_SIZE), offline, version=version, paths=paths)
    structured = version == (3, 2, 0)
    assert calls[-1] == (STRUCTURED_OFFLINE_IN_ROOT if structured else FLAT_OFFLINE_IN_ROOT)
    assert sorted(paths) == ["/api/albums", SEARCH_PATH, SEARCH_PATH, VERSION_PATH]
    raw = json.loads((cfg.state_dir / IMMICH_CANARY_FILE).read_text(encoding="utf-8"))
    assert raw == {
        "state": "warn",
        "offline_count": 7,
        "offline_truncated": False,
        "live_count": LIBRARY_SIZE,
        "matched_count": LIBRARY_SIZE,
        "checked_at": 1000.0,
        "full_sweep_at": 1000.0,
        "warnings": ["offline_spike"],
    }


def test_failed_offline_request_does_not_hide_an_empty_library(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _mark_synced(cfg)
    _tick(cfg, [], httpx.Response(500))
    layer = _bridge(cfg)
    assert layer.details["immich_canary"]["state"] == "warn"
    assert layer.status == "warn" and "no live assets" in layer.summary


def test_dry_run_neither_requests_nor_records(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    calls = _tick(cfg, _assets(LIBRARY_SIZE), [], dry_run=True)
    assert calls and not any("isOffline" in body for body in calls)
    assert not (cfg.state_dir / IMMICH_CANARY_FILE).exists()


def test_delta_tick_keeps_full_sweep_baseline(tmp_path: Path) -> None:
    state = tmp_path.resolve()

    def delta() -> Any:
        return record_immich_canary(
            state,
            offline=(0, False),
            live_count=0,
            matched_count=0,
            synced_count=9,
            full_sweep=False,
        )

    assert delta() is None  # no baseline to compare against yet
    assert load_immich_canary(state) is None
    record_immich_canary(state, offline=(0, False), live_count=9, matched_count=9, synced_count=9)
    record = delta()
    assert record == load_immich_canary(state)
    assert (record.live_count, record.matched_count, record.state) == (9, 9, "ok")


@pytest.mark.parametrize(
    ("mode", "writeback"), [("jsonl_queue", True), ("disabled", True), ("immich_api", False)]
)
def test_canary_not_available_when_the_api_bridge_is_off(
    tmp_path: Path, mode: str, writeback: bool
) -> None:
    cfg = _cfg(tmp_path.resolve(), mode=mode, writeback=writeback)
    record_immich_canary(
        cfg.state_dir, offline=(5, False), live_count=0, matched_count=0, synced_count=1
    )
    layer = _bridge(cfg)
    assert layer.status == "ok"
    assert "Immich canary not available" in layer.summary
    assert layer.details["immich_canary"] == {"state": "not_available"}


_VALID: dict[str, Any] = {
    "state": "ok",
    "offline_count": 0,
    "offline_truncated": False,
    "live_count": 1,
    "matched_count": 1,
    "checked_at": 1.0,
    "warnings": [],
}


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{not json",
        "[]",
        "{}",
        json.dumps({**_VALID, "state": "bogus"}),
        json.dumps({**_VALID, "state": []}),
        json.dumps({**_VALID, "warnings": [{}]}),
        json.dumps({**_VALID, "live_count": -1}),
        json.dumps({**_VALID, "matched_count": True}),
        json.dumps({**_VALID, "live_count": 1, "matched_count": 2}),
        json.dumps({**_VALID, "offline_count": "3"}),
        json.dumps({**_VALID, "checked_at": float("nan")}),
        json.dumps({**_VALID, "checked_at": "now"}),
        json.dumps({**_VALID, "warnings": "offline_spike"}),
        json.dumps({**_VALID, "warnings": ["bogus"]}),
    ],
)
def test_missing_or_corrupt_record_is_not_available(tmp_path: Path, content: str | None) -> None:
    cfg = _cfg(tmp_path.resolve())
    if content is not None:
        (cfg.state_dir / IMMICH_CANARY_FILE).write_text(content, encoding="utf-8")
    layer = _bridge(cfg)
    assert layer.status == "ok"
    assert layer.details["immich_canary"] == {"state": "not_available"}


def test_status_and_doctor_read_the_record_without_http(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    _tick(cfg, [], _assets(LIBRARY_SIZE, name="gone"))
    with patch("httpx.Client", side_effect=AssertionError("no HTTP allowed")):
        assert "offline spike" in _bridge(cfg).summary
        report = run_doctor(cfg, redact=True)
    canary = report["checks"]["immich_canary"]
    assert canary["warnings"] == ["offline_spike"]
    assert canary["hints"] == canary_hints(["offline_spike"])
    assert canary["age_seconds"] >= 0


def test_full_offline_page_outside_external_root_is_not_a_spike(tmp_path: Path) -> None:
    """Another library's 1000 offline assets must not page OFFLINE_SPIKE for this root."""
    record = record_immich_canary(
        tmp_path, offline=(0, True), live_count=100, matched_count=100, synced_count=100
    )
    assert record is not None
    assert record.warnings == ()
    assert record.state == "unknown"


@pytest.mark.parametrize("version", [None, (3, 1, 9), (3, 2, 0), (4, 0, 1)], ids=str)
@pytest.mark.parametrize(("gone", "state"), [(0, "ok"), (7, "warn")])
def test_offline_assets_of_another_library_do_not_fill_the_page(
    tmp_path: Path, version: Version | None, gone: int, state: str
) -> None:
    cfg = _cfg(tmp_path.resolve())
    other = _assets(OFFLINE_PAGE_SIZE + 5, root="/other", name="else")
    calls = _tick(cfg, _assets(LIBRARY_SIZE), other + _assets(gone, name="gone"), version=version)
    assert sum("isOffline" in body.get("filter", body) for body in calls) == 1
    record = load_immich_canary(cfg.state_dir)
    assert record is not None
    assert (record.state, record.offline_count, record.offline_truncated) == (state, gone, False)


def test_offline_path_that_only_contains_the_root_is_not_counted(tmp_path: Path) -> None:
    """The flat filter matches anywhere in the path, so the local check has to stay."""
    cfg = _cfg(tmp_path.resolve())
    _tick(cfg, _assets(LIBRARY_SIZE), _assets(20, root="/mnt/ext") + _assets(1, name="gone"))
    record = load_immich_canary(cfg.state_dir)
    assert record is not None and (record.state, record.offline_count) == ("ok", 1)


@pytest.mark.parametrize(
    ("version", "scoped", "unscoped"),
    [
        (None, FLAT_OFFLINE_IN_ROOT, FLAT_OFFLINE),
        ((3, 1, 9), FLAT_OFFLINE_IN_ROOT, FLAT_OFFLINE),
        ((3, 2, 0), STRUCTURED_OFFLINE_IN_ROOT, STRUCTURED_OFFLINE),
        ((4, 0, 1), STRUCTURED_OFFLINE_IN_ROOT, STRUCTURED_OFFLINE),
    ],
)
def test_offline_body_is_limited_to_a_root_the_server_can_filter(
    version: Version | None, scoped: dict[str, Any], unscoped: dict[str, Any]
) -> None:
    calls: list[dict[str, Any]] = []
    transport = httpx.MockTransport(_server([], [], calls, version=version))
    with ImmichClient(BASE_URL, "k", transport=transport) as client:
        for root in ("/ext", "/ext/", "/", "/Fotos/M\u00fcnchen", "/ext\\photos"):
            client.search_offline_assets(external_root=root)
    assert calls == [scoped, scoped, unscoped, unscoped, unscoped]


@pytest.mark.parametrize("version", [(3, 1, 9), (3, 2, 0)], ids=str)
def test_root_the_server_cannot_filter_is_still_checked_locally(
    tmp_path: Path, version: Version
) -> None:
    cfg = _cfg(tmp_path.resolve())
    root = "/M\u00fcnchen"
    cfg = replace(cfg, immich=replace(cfg.immich, external_root=root))
    live = _assets(LIBRARY_SIZE, root=root)
    # The server may store the other Unicode form of the same root.
    gone = _assets(7, root="/Mu\u0308nchen", name="gone")
    _tick(cfg, live, _assets(5, root="/other") + gone, version=version)
    record = load_immich_canary(cfg.state_dir)
    assert record is not None and (record.state, record.offline_count) == ("warn", 7)


def test_warnings_take_precedence_over_unknown_offline(tmp_path: Path) -> None:
    record = record_immich_canary(
        tmp_path, offline=None, live_count=0, matched_count=0, synced_count=5
    )
    assert record is not None
    assert record.state == "warn"
    assert "no_live_assets" in record.warnings[0] or record.warnings


def test_canary_accepts_integer_timestamp_and_rejects_oversize(tmp_path: Path) -> None:
    record_immich_canary(
        tmp_path, offline=(0, False), live_count=1, matched_count=1, synced_count=1
    )
    path = tmp_path / IMMICH_CANARY_FILE
    data = json.loads(path.read_text())
    data["checked_at"] = 1700000000
    path.write_text(json.dumps(data))
    loaded = load_immich_canary(tmp_path)
    assert loaded is not None and loaded.checked_at == 1700000000.0
    data["checked_at"] = True
    path.write_text(json.dumps(data))
    assert load_immich_canary(tmp_path) is None
    path.write_text(" " * (70 * 1024) + json.dumps(data))
    assert load_immich_canary(tmp_path) is None


def test_canary_storage_errors_do_not_abort_bridge_tick(tmp_path: Path) -> None:
    import sqlite3

    cfg = _cfg(tmp_path.resolve())
    _mark_synced(cfg)
    with patch(
        "cloudalbumsync.cli.SyncStateStore.synced_count", side_effect=sqlite3.OperationalError("io")
    ):
        _tick(cfg, _assets(1), httpx.Response(200))
    loaded = load_immich_canary(cfg.state_dir)
    assert loaded is not None and loaded.live_count == 1
    with patch("cloudalbumsync.cli.record_immich_canary", side_effect=OSError("disk full")):
        _tick(cfg, _assets(1), httpx.Response(200))


def test_delta_tick_shows_the_age_of_the_last_full_sweep(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path.resolve())
    counts: dict[str, Any] = {"live_count": 9, "matched_count": 0, "synced_count": 9}
    with patch("cloudalbumsync.immich.time.time", return_value=1000.0):
        record_immich_canary(cfg.state_dir, offline=(0, False), **counts)
    assert "full sweep" not in _bridge(cfg, now_ts=4600.0).summary
    with patch("cloudalbumsync.immich.time.time", return_value=4600.0):
        record_immich_canary(cfg.state_dir, offline=(0, False), full_sweep=False, **counts)
    layer = _bridge(cfg, now_ts=8200.0)
    assert "(checked 1.0h ago, full sweep 2.0h ago)" in layer.summary
    details = layer.details["immich_canary"]
    assert (details["age_seconds"], details["full_sweep_age_seconds"]) == (3600, 7200)


def test_record_without_a_full_sweep_time_uses_the_check_time(tmp_path: Path) -> None:
    """Records from before `full_sweep_at` existed were all written by full sweeps."""
    path = tmp_path.resolve() / IMMICH_CANARY_FILE
    path.write_text(json.dumps(_VALID), encoding="utf-8")
    loaded = load_immich_canary(path.parent)
    assert loaded is not None and loaded.full_sweep_at == 1.0
    path.write_text(json.dumps({**_VALID, "full_sweep_at": "then"}), encoding="utf-8")
    assert load_immich_canary(path.parent) is None
