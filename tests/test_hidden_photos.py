"""`hidden_exposure` in `cas doctor --probe-immich`: hidden photos that Immich shows (#185)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync import credentials, mcp_server
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.health import run_doctor
from cloudalbumsync.hidden_photos import HINTS, evaluate_exposure
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE
from cloudalbumsync.sandbox import sandbox_health_report
from cloudalbumsync.tcc_identity import (
    BASELINE_FILE,
    CaptureStatus,
    IdentityCapture,
    InterpreterIdentity,
)
from tests.test_immich_account import KEY, USER, VERSION_REQUEST, _config, _Server

COUNTS = ("hidden_photos", "exported", "in_timeline", "archived")
SHAPES = [(3, 1, 9), (4, 0, 1)]  # flat and structured search


def _uuid(number: int) -> str:
    return f"{number:08d}-1111-4111-8111-111111111111"


def _name(number: int, suffix: str = ".heic") -> str:
    return f"2026/IMG_{number:08d}{suffix}"


def _asset(number: int, visibility: Any = "timeline", suffix: str = ".heic") -> dict[str, Any]:
    path = f"/ext/{_name(number, suffix)}"
    return {"id": f"as{number}{suffix}", "originalPath": path, "visibility": visibility}


def _record(number: int, visibility: Any) -> dict[str, Any]:
    return {"uuid": _uuid(number), "visibility": visibility}


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No host key stores, no retry waits, and no real preflight checks."""
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    with (
        patch("cloudalbumsync.immich.time.sleep"),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(
            "cloudalbumsync.health.verify_photos_library_schema",
            return_value={"asset_count": 3, "library_uuid": None},
        ),
    ):
        yield


def _row(*, hidden: bool) -> dict[str, Any]:
    return {"user_albums": [], "hidden": hidden}


def _setup(
    tmp_path: Path,
    *,
    hidden: tuple[int, ...] = (1, 2, 3, 4),
    visible: tuple[int, ...] = (5,),
    exported: tuple[int, ...] = (1, 2, 3, 5),
    **config: Any,
) -> tuple[Path, Path]:
    """Write a config, a snapshot and a WAL-mode `export.db`; return (config, state_dir)."""
    path = _config(tmp_path, **config)
    state_dir = load_config(path).state_dir
    state_dir.mkdir(parents=True)
    rows = {_uuid(n): _row(hidden=n in hidden) for n in (*hidden, *visible)}
    (state_dir / SNAPSHOT_FILE).write_text(json.dumps(rows), encoding="utf-8")
    conn = sqlite3.connect(state_dir / "export.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.executemany(
        "INSERT INTO export_data VALUES (?, ?)", [(_uuid(n), _name(n)) for n in exported]
    )
    conn.commit()
    conn.close()
    return path, state_dir


def _immich(
    *assets: dict[str, Any], version: tuple[int, int, int] = (4, 0, 1), page_size: int = 100
) -> _Server:
    """Mock Immich that serves `assets` in pages of the requested size, in either shape."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json=USER)
        if request.url.path == "/api/server/version":
            keys = ("major", "minor", "patch")
            return httpx.Response(200, json=dict(zip(keys, version, strict=True)))
        body = json.loads(request.content)
        structured = version >= (3, 2, 0)
        assert ("filter" in body) is structured
        start = int(body.get("cursor", 0)) if structured else (body["page"] - 1) * body["size"]
        end = start + body["size"]
        more = end < len(assets)
        token = str(end) if structured else str(body.get("page", 1) + 1)
        found = {
            "items": assets[start:end],
            "nextCursor" if structured else "nextPage": token if more else None,
        }
        return httpx.Response(200, json={"assets": found})

    return _Server(handler)


def _search_answer(answer: httpx.Response | Exception) -> _Server:
    """Mock Immich whose account and version requests work, but whose search does not."""
    working = _immich()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/search/metadata":
            return working._handler(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return _Server(handler)


def _searches(server: _Server) -> list[httpx.Request]:
    return [r for r in server.requests if r.url.path == "/api/search/metadata"]


def _doctor(
    config: Path, server: _Server, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[dict[str, Any], str]:
    with server.patched():
        assert main(["--config", str(config), "doctor", "--probe-immich", *flags]) == 0
    out, err = capsys.readouterr()
    check: dict[str, Any] = json.loads(out)["checks"]["hidden_exposure"]
    return check, out + err


# --------------------------------------------------------------------------- pure function


def _evaluate(hidden: set[int], exported: set[int], *records: dict[str, Any]) -> Any:
    return evaluate_exposure({_uuid(n) for n in hidden}, {_uuid(n) for n in exported}, records)


def test_counts_only_hidden_photos() -> None:
    result = _evaluate(
        {1, 2, 3, 4},
        {1, 2, 3, 5},
        _record(1, "timeline"),
        _record(2, "archive"),
        _record(5, "timeline"),  # not hidden in Photos
    )
    assert result.state == "exposed"
    assert (result.hidden, result.exported) == (4, 3)
    assert (result.timeline, result.archived) == (1, 1)


@pytest.mark.parametrize("order", [1, -1])
def test_photo_with_several_files_counts_once_and_the_timeline_wins(order: int) -> None:
    records = [_record(1, "archive"), _record(1, "timeline"), _record(1, "timeline")][::order]
    result = _evaluate({1}, {1}, *records)
    assert (result.state, result.timeline, result.archived) == ("exposed", 1, 0)


@pytest.mark.parametrize("visibility", ["hidden", "locked", "archive"])
def test_other_visibilities_are_not_exposed(visibility: str) -> None:
    result = _evaluate({1}, {1}, _record(1, visibility), _record(1, visibility))
    assert (result.state, result.timeline) == ("ok", 0)
    assert result.archived == (visibility == "archive")


def test_no_hidden_photos_is_ok_only_if_something_matched() -> None:
    assert _evaluate(set(), {5}, _record(5, "timeline")).state == "ok"
    assert _evaluate(set(), {5}).state == "no_match"


def test_no_match_gives_no_immich_counts() -> None:
    result = _evaluate({1}, {1})
    assert (result.state, result.timeline, result.archived) == ("no_match", None, None)
    assert "in_timeline" not in result.to_check(5)


@pytest.mark.parametrize("visibility", [None, "", "new-value", ["timeline"]])
def test_unknown_visibility_of_a_hidden_photo_is_never_ok(visibility: Any) -> None:
    assert _evaluate({1}, {1}, _record(1, visibility)).state == "unknown_visibility"
    assert _evaluate({1}, {1, 5}, _record(1, "archive"), _record(5, visibility)).state == "ok"
    known = _evaluate({1}, {1}, _record(1, visibility), _record(1, "timeline"))
    assert known.state == "exposed"


def test_hints_fit_the_mcp_text_limit() -> None:
    assert all(0 < len(hint) <= 240 for hint in HINTS.values())


# --------------------------------------------------------------------------- doctor


@pytest.mark.parametrize("version", SHAPES)
def test_exposed_with_counts_and_one_scan(
    version: tuple[int, int, int], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _setup(tmp_path)
    then = time.time() - 3600
    os.utime(state_dir / SNAPSHOT_FILE, (then, then))
    server = _immich(
        _asset(1),
        _asset(1, "hidden", ".mov"),
        _asset(2, "archive"),
        _asset(5),
        {"id": "other", "originalPath": "/elsewhere/a.heic", "visibility": "timeline"},
        version=version,
    )
    check, printed = _doctor(config, server, capsys)
    assert check["state"] == "exposed"
    assert check["hint"] == HINTS["exposed"]
    assert [check[key] for key in COUNTS] == [4, 3, 1, 1]
    assert 3600 <= check["snapshot_age_seconds"] < 3700
    assert len(_searches(server)) == 1
    assert KEY not in printed
    assert _uuid(1) not in printed


@pytest.mark.parametrize("version", SHAPES)
def test_a_later_page_counts_too(
    version: tuple[int, int, int], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    settings = json.loads(config.read_text(encoding="utf-8"))
    settings["immich"]["page_size"] = 2
    config.write_text(json.dumps(settings), encoding="utf-8")
    server = _immich(_asset(5), _asset(2, "archive"), _asset(1), version=version)
    check, _ = _doctor(config, server, capsys)
    assert (check["state"], check["in_timeline"]) == ("exposed", 1)
    assert len(_searches(server)) == 2


def test_ok_when_no_hidden_photo_is_in_the_timeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    check, _ = _doctor(config, _immich(_asset(2, "archive"), _asset(5)), capsys)
    assert [check[key] for key in ("state", *COUNTS)] == ["ok", 4, 3, 0, 1]


def test_no_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _setup(tmp_path)
    other = {"id": "a", "originalPath": "/other/a.heic", "visibility": "timeline"}
    for server in (_immich(), _immich(other)):
        check, _ = _doctor(config, server, capsys)
        assert (check["state"], check["hint"]) == ("no_match", HINTS["no_match"])


@pytest.mark.parametrize(
    ("content", "state"),
    [
        (None, "no_snapshot"),
        ({_uuid(1): {"albums": []}}, "snapshot_outdated"),
        ({_uuid(1): {"user_albums": []}}, "snapshot_outdated"),
        ([1], "snapshot_unreadable"),
        ("{", "snapshot_unreadable"),
    ],
)
def test_unusable_snapshot_sends_no_search(
    content: Any, state: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _setup(tmp_path)
    snapshot = state_dir / SNAPSHOT_FILE
    if content is None:
        snapshot.unlink()
    else:
        text = content if isinstance(content, str) else json.dumps(content)
        snapshot.write_text(text, encoding="utf-8")
    server = _immich(_asset(5))
    check, _ = _doctor(config, server, capsys)
    assert check == {"state": state, "hint": HINTS[state]}
    assert _searches(server) == []


def test_symlinked_snapshot_is_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _setup(tmp_path)
    (state_dir / SNAPSHOT_FILE).rename(tmp_path / "real.json")
    (state_dir / SNAPSHOT_FILE).symlink_to(tmp_path / "real.json")
    check, _ = _doctor(config, _immich(_asset(5)), capsys)
    assert check["state"] == "snapshot_unreadable"


def test_missing_and_damaged_export_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, state_dir = _setup(tmp_path)
    server = _immich(_asset(5))
    (state_dir / "export.db").write_bytes(b"not a database" * 100)
    damaged, _ = _doctor(config, server, capsys)
    (state_dir / "export.db").unlink()
    missing, _ = _doctor(config, server, capsys)
    assert [damaged["state"], missing["state"]] == ["export_db_unreadable", "no_export_db"]
    assert damaged["hint"] and missing["hint"]
    assert _searches(server) == []


def test_no_key_and_unusable_key_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _setup(tmp_path)
    server = _immich(_asset(5))
    secrets = tmp_path.resolve() / "config.env"
    secrets.chmod(0o640)
    unusable, _ = _doctor(config, server, capsys)
    secrets.unlink()
    missing, _ = _doctor(config, server, capsys)
    assert unusable == missing == {"state": "no_key", "hint": HINTS["no_key"]}
    assert server.sent == [VERSION_REQUEST] * 2  # one per run, from `immich_api`


def test_other_modes_are_not_applicable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _setup(tmp_path, mode="jsonl_queue")
    server = _immich(_asset(1))
    check, _ = _doctor(config, server, capsys)
    assert check["state"] == "not_applicable"
    assert "jsonl_queue" in check["hint"]
    assert server.requests == []


@pytest.mark.parametrize(
    ("answer", "state", "hint"),
    [
        (httpx.Response(401), "rejected", "HTTP 401"),
        (httpx.Response(403), "not_permitted", "asset.read"),
        (httpx.Response(500), "error", "HTTP 500"),
        (httpx.Response(200, text="<html>"), "error", "immich.url"),
        (httpx.Response(200, json={"assets": {"items": [5]}}), "error", "immich.url"),
        (httpx.ConnectError(f"refused {KEY}"), "unreachable", "immich.url"),
        (httpx.LocalProtocolError(f"Illegal header value {KEY}"), "error", "API key"),
        (httpx.InvalidURL("bad"), "error", "API key"),
    ],
)
def test_failed_search(
    answer: httpx.Response | Exception,
    state: str,
    hint: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, _ = _setup(tmp_path)
    check, printed = _doctor(config, _search_answer(answer), capsys)
    assert set(check) == {"state", "hint"}
    assert check["state"] == state
    assert hint in check["hint"]
    assert KEY not in printed


def test_failure_after_the_first_page_is_not_ok(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    first = {"items": [_asset(5)], "nextCursor": 7}
    check, _ = _doctor(config, _search_answer(httpx.Response(200, json={"assets": first})), capsys)
    assert check["state"] == "error"


@pytest.mark.parametrize("answer", [[], {"assets": []}, {"assets": {"items": None}}])
def test_malformed_later_page_is_not_ok(
    answer: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bridge reads such an answer as an empty last page; here that would hide photos."""
    config, _ = _setup(tmp_path)
    first = {"assets": {"items": [_asset(5)], "nextCursor": "abc"}}
    working = _immich()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/search/metadata":
            return working._handler(request)
        later = "cursor" in json.loads(request.content)
        return httpx.Response(200, json=answer if later else first)

    server = _Server(handler)
    check, _ = _doctor(config, server, capsys)
    assert check["state"] == "error"
    assert len(_searches(server)) == 2


def test_account_permission_is_not_needed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    working = _immich(_asset(1))

    def handler(request: httpx.Request) -> httpx.Response:
        denied = request.url.path == "/api/users/me"
        return httpx.Response(403) if denied else working._handler(request)

    check, _ = _doctor(config, _Server(handler), capsys)
    assert check["state"] == "exposed"


# --------------------------------------------------------------------------- side effects


def _contents(folder: Path) -> dict[str, tuple[int, bytes]]:
    files = (path for path in folder.rglob("*") if path.is_file())
    return {str(p.relative_to(folder)): (p.stat().st_mtime_ns, p.read_bytes()) for p in files}


def test_state_dir_and_snapshot_time_stay_unchanged(tmp_path: Path) -> None:
    config, state_dir = _setup(tmp_path)
    before = _contents(state_dir)
    server = _immich(_asset(1))
    with server.patched():
        report = run_doctor(load_config(config), probe_immich=True)
    assert report["checks"]["hidden_exposure"]["state"] == "exposed"
    assert _contents(state_dir) == before
    assert {(r.method, r.url.path) for r in server.requests} == {
        ("GET", "/api/users/me"),
        ("GET", "/api/server/version"),
        ("POST", "/api/search/metadata"),
    }


@pytest.mark.parametrize("asset", [_asset(1), _asset(5)])
def test_redact_shows_only_state_and_hint(
    asset: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    plain, _ = _doctor(config, _immich(asset), capsys)
    check, _ = _doctor(config, _immich(asset), capsys, "--redact")
    assert check == {"state": plain["state"], "hint": plain["hint"]}


def test_absent_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _setup(tmp_path)
    monkeypatch.setattr(mcp_server, "load_config", lambda: load_config(config))
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with patch.object(httpx.Client, "send") as send:
        assert main(["--config", str(config), "doctor"]) == 0
        reports = [json.loads(capsys.readouterr().out), mcp_server.get_doctor_report()]
    send.assert_not_called()
    assert all("hidden_exposure" not in report["checks"] for report in reports)


def test_exposed_changes_no_health_layer(tmp_path: Path) -> None:
    config = load_config(_setup(tmp_path)[0])
    with _immich(_asset(1)).patched():
        probed = run_doctor(config, probe_immich=True)
    plain = run_doctor(config)
    assert probed["checks"]["hidden_exposure"]["state"] == "exposed"
    assert probed["overall"] == plain["overall"]
    states = [[(row["layer"], row["status"]) for row in r["layers"]] for r in (probed, plain)]
    assert states[0] == states[1]


def test_only_exposed_and_ok_are_benign() -> None:
    assert not _has_error_check({"hidden_exposure": {"state": "exposed"}})
    assert _has_error_check({"hidden_exposure": {"state": "unreachable"}})


def test_exposed_still_saves_the_first_identity_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _setup(tmp_path)
    python = str(tmp_path / "python3")
    identity = InterpreterIdentity(python, "3.11.9", python, "ab" * 20, "identifier python", "T1")
    capture = IdentityCapture(CaptureStatus.AVAILABLE, identity, "")
    with patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture):
        check, _ = _doctor(config, _immich(_asset(1)), capsys)
    assert check["state"] == "exposed"
    assert (state_dir / BASELINE_FILE).is_file()


# --------------------------------------------------------------------------- sandbox


def test_sandbox_report_uses_the_same_function(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("cloudalbumsync.sandbox.evaluate_exposure", wraps=evaluate_exposure) as function:
        report = sandbox_health_report(1_700_000_000.0)
    function.assert_called_once()
    check = report.checks["hidden_exposure"]
    assert check["state"] == "exposed"
    assert [check[key] for key in COUNTS] == [4, 3, 1, 1]
    assert report.overall == "ok"
    monkeypatch.setenv("CLOUDALBUMSYNC_SANDBOX", "1")
    assert mcp_server.get_doctor_report()["checks"]["hidden_exposure"] == check
