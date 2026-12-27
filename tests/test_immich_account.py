"""Opt-in `cas doctor --probe-immich`: which Immich account the configured key belongs to."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync import credentials, mcp_server
from cloudalbumsync.cli import _fetch_bridge_records, _has_error_check, main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY
from cloudalbumsync.exceptions import CloudAlbumSyncError, ImmichApiError
from cloudalbumsync.health import run_doctor
from cloudalbumsync.immich import ImmichClient

BASE_URL = "https://immich.example.invalid"
KEY = "key-of-archive"
NAME = "Archive Owner"
EMAIL = "owner@example.invalid"
USER = {"id": "11111111-2222-4333-8444-555555555555", "name": NAME, "email": EMAIL}

VERSION_REQUEST = ("GET", "/api/server/version")  # `immich_api` sends it, with or without a key

Handler = Callable[[httpx.Request], httpx.Response]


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


def _config(
    root: Path, *, name: str = "config.yaml", key: str | None = KEY, mode: str = "immich_api"
) -> Path:
    """Write a config with its own secrets file; a file under `profiles/` is a named profile."""
    root = root.resolve()
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    secrets = root / f"{path.stem}.env"
    if key is not None:
        secrets.write_text(f"{ENV_API_KEY}={key}\n", encoding="utf-8")
        secrets.chmod(0o600)
    settings = {
        "state_dir": str(root / path.stem / "state"),
        "secrets_file": str(secrets),
        "spool": {"dir": str(root / path.stem / "spool")},
        "nas": {"host": "nas.example.invalid", "user": "sync", "remote_path": "/volume1/photos"},
        "immich": {
            "mode": mode,
            "url": BASE_URL,
            "external_root": "/ext",
            "queue_path": str(root / "queue.jsonl"),
        },
        "photos": {"library_path": str(root / "P.photoslibrary"), "writeback_enabled": True},
    }
    path.write_text(json.dumps(settings), encoding="utf-8")  # JSON is valid YAML
    path.chmod(0o600)
    return path


class _Server:
    """Mock Immich that records every request; `handler` decides the answer."""

    def __init__(self, handler: Handler) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    @property
    def sent(self) -> list[tuple[str, str]]:
        return [(request.method, request.url.path) for request in self.requests]

    def client(self, url: str, key: str, *, timeout_seconds: float = 30.0) -> ImmichClient:
        transport = httpx.MockTransport(self._handle)
        return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

    def patched(self) -> Any:
        return patch("cloudalbumsync.health.ImmichClient", side_effect=self.client)


def _answer(status: int, body: Any = None) -> _Server:
    return _Server(lambda _request: httpx.Response(status, json=body))


def _raise(exc: Exception) -> _Server:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return _Server(handler)


def _doctor(
    config: Path, server: _Server, capsys: pytest.CaptureFixture[str], *flags: str
) -> tuple[dict[str, Any], str]:
    """Run `cas doctor --probe-immich`; return the check and everything that was printed."""
    with server.patched():
        assert main(["--config", str(config), "doctor", "--probe-immich", *flags]) == 0
    out, err = capsys.readouterr()
    check: dict[str, Any] = json.loads(out)["checks"]["immich_account"]
    return check, out + err


# --------------------------------------------------------------------------- states (AC 1, 2)


def test_valid_key_shows_the_account(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server = _answer(200, USER)
    check, printed = _doctor(_config(tmp_path), server, capsys)
    assert (check["state"], check["name"], check["email"]) == ("ok", NAME, EMAIL)
    assert check["hint"]
    assert server.sent == [("GET", "/api/users/me"), VERSION_REQUEST]
    assert server.requests[0].headers["x-api-key"] == KEY
    assert KEY not in printed


@pytest.mark.parametrize(
    ("server", "state", "hint"),
    [
        (_answer(401), "rejected", "HTTP 401"),
        (_answer(403), "not_permitted", "user.read"),
        (_answer(404), "error", "HTTP 404"),
        (_answer(500), "error", "HTTP 500"),
        (_Server(lambda _r: httpx.Response(429, headers={"Retry-After": "60"})), "error", "429"),
        (_Server(lambda _r: httpx.Response(200, text="<html>")), "error", "immich.url"),
        (_Server(lambda _r: httpx.Response(302)), "error", "immich.url"),
        (_answer(200, []), "error", "immich.url"),
        (_answer(200, {**USER, "email": None}), "error", "immich.url"),
        (_answer(200, {**USER, "id": ""}), "error", "immich.url"),
        (_answer(200, {**USER, "id": None}), "error", "immich.url"),
        (_answer(200, {k: v for k, v in USER.items() if k != "name"}), "error", "immich.url"),
        (_answer(200, {**USER, "name": 7}), "error", "immich.url"),
        (_answer(200, {**USER, "name": False}), "error", "immich.url"),
        (_raise(httpx.ConnectError("refused")), "unreachable", "immich.url"),
        (_raise(httpx.ReadTimeout("slow")), "unreachable", "immich.url"),
        (_raise(httpx.LocalProtocolError(f"Illegal header value {KEY}")), "error", "API key"),
        (_raise(httpx.InvalidURL("bad")), "error", "API key"),
    ],
)
def test_failure_states(
    server: _Server, state: str, hint: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check, printed = _doctor(_config(tmp_path), server, capsys)
    assert set(check) == {"state", "hint"}
    assert check["state"] == state
    assert hint in check["hint"]
    assert KEY not in printed


@pytest.mark.parametrize("flags", [(), ("--redact",)])
def test_null_name_is_an_empty_name(
    flags: tuple[str, ...], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Immich v5 returns null where older versions return an empty string."""
    config = _config(tmp_path)
    empty, _ = _doctor(config, _answer(200, {**USER, "name": ""}), capsys, *flags)
    check, printed = _doctor(config, _answer(200, {**USER, "name": None}), capsys, *flags)
    assert check["state"] == "ok"
    assert check == empty
    if flags:
        assert set(check) == {"state", "hint", "fingerprint"}
        assert EMAIL not in printed
    else:
        assert (check["name"], check["email"]) == ("", EMAIL)


def test_key_that_cannot_be_a_header(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server = _answer(200, USER)
    check, printed = _doctor(_config(tmp_path, key="ключ-value"), server, capsys)
    assert check["state"] == "error"
    assert "-value" not in printed
    assert server.sent == [VERSION_REQUEST]


def test_no_key(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server = _answer(200, USER)
    check, _ = _doctor(_config(tmp_path, key=None), server, capsys)
    assert check["state"] == "no_key"
    assert check["hint"]
    assert server.sent == [VERSION_REQUEST]


def test_unusable_secrets_file_is_no_key_with_the_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    (tmp_path.resolve() / "config.env").chmod(0o640)
    server = _answer(200, USER)
    check, printed = _doctor(config, server, capsys)
    assert check["state"] == "no_key"
    assert "config.env" in check["hint"]
    assert KEY not in printed
    assert server.sent == [VERSION_REQUEST]


def test_other_modes_are_not_applicable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    server = _answer(200, USER)
    check, _ = _doctor(_config(tmp_path, mode="jsonl_queue"), server, capsys)
    assert check["state"] == "not_applicable"
    assert "jsonl_queue" in check["hint"]
    assert server.requests == []
    assert not _has_error_check({"immich_account": check})  # must not block the TCC baseline
    assert _has_error_check({"immich_account": {"state": "rejected"}})


def test_api_error_exposes_the_status() -> None:
    with _answer(403).client(BASE_URL, KEY) as client, pytest.raises(ImmichApiError) as denied:
        client.get_current_user()
    assert denied.value.status_code == 403
    refused = _raise(httpx.ConnectError("refused"))
    with refused.client(BASE_URL, KEY) as client, pytest.raises(ImmichApiError) as failed:
        client.get_current_user()
    assert failed.value.status_code is None


# --------------------------------------------------------------------------- profiles (AC 3)


def test_profile_uses_its_own_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(ENV_API_KEY, "key-of-default")
    monkeypatch.setattr("cloudalbumsync.profiles.PROFILES_DIR", tmp_path.resolve() / "profiles")
    _config(tmp_path, name="profiles/archive.yaml")
    server = _answer(200, USER)
    with server.patched():
        assert main(["--profile", "archive", "doctor", "--probe-immich"]) == 0
    assert json.loads(capsys.readouterr().out)["checks"]["immich_account"]["state"] == "ok"
    assert server.requests[0].headers["x-api-key"] == KEY


def test_profile_never_falls_back_to_the_environment_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The check and the bridge refuse the same key for the same reason."""
    monkeypatch.setenv(ENV_API_KEY, "key-of-default")
    monkeypatch.setattr("cloudalbumsync.profiles.PROFILES_DIR", tmp_path.resolve() / "profiles")
    config = _config(tmp_path, name="profiles/archive.yaml", key=None)
    server = _answer(200, USER)
    check, printed = _doctor(config, server, capsys)
    assert check["state"] == "no_key"
    with pytest.raises(CloudAlbumSyncError) as bridge:
        _fetch_bridge_records(load_config(config))
    assert str(bridge.value) in check["hint"]
    assert "key-of-default" not in printed
    assert server.sent == [VERSION_REQUEST]


# --------------------------------------------------------------------------- opt-in (AC 4)


def test_no_request_without_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(mcp_server, "load_config", lambda: load_config(config))
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    with (
        patch("cloudalbumsync.health.ImmichClient") as client,
        patch.object(httpx.Client, "send") as send,
    ):
        assert main(["--config", str(config), "doctor"]) == 0
        reports = [json.loads(capsys.readouterr().out), mcp_server.get_doctor_report()]
    client.assert_not_called()
    send.assert_not_called()
    assert all("immich_account" not in report["checks"] for report in reports)


# --------------------------------------------------------------------------- output (AC 5)


def test_redact_leaves_out_name_and_email(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    plain, _ = _doctor(config, _answer(200, USER), capsys)
    check, printed = _doctor(config, _answer(200, USER), capsys, "--redact")
    assert set(check) == {"state", "hint", "fingerprint"}
    assert check["state"] == "ok"
    assert check["fingerprint"] == plain["fingerprint"]
    for private in (NAME, EMAIL, USER["id"], KEY):
        assert private not in printed


def test_fingerprint_tells_accounts_apart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    other = {**USER, "id": "99999999-2222-4333-8444-555555555555"}
    prints = {
        _doctor(config, _answer(200, user), capsys)[0]["fingerprint"] for user in (USER, other)
    }
    assert len(prints) == 2


def test_server_text_is_cleaned(tmp_path: Path) -> None:
    """Escapes are stripped, and a key sent back by the server (even split by one) is hidden."""
    hostile = {
        **USER,
        "id": "\ud800",
        "name": f"\x1b[31mArchive\x07 {KEY[:4]}\x1b[0m{KEY[4:]}",
        "email": KEY,
    }
    # Sent as escaped JSON, the only way a lone surrogate can arrive.
    server = _Server(lambda _request: httpx.Response(200, content=json.dumps(hostile)))
    with server.patched():
        report = run_doctor(load_config(_config(tmp_path)), probe_immich=True)
    check = report["checks"]["immich_account"]
    assert check["name"] == "Archive <REDACTED>"
    assert check["email"] == "<REDACTED>"
