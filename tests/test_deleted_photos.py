"""`deleted_exposure` in `cas doctor --probe-immich`: deleted photos that Immich shows (#238)."""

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
from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.archive_manifest import (
    MANIFEST_NAME,
    ArchiveManifest,
    ManifestAsset,
    write_manifest,
)
from cloudalbumsync.cli import _has_error_check, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.deleted_photos import HINTS, evaluate_deleted
from cloudalbumsync.exceptions import CanaryFailedError
from cloudalbumsync.health import run_doctor
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE
from cloudalbumsync.sandbox import sandbox_health_report
from cloudalbumsync.tcc_identity import (
    BASELINE_FILE,
    CaptureStatus,
    IdentityCapture,
    InterpreterIdentity,
)
from tests.test_hidden_photos import (
    _asset,
    _contents,
    _immich,
    _name,
    _record,
    _search_answer,
    _searches,
    _setup,
    _uuid,
)
from tests.test_immich_account import KEY, VERSION_REQUEST, _Server

LIBRARY = "aaaaaaaa-2222-4222-8222-222222222222"
OTHER_LIBRARY = "bbbbbbbb-2222-4222-8222-222222222222"
COUNTS = ("deleted_photos", "in_export_db", "in_timeline", "archived")
BOTH = ("hidden_exposure", "deleted_exposure")
SCHEMA_CHECK = "cloudalbumsync.health.verify_photos_library_schema"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No host key stores or retry waits; the library UUID differs in case from the manifest."""
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setattr(credentials, "_read_macos_keychain", lambda *_a, **_k: None)
    monkeypatch.setattr(credentials, "_read_keyring", lambda *_a: None)
    meta = {"asset_count": 3, "library_uuid": LIBRARY.upper()}
    with (
        patch("cloudalbumsync.immich.time.sleep"),
        patch("cloudalbumsync.health.check_osxphotos_cli", return_value="0.70.0"),
        patch(SCHEMA_CHECK, return_value=meta),
    ):
        yield


def _write_manifest(
    state_dir: Path, in_library: dict[int, bool], *, library: str = LIBRARY
) -> None:
    assets = tuple(
        ManifestAsset(_uuid(number), (_name(number),), 1.0, "sig", None, present)
        for number, present in in_library.items()
    )
    with PinnedDir(state_dir) as pinned:
        write_manifest(pinned, ArchiveManifest(library, 1_700_000_000.0, assets))


def _prepare(tmp_path: Path, **config: Any) -> tuple[Path, Path]:
    """Photos 11 to 13 are gone; 14 was restored after the manifest; 1 is hidden, 5 visible."""
    config_path, state_dir = _setup(
        tmp_path, hidden=(1,), visible=(5, 14), exported=(1, 5, 11, 12, 13, 14), **config
    )
    _write_manifest(state_dir, {1: True, 5: True, 11: False, 12: False, 13: False, 14: False})
    return config_path, state_dir


def _checks(
    config: Path, server: _Server, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[dict[str, Any], str]:
    with server.patched():
        assert main(["--config", str(config), "doctor", "--probe-immich", *flags]) == 0
    out, err = capsys.readouterr()
    checks: dict[str, Any] = json.loads(out)["checks"]
    return checks, out + err


def _doctor(
    config: Path, server: _Server, capsys: pytest.CaptureFixture[str], *flags: str
) -> dict[str, Any]:
    check: dict[str, Any] = _checks(config, server, capsys, *flags)[0]["deleted_exposure"]
    return check


# --------------------------------------------------------------------------- pure function


def _evaluate(gone: set[int], exported: set[int], *records: dict[str, Any]) -> Any:
    return evaluate_deleted({_uuid(n) for n in gone}, {_uuid(n) for n in exported}, records)


def test_counts_only_gone_photos() -> None:
    result = _evaluate(
        {1, 2, 3}, {1, 2, 3, 5}, _record(1, "timeline"), _record(2, "archive"), _record(5, "x")
    )
    assert result.state == "exposed"
    assert (result.deleted, result.exported, result.timeline, result.archived) == (3, 3, 1, 1)


@pytest.mark.parametrize("order", [1, -1])
def test_photo_with_several_files_counts_once_and_the_timeline_wins(order: int) -> None:
    records = [_record(1, "archive"), _record(1, "timeline"), _record(1, "timeline")][::order]
    result = _evaluate({1}, {1}, *records)
    assert (result.state, result.timeline, result.archived) == ("exposed", 1, 0)


@pytest.mark.parametrize("visibility", ["hidden", "locked", "archive"])
def test_other_visibilities_are_not_exposed(visibility: str) -> None:
    result = _evaluate({1}, {1}, _record(1, visibility))
    assert (result.state, result.timeline) == ("ok", 0)
    assert result.archived == (visibility == "archive")


def test_nothing_gone_is_ok_only_if_something_matched() -> None:
    assert _evaluate(set(), {5}, _record(5, "timeline")).state == "ok"
    result = _evaluate(set(), {5})
    assert (result.state, result.timeline, result.archived) == ("no_match", None, None)
    assert "in_timeline" not in result.to_check(5)


@pytest.mark.parametrize("visibility", [None, "", "new-value", ["timeline"]])
def test_unknown_visibility_of_a_gone_photo_is_never_ok(visibility: Any) -> None:
    assert _evaluate({1}, {1}, _record(1, visibility)).state == "unknown_visibility"
    assert _evaluate({1}, {1, 5}, _record(1, "archive"), _record(5, visibility)).state == "ok"
    known = _evaluate({1}, {1}, _record(1, visibility), _record(1, "timeline"))
    assert known.state == "exposed"


def test_gone_photo_missing_from_export_db_is_never_ok() -> None:
    assert _evaluate({1, 2}, {1, 5}, _record(5, "timeline")).state == "export_db_incomplete"
    assert _evaluate({1, 2}, {1}, _record(1, "timeline")).state == "exposed"


def test_exported_gone_photo_without_an_immich_asset_is_never_ok() -> None:
    result = _evaluate({1, 2}, {1, 2}, _record(1, "archive"))
    assert (result.state, result.exported, result.timeline, result.archived) == (
        "not_in_immich",
        2,
        0,
        1,
    )
    assert _evaluate({1}, {1, 5}, _record(5, "timeline")).state == "not_in_immich"


@pytest.mark.parametrize(
    ("exported", "visibility", "state"),
    [
        ({1, 2}, "timeline", "exposed"),
        ({1, 2}, None, "unknown_visibility"),
        ({1, 2}, "archive", "export_db_incomplete"),
        ({1, 2, 3}, "archive", "not_in_immich"),
    ],
)
def test_state_order_when_photo_2_is_not_in_immich(
    exported: set[int], visibility: str | None, state: str
) -> None:
    assert _evaluate({1, 2, 3}, exported, _record(1, visibility)).state == state


def test_hints_fit_the_mcp_text_limit() -> None:
    assert all(0 < len(hint) < 240 for hint in HINTS.values())
    assert "`cas` keeps deleted photos on the NAS on purpose" in HINTS["exposed"]
    assert "changed nothing" in HINTS["exposed"]


# --------------------------------------------------------------------------- doctor


def test_exposed_with_counts_and_one_scan_for_both_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    then = time.time() - 3600
    os.utime(state_dir / SNAPSHOT_FILE, (then, then))
    server = _immich(
        _asset(1),
        _asset(5),
        _asset(11),
        _asset(11, "hidden", ".mov"),
        _asset(12, "archive"),
        _asset(14),  # in the snapshot again, so not gone
    )
    checks, printed = _checks(config, server, capsys)
    check = checks["deleted_exposure"]
    assert (check["state"], check["hint"]) == ("exposed", HINTS["exposed"])
    assert [check[key] for key in COUNTS] == [3, 3, 1, 1]
    assert 3600 <= check["snapshot_age_seconds"] < 3700
    assert checks["hidden_exposure"]["state"] == "exposed"
    assert checks["hidden_exposure"]["in_timeline"] == 1
    assert len(_searches(server)) == 1
    assert KEY not in printed
    assert _uuid(11) not in printed


def test_photo_missing_from_the_snapshot_only_is_not_gone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    _write_manifest(state_dir, {5: True, 11: True})
    check = _doctor(config, _immich(_asset(11)), capsys)
    assert [check[key] for key in ("state", *COUNTS)] == ["ok", 0, 0, 0, 0]


def test_ok_when_no_gone_photo_is_in_the_timeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _prepare(tmp_path)
    archived = [_asset(number, "archive") for number in (11, 12, 13)]
    check = _doctor(config, _immich(_asset(5), *archived), capsys)
    assert [check[key] for key in ("state", *COUNTS)] == ["ok", 3, 3, 0, 3]


def test_not_in_immich_when_some_gone_photos_have_no_asset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _prepare(tmp_path)
    check = _doctor(config, _immich(_asset(5), _asset(12, "archive")), capsys)
    assert [check[key] for key in ("state", *COUNTS)] == ["not_in_immich", 3, 3, 0, 1]
    assert check["hint"] == HINTS["not_in_immich"]


def test_no_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _prepare(tmp_path)
    check = _doctor(config, _immich(), capsys)
    assert (check["state"], check["hint"]) == ("no_match", HINTS["no_match"])


@pytest.mark.parametrize(
    ("content", "state"),
    [
        (None, "no_manifest"),
        ("{", "manifest_unreadable"),
        ('{"schema_version": 999}', "manifest_unsupported"),
    ],
)
def test_unusable_manifest_leaves_the_hidden_check_alone(
    content: str | None, state: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    manifest = state_dir / MANIFEST_NAME
    manifest.unlink()
    if content is not None:
        manifest.write_text(content, encoding="utf-8")
    server = _immich(_asset(1), _asset(11))
    checks, _ = _checks(config, server, capsys)
    assert checks["deleted_exposure"] == {"state": state, "hint": HINTS[state]}
    assert checks["hidden_exposure"]["state"] == "exposed"
    assert len(_searches(server)) == 1


def test_symlinked_manifest_is_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    (state_dir / MANIFEST_NAME).rename(tmp_path / "real.json")
    (state_dir / MANIFEST_NAME).symlink_to(tmp_path / "real.json")
    assert _doctor(config, _immich(_asset(5)), capsys)["state"] == "manifest_unreadable"


def test_manifest_of_another_library(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, state_dir = _prepare(tmp_path)
    _write_manifest(state_dir, {11: False}, library=OTHER_LIBRARY)
    check = _doctor(config, _immich(_asset(11)), capsys)
    assert check == {"state": "other_library", "hint": HINTS["other_library"]}


@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": CanaryFailedError("no access")},
        {"return_value": {"asset_count": 3, "library_uuid": None}},
    ],
)
def test_unknown_library(
    answer: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _prepare(tmp_path)
    with patch(SCHEMA_CHECK, **answer):
        check = _doctor(config, _immich(_asset(11)), capsys)
    assert check == {"state": "library_unknown", "hint": HINTS["library_unknown"]}


@pytest.mark.parametrize(
    ("content", "state"),
    [
        (None, "no_snapshot"),
        ("{}", "snapshot_empty"),
        ("{", "snapshot_unreadable"),
        ("[1]", "snapshot_unreadable"),
        (json.dumps({_uuid(5): None}), "snapshot_unreadable"),
    ],
)
def test_unusable_snapshot(
    content: str | None, state: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    snapshot = state_dir / SNAPSHOT_FILE
    snapshot.unlink()
    if content is not None:
        snapshot.write_text(content, encoding="utf-8")
    check = _doctor(config, _immich(_asset(11)), capsys)
    assert check == {"state": state, "hint": HINTS[state]}


def test_outdated_snapshot_stops_only_the_hidden_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    (state_dir / SNAPSHOT_FILE).write_text(json.dumps({_uuid(5): {"albums": []}}), "utf-8")
    server = _immich(_asset(5), _asset(11))
    checks, _ = _checks(config, server, capsys)
    assert [checks[name]["state"] for name in BOTH] == ["snapshot_outdated", "exposed"]
    assert len(_searches(server)) == 1


def test_no_search_if_both_checks_lack_local_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    (state_dir / SNAPSHOT_FILE).unlink()
    server = _immich(_asset(11))
    checks, _ = _checks(config, server, capsys)
    assert [checks[name]["state"] for name in BOTH] == ["no_snapshot", "no_snapshot"]
    assert _searches(server) == []


def test_missing_damaged_and_incomplete_export_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    export_db = state_dir / "export.db"
    server = _immich(_asset(5), _asset(11))
    conn = sqlite3.connect(export_db)
    conn.execute("DELETE FROM export_data WHERE uuid = ?", (_uuid(11),))
    conn.commit()
    conn.close()
    incomplete = _doctor(config, server, capsys)
    assert [incomplete[key] for key in ("state", *COUNTS)] == ["export_db_incomplete", 3, 2, 0, 0]
    export_db.write_bytes(b"not a database" * 100)
    damaged = _doctor(config, server, capsys)
    export_db.unlink()
    missing = _doctor(config, server, capsys)
    assert damaged == {"state": "export_db_unreadable", "hint": HINTS["export_db_unreadable"]}
    assert missing == {"state": "no_export_db", "hint": HINTS["no_export_db"]}


def test_no_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _prepare(tmp_path)
    (tmp_path.resolve() / "config.env").unlink()
    server = _immich(_asset(11))
    assert _doctor(config, server, capsys) == {"state": "no_key", "hint": HINTS["no_key"]}
    assert server.sent == [VERSION_REQUEST]  # from `immich_api`


def test_other_modes_are_not_applicable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config, _ = _prepare(tmp_path, mode="jsonl_queue")
    server = _immich(_asset(11))
    assert _doctor(config, server, capsys)["state"] == "not_applicable"
    assert server.requests == []


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (httpx.Response(401), "rejected"),
        (httpx.Response(403), "not_permitted"),
        (httpx.Response(500), "error"),
        (httpx.ConnectError(f"refused {KEY}"), "unreachable"),
        (httpx.InvalidURL("bad"), "error"),
        # The first page works, the second one does not.
        (
            httpx.Response(200, json={"assets": {"items": [_asset(5)], "nextCursor": 7}}),
            "error",
        ),
    ],
)
def test_failed_search_gives_both_checks_the_same_state(
    answer: httpx.Response | Exception,
    state: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config, _ = _prepare(tmp_path)
    checks, printed = _checks(config, _search_answer(answer), capsys)
    assert set(checks["deleted_exposure"]) == {"state", "hint"}
    assert checks["deleted_exposure"]["state"] == state
    assert checks["deleted_exposure"] == checks["hidden_exposure"]
    assert KEY not in printed


# --------------------------------------------------------------------------- side effects


def test_state_dir_stays_unchanged_and_only_reads_are_sent(tmp_path: Path) -> None:
    config, state_dir = _prepare(tmp_path)
    before = _contents(state_dir)
    server = _immich(_asset(11))
    with server.patched():
        report = run_doctor(load_config(config), probe_immich=True)
    assert report["checks"]["deleted_exposure"]["state"] == "exposed"
    assert _contents(state_dir) == before
    assert {(r.method, r.url.path) for r in server.requests} == {
        ("GET", "/api/users/me"),
        ("GET", "/api/server/version"),
        ("POST", "/api/search/metadata"),
    }


@pytest.mark.parametrize("number", [5, 11])
def test_redact_shows_only_state_and_hint(
    number: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _prepare(tmp_path)
    plain = _doctor(config, _immich(_asset(number)), capsys)
    check = _doctor(config, _immich(_asset(number)), capsys, "--redact")
    assert check == {"state": plain["state"], "hint": plain["hint"]}


def test_absent_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, _ = _prepare(tmp_path)
    monkeypatch.setattr(mcp_server, "load_config", lambda: load_config(config))
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with patch.object(httpx.Client, "send") as send:
        assert main(["--config", str(config), "doctor"]) == 0
        reports = [json.loads(capsys.readouterr().out), mcp_server.get_doctor_report()]
    send.assert_not_called()
    assert all("deleted_exposure" not in report["checks"] for report in reports)


def test_exposed_changes_no_health_layer(tmp_path: Path) -> None:
    config = load_config(_prepare(tmp_path)[0])
    with _immich(_asset(11)).patched():
        probed = run_doctor(config, probe_immich=True)
    plain = run_doctor(config)
    assert probed["checks"]["deleted_exposure"]["state"] == "exposed"
    assert probed["overall"] == plain["overall"]
    states = [[(row["layer"], row["status"]) for row in r["layers"]] for r in (probed, plain)]
    assert states[0] == states[1]


def test_exposed_still_saves_the_first_identity_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    python = str(tmp_path / "python3")
    identity = InterpreterIdentity(python, "3.11.9", python, "ab" * 20, "identifier python", "T1")
    capture = IdentityCapture(CaptureStatus.AVAILABLE, identity, "")
    with patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture):
        check = _doctor(config, _immich(_asset(11)), capsys)
    assert check["state"] == "exposed"
    assert (state_dir / BASELINE_FILE).is_file()


def test_not_in_immich_still_saves_the_first_identity_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config, state_dir = _prepare(tmp_path)
    python = str(tmp_path / "python3")
    identity = InterpreterIdentity(python, "3.11.9", python, "ab" * 20, "identifier python", "T1")
    capture = IdentityCapture(CaptureStatus.AVAILABLE, identity, "")
    with patch("cloudalbumsync.tcc_identity.capture_identity", return_value=capture):
        check = _doctor(config, _immich(_asset(5)), capsys)
    assert check["state"] == "not_in_immich"
    assert (state_dir / BASELINE_FILE).is_file()


def test_only_a_missing_manifest_is_as_benign_as_exposed() -> None:
    assert not _has_error_check({"deleted_exposure": {"state": "no_manifest"}})
    assert _has_error_check({"deleted_exposure": {"state": "manifest_unreadable"}})


# --------------------------------------------------------------------------- sandbox


def test_sandbox_report_uses_the_same_function(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("cloudalbumsync.sandbox.evaluate_deleted", wraps=evaluate_deleted) as function:
        report = sandbox_health_report(1_700_000_000.0)
    function.assert_called_once()
    check = report.checks["deleted_exposure"]
    assert check["state"] == "exposed"
    assert [check[key] for key in COUNTS] == [3, 3, 1, 1]
    assert report.overall == "ok"
    monkeypatch.setenv("CLOUDALBUMSYNC_SANDBOX", "1")
    assert mcp_server.get_doctor_report()["checks"]["deleted_exposure"] == check
