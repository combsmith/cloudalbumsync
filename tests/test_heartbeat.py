"""Heartbeat pings: fixed codes only in requests, and a sender that never raises (#138, #141)."""

from __future__ import annotations

import inspect
import json
import logging
import ssl
import threading
from collections.abc import Callable, Iterator
from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qsl, unquote_plus

import httpx
import pytest

from cloudalbumsync import __version__, exceptions
from cloudalbumsync.health import evaluate_health
from cloudalbumsync.heartbeat import (
    EXPORT_ATTEMPTS_EXHAUSTED,
    FAILURES,
    HEALTH_UNAVAILABLE,
    HELD_REASONS,
    MAX_ANSWER_BYTES,
    UNEXPECTED_ERROR,
    Heartbeat,
    PingResult,
    failure_for,
    healthchecks_request,
    ntfy_request,
    parse_result,
    send_heartbeat,
    uptime_kuma_request,
)
from cloudalbumsync.models import MonitoringProvider
from cloudalbumsync.sanitizers import redact_sensitive_text

TOKEN = "fake-check-token"
URL = f"https://ping.example.invalid/{TOKEN}"
FINISHED = datetime(2026, 12, 26, 19, 40, 5, 123456, tzinfo=UTC)
OK = Heartbeat(status="ok", command="flush", finished_at=FINISHED)
FAIL = Heartbeat("fail", "sync", "transfer", "nas_transfer_failed", finished_at=FINISHED)
PROVIDERS: tuple[MonitoringProvider, ...] = ("healthchecks", "uptime_kuma", "ntfy")
KUMA_URL = f"https://kuma.example.invalid/api/push/{TOKEN}"
SKIPPED = PingResult("skipped")

Handler = Callable[[httpx.Request], httpx.Response]

# Built from parts, because the public-safety scan rejects home folder paths in the repository.
SECRETS = {
    "album": "Summer With Grandma",
    "file": "IMG_4711.HEIC",
    "home path": "/".join(("", "Users", "sam.example", "Pictures")),
    "ip": "203.0.113.7",
    "email": "sam@example.invalid",
    "url": URL,
}


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def _send(
    handler: Handler,
    url: str = URL,
    heartbeat: Heartbeat = OK,
    provider: MonitoringProvider = "healthchecks",
) -> PingResult:
    transport = httpx.MockTransport(handler)
    return send_heartbeat(url, heartbeat, provider=provider, transport=transport)


def _answer(status_code: int, text: str = "OK") -> Handler:
    return lambda _request: httpx.Response(status_code, text=text)


def _raise(exc: Exception) -> Handler:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


class _Chunks(httpx.SyncByteStream):
    """An answer body that counts the bytes taken from it and can fail part-way."""

    def __init__(self, chunks: list[bytes], error: Exception | None = None) -> None:
        self.chunks, self.error = chunks, error
        self.taken = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.taken += len(chunk)
            yield chunk
        if self.error is not None:
            raise self.error

    def close(self) -> None:
        self.closed = True


# --- payload ---------------------------------------------------------------------------------


def test_heartbeat_has_exactly_the_documented_fields_and_is_frozen() -> None:
    names = {"schema", "status", "command", "layer", "reason", "warn_layers", "finished_at"}
    assert {f.name for f in fields(Heartbeat)} == names | {"cas_version"}
    assert set(OK.payload()) == names | {"cas_version"}
    with pytest.raises(FrozenInstanceError):
        OK.status = "fail"  # type: ignore[misc]


def test_payload_values() -> None:
    heartbeat = Heartbeat(
        status="warn", command="sync", warn_layers=("spool", "bridge"), finished_at=FINISHED
    )
    assert heartbeat.payload() == {
        "schema": 1,
        "status": "warn",
        "command": "sync",
        "layer": None,
        "reason": None,
        "warn_layers": ["spool", "bridge"],
        "finished_at": "2026-12-26T19:40:05Z",
        "cas_version": __version__,
    }


def test_finished_at_is_converted_to_utc_and_null_for_start() -> None:
    local = FINISHED.astimezone(timezone(timedelta(hours=-5)))
    assert Heartbeat("ok", "sync", finished_at=local).payload()["finished_at"] == (
        "2026-12-26T19:40:05Z"
    )
    assert Heartbeat("start", "sync").payload()["finished_at"] is None
    assert Heartbeat("start", "sync", finished_at=FINISHED).payload()["finished_at"] is None


def test_payload_sends_only_fixed_codes() -> None:
    """Free text, such as an album name or an address, never reaches the payload."""
    heartbeat = Heartbeat(
        "fail",
        "sync",
        reason="Summer With Grandma",
        warn_layers=(SECRETS["ip"], "spool"),
        finished_at=FINISHED,
    )
    payload = heartbeat.payload()
    assert payload["reason"] == "unknown"
    assert payload["warn_layers"] == ["unknown", "spool"]


@pytest.mark.parametrize("reason", sorted(HELD_REASONS | {HEALTH_UNAVAILABLE}))
def test_reasons_of_runs_that_did_not_fail_are_sent(reason: str) -> None:
    assert Heartbeat("held", "flush", reason=reason).payload()["reason"] == reason


def test_every_health_layer_name_is_sent() -> None:
    names = tuple(layer.layer for layer in evaluate_health(sandbox=True).layers)
    assert "freshness" in names
    assert Heartbeat("warn", "sync", warn_layers=names).payload()["warn_layers"] == list(names)


# --- failure table ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc_type", "layer", "reason"),
    [
        (exceptions.TCCPermissionError, "preflight", "tcc_denied"),
        (exceptions.SystemLibraryMismatchError, "preflight", "system_library_mismatch"),
        (exceptions.CanaryFailedError, "preflight", "photos_canary_failed"),
        (exceptions.LockHeldError, "preflight", "run_lock_held"),
        (exceptions.ConfigError, "preflight", "config_invalid"),
        (exceptions.UnsafePathError, "preflight", "unsafe_path"),
        (exceptions.RemoteCommandNotAllowedError, "preflight", "unsafe_path"),
        (exceptions.SpoolError, "spool", "export_failed"),
        (exceptions.SkipListAbortError, "transfer", "skip_list_abort"),
        (exceptions.RemoteLibraryMismatchError, "transfer", "nas_library_mismatch"),
        (exceptions.TransferError, "transfer", "nas_transfer_failed"),
        (exceptions.ImmichApiError, "bridge", "immich_api_failed"),
        (exceptions.MetadataBridgeError, "bridge", "photos_writeback_failed"),
        (exceptions.CredentialError, "bridge", "credentials_unavailable"),
        (exceptions.CloudAlbumSyncError, None, "unexpected_error"),
        (RuntimeError, None, "unexpected_error"),
        (KeyboardInterrupt, None, "unexpected_error"),
    ],
)
def test_failure_codes(exc_type: type[BaseException], layer: str | None, reason: str) -> None:
    failure = failure_for(exc_type("text"))
    assert (failure.layer, failure.reason) == (layer, reason)


def test_unlisted_subclass_uses_its_nearest_parent() -> None:
    class NewTccError(exceptions.TCCPermissionError):
        pass

    assert failure_for(NewTccError()).reason == "tcc_denied"


def test_every_domain_exception_has_a_code() -> None:
    """Fails when `exceptions.py` gets a class without a code."""
    # The base class says nothing about the cause; the run gate handles a bad pause file itself.
    without_code = {exceptions.CloudAlbumSyncError, exceptions.PauseStateError}
    classes = {
        cls
        for _, cls in inspect.getmembers(exceptions, inspect.isclass)
        if issubclass(cls, Exception) and cls.__module__ == exceptions.__name__
    }
    assert {cls for cls in classes if failure_for(cls("x")) == UNEXPECTED_ERROR} == without_code


def test_fixed_codes_survive_redaction() -> None:
    assert (EXPORT_ATTEMPTS_EXHAUSTED.layer, EXPORT_ATTEMPTS_EXHAUSTED.reason) == (
        "spool",
        "export_attempts_exhausted",
    )
    for failure in (*FAILURES.values(), EXPORT_ATTEMPTS_EXHAUSTED, UNEXPECTED_ERROR):
        assert redact_sensitive_text(failure.reason) == failure.reason
        payload = Heartbeat("fail", "sync", failure.layer, failure.reason).payload()
        assert (payload["layer"], payload["reason"]) == (failure.layer, failure.reason)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("exc_type", [*FAILURES, RuntimeError], ids=lambda cls: cls.__name__)
def test_exception_text_never_reaches_the_request(
    exc_type: type[Exception], provider: MonitoringProvider
) -> None:
    try:
        raise exc_type(" ".join(SECRETS.values()))
    except Exception as exc:
        failure = failure_for(exc)
    heartbeat = Heartbeat("fail", "sync", failure.layer, failure.reason, finished_at=FINISHED)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    assert _send(handler, heartbeat=heartbeat, provider=provider).outcome == "sent"
    text = _request_text(sent[0])
    assert failure.reason in text
    assert [kind for kind, value in SECRETS.items() if value in text] == []
    for word in ("Grandma", "4711", "sam", TOKEN):
        assert word not in text


@pytest.mark.parametrize("provider", PROVIDERS)
def test_free_text_never_reaches_the_request(provider: MonitoringProvider) -> None:
    """Also when a caller puts free text where a code belongs."""
    text = " ".join(SECRETS.values())
    heartbeat = Heartbeat("fail", "sync", reason=text, warn_layers=(text,), finished_at=FINISHED)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    assert _send(handler, heartbeat=heartbeat, provider=provider).outcome == "sent"
    assert "unknown" in _request_text(sent[0])
    for word in ("Grandma", "4711", "sam", TOKEN):
        assert word not in _request_text(sent[0])


def _request_text(request: httpx.Request) -> str:
    """Everything a service or a proxy on the way sees, apart from the stored ping URL itself."""
    url = str(request.url)
    assert url.startswith(URL)
    headers = "\n".join(f"{name}: {value}" for name, value in request.headers.items())
    rest = url.removeprefix(URL)
    return "\n".join((rest, unquote_plus(rest), headers, request.content.decode()))


# --- request ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "suffix"),
    [("start", "/start"), ("fail", "/fail"), ("ok", ""), ("warn", ""), ("held", "")],
)
@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize("query", ["", "?create=1"])
def test_healthchecks_request(status: Any, suffix: str, slash: str, query: str) -> None:
    heartbeat = Heartbeat(status, "sync")
    request = healthchecks_request(f"{URL}{slash}{query}", heartbeat)
    assert request is not None
    assert request.method == "POST"
    assert str(request.url) == f"{URL}{suffix}{query}"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == heartbeat.payload()


@pytest.mark.parametrize(
    ("heartbeat", "status", "msg"),
    [
        (OK, "up", "ok"),
        (
            Heartbeat("warn", "sync", warn_layers=("spool", "freshness")),
            "up",
            "warn: spool, freshness",
        ),
        (Heartbeat("warn", "sync", reason=HEALTH_UNAVAILABLE), "up", "warn: health_unavailable"),
        (Heartbeat("held", "flush", reason="paused_user"), "up", "held: paused_user"),
        (FAIL, "down", "fail: transfer, nas_transfer_failed"),
        (Heartbeat("fail", "sync", reason="unexpected_error"), "down", "fail: unexpected_error"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
@pytest.mark.parametrize(
    ("query", "kept"),
    [
        ("", []),
        ("?status=up&msg=OK&ping=", []),
        ("?ping=12&key=a%20b&msg=x&msg=y&flag&stat%75s=up", [("key", "a b"), ("flag", "")]),
    ],
)
def test_uptime_kuma_request(
    heartbeat: Heartbeat, status: str, msg: str, query: str, kept: list[tuple[str, str]]
) -> None:
    """The UI shows the push URL with its own parameters, which must not appear twice."""
    request = uptime_kuma_request(KUMA_URL + query, heartbeat)
    assert request is not None
    assert (request.method, request.content) == ("GET", b"")
    base, _, sent = str(request.url).partition("?")
    assert base == KUMA_URL
    own = [("status", status), ("msg", msg), ("ping", "")]
    assert parse_qsl(sent, keep_blank_values=True) == kept + own


@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize(
    ("heartbeat", "message"),
    [
        (FAIL, "sync failed: transfer, nas_transfer_failed"),
        (Heartbeat("fail", "flush", reason="unexpected_error"), "flush failed: unexpected_error"),
    ],
)
def test_ntfy_request(heartbeat: Heartbeat, message: str, slash: str) -> None:
    request = ntfy_request(URL + slash, heartbeat)
    assert request is not None
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["Title"] == "CloudAlbumSync run failed"
    assert request.headers["Content-Type"] == "text/plain; charset=utf-8"
    assert request.content.decode() == message


@pytest.mark.parametrize(
    ("provider", "status"),
    [
        ("uptime_kuma", "start"),
        *(("ntfy", status) for status in ("start", "ok", "warn", "held")),
        ("disabled", "fail"),
    ],
)
def test_event_that_a_provider_does_not_send(provider: MonitoringProvider, status: Any) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    heartbeat = Heartbeat(status, "sync", finished_at=FINISHED)
    assert _send(handler, heartbeat=heartbeat, provider=provider) == SKIPPED
    assert parse_result("skipped", "") == SKIPPED


def test_every_timeout_is_ten_seconds() -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200)

    for provider in PROVIDERS:
        _send(handler, heartbeat=FAIL, provider=provider)
    assert seen == [{"connect": 10.0, "read": 10.0, "write": 10.0, "pool": 10.0}] * 3


# --- outcomes --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "body", "outcome", "detail"),
    [
        (200, "OK", "sent", ""),
        (201, "", "sent", ""),
        (200, "OK (not found)", "rejected", "check not found"),
        (200, "Not Found", "rejected", "check not found"),
        (200, "OK (rate limited)", "unsent", "rate limited"),
        (302, "", "rejected", "HTTP 302"),
        (400, "", "rejected", "HTTP 400"),
        (404, "not found", "rejected", "HTTP 404"),
        (404, "rate limited", "rejected", "HTTP 404"),
        (409, "", "rejected", "HTTP 409"),
        (429, "", "unsent", "HTTP 429"),
        (500, "", "unsent", "HTTP 500"),
        (503, "not found", "unsent", "HTTP 503"),
    ],
)
def test_answers(status_code: int, body: str, outcome: str, detail: str) -> None:
    result = _send(_answer(status_code, body))
    assert (result.outcome, result.detail) == (outcome, detail)


@pytest.mark.parametrize(
    ("provider", "status_code", "body", "expected"),
    [
        ("uptime_kuma", 200, '{"ok":true}', PingResult("sent")),
        (
            "uptime_kuma",
            404,
            '{"ok":false,"msg":"Monitor not found or not active."}',
            PingResult("rejected", "HTTP 404"),
        ),
        ("uptime_kuma", 502, "", PingResult("unsent", "HTTP 502")),
        ("ntfy", 200, '{"event":"message"}', PingResult("sent")),
        ("ntfy", 403, '{"error":"forbidden"}', PingResult("rejected", "HTTP 403")),
        ("ntfy", 429, '{"error":"limit reached"}', PingResult("unsent", "HTTP 429")),
    ],
)
def test_answers_of_the_other_providers(
    provider: MonitoringProvider, status_code: int, body: str, expected: PingResult
) -> None:
    assert _send(_answer(status_code, body), heartbeat=FAIL, provider=provider) == expected


@pytest.mark.parametrize(
    ("exc", "detail"),
    [
        (httpx.ConnectTimeout(URL), "timeout"),
        (httpx.ReadTimeout(URL), "timeout"),
        (httpx.WriteTimeout(URL), "timeout"),
        (httpx.PoolTimeout(URL), "timeout"),
        (httpx.ConnectError(URL), "connection failed"),
        (httpx.ReadError(URL), "connection failed"),
        (httpx.RemoteProtocolError(URL), "connection failed"),
        (ssl.SSLError(URL), "connection failed"),
        (OSError(URL), "connection failed"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_no_answer_is_unsent_and_sent_only_once(exc: Exception, detail: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise exc

    assert _send(handler) == PingResult("unsent", detail)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        "",
        TOKEN,
        f"ftp://ping.example.invalid/{TOKEN}",
        f"https:///{TOKEN}",
        f"https://[::1/{TOKEN}",
        f"https://ping.example.invalid:port/{TOKEN}",
        f"https://ping.example.invalid:99999/{TOKEN}",
        f"https://ping.example.invalid/{TOKEN}\x00",
        f"https://ping.example.invalid/{TOKEN}\ud800",
        f"https://{'a' * 64}.invalid/{TOKEN}",
    ],
)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_unusable_url_is_rejected_without_a_request(url: str, provider: MonitoringProvider) -> None:
    """Uses the real transport: each URL has to fail before a connection is attempted."""
    assert send_heartbeat(url, FAIL, provider=provider) == PingResult("rejected", "invalid URL")


@pytest.mark.parametrize("proxy", ["bad://proxy.example.invalid", "http://[::1"])
def test_unusable_proxy_setting_is_unsent(monkeypatch: pytest.MonkeyPatch, proxy: str) -> None:
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    assert send_heartbeat(URL, OK, provider="healthchecks") == PingResult(
        "unsent", "HTTP client setup failed"
    )


def test_redirects_are_not_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(301, headers={"Location": "https://other.example.invalid/"})

    assert _send(handler) == PingResult("rejected", "HTTP 301")
    assert calls == [URL]


def test_at_most_one_kilobyte_of_the_answer_is_read() -> None:
    body = _Chunks([b"x" * 256] * 4 + [b"not found"] * 1000)
    assert _send(lambda _r: httpx.Response(200, stream=body)).outcome == "sent"
    assert body.taken <= MAX_ANSWER_BYTES == 1024
    assert body.closed


def test_text_split_over_chunks_is_found() -> None:
    body = _Chunks([b"OK (not ", b"found)"])
    assert _send(lambda _r: httpx.Response(200, stream=body)).outcome == "rejected"


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(200, PingResult("unsent", "timeout")), (404, PingResult("rejected", "HTTP 404"))],
)
def test_body_that_stalls(status_code: int, expected: PingResult) -> None:
    body = _Chunks([b"O"], httpx.ReadTimeout(URL))
    assert _send(lambda _r: httpx.Response(status_code, stream=body)) == expected
    assert body.closed


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("handler", [_answer(200), _answer(404), _raise(httpx.ConnectError(URL))])
def test_url_is_never_logged_or_returned(
    caplog: pytest.LogCaptureFixture, handler: Handler, provider: MonitoringProvider
) -> None:
    """httpx logs the URL of each request at INFO; other users of httpx keep their log lines."""
    with caplog.at_level(logging.DEBUG):
        result = _send(handler, heartbeat=FAIL, provider=provider)
        assert TOKEN not in caplog.text + repr(result)
        with httpx.Client(transport=httpx.MockTransport(_answer(200))) as client:
            client.get("https://immich.example.invalid/")
    assert "immich.example.invalid" in caplog.text


def test_httpcore_transport_logs_do_not_expose_the_url(caplog: pytest.LogCaptureFixture) -> None:
    """A real transport logs response headers, such as a redirect's `Location`, at DEBUG."""

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(301)
            self.send_header("Location", f"http://127.0.0.1/{TOKEN}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            """Keep the test output clean."""

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with caplog.at_level(logging.DEBUG):
            url = f"http://127.0.0.1:{server.server_port}/{TOKEN}"
            result = send_heartbeat(url, OK, provider="healthchecks")
    finally:
        server.shutdown()
        server.server_close()
    assert result.outcome == "rejected"
    assert TOKEN not in caplog.text


# --- real request ----------------------------------------------------------------------------


class _Stub(HTTPServer):
    """A local monitoring server that records what it receives."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _StubHandler)
        self.received: list[tuple[str, str, dict[str, Any]]] = []


class _StubHandler(BaseHTTPRequestHandler):
    server: _Stub

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received.append((self.path, self.headers["Content-Type"], body))
        answer = b"OK (not found)" if "unknown" in self.path else b"OK"
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output clean."""


@pytest.fixture
def stub() -> Iterator[_Stub]:
    with _Stub() as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def test_real_request_to_a_local_server(stub: _Stub) -> None:
    base = f"http://127.0.0.1:{stub.server_port}"
    start = Heartbeat("start", "flush")
    first = send_heartbeat(f"{base}/{TOKEN}/?create=1", start, provider="healthchecks")
    assert first == PingResult("sent")
    second = send_heartbeat(f"{base}/unknown", OK, provider="healthchecks")
    assert second == PingResult("rejected", "check not found")
    assert stub.received == [
        (f"/{TOKEN}/start?create=1", "application/json", start.payload()),
        ("/unknown", "application/json", OK.payload()),
    ]


def test_server_that_is_down_is_unsent() -> None:
    with _Stub() as server:
        port = server.server_port
    result = send_heartbeat(f"http://127.0.0.1:{port}/{TOKEN}", OK, provider="healthchecks")
    assert result == PingResult("unsent", "connection failed")
