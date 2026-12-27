"""Private heartbeat pings: a payload of fixed codes, and a sender that never raises.

The ping URL is a secret, because anyone who has it can fake a healthy status. Exception messages
can contain it, or an album name or path, so their text is never returned, logged or chained.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal, get_args
from urllib.parse import SplitResult, unquote_plus, urlencode, urlsplit

import httpx

from . import __version__
from .exceptions import (
    ArchiveManifestError,
    ArchiveManifestFormatError,
    ArchiveManifestVersionError,
    CanaryFailedError,
    ConfigError,
    CredentialError,
    ImmichApiError,
    LockHeldError,
    MenuBarError,
    MetadataBridgeError,
    RemoteLibraryMismatchError,
    SkipListAbortError,
    SpoolError,
    SystemLibraryMismatchError,
    TCCPermissionError,
    TransferError,
    UnsafePathError,
)
from .models import MonitoringProvider
from .pause import _parse_utc
from .run_gate import HELD_STATUSES, SKIPPED_BUSY
from .sanitizers import redact_sensitive_text

HeartbeatStatus = Literal["start", "ok", "warn", "held", "fail"]
HeartbeatCommand = Literal["sync", "flush"]
HeartbeatLayer = Literal["preflight", "spool", "transfer", "bridge"]
PingOutcome = Literal["sent", "unsent", "rejected", "skipped"]

TIMEOUT_SECONDS = 10.0  # for each of connect, read, write and pool
MAX_ANSWER_BYTES = 1024


@dataclass(frozen=True)
class Failure:
    """Where a run failed and why, as fixed codes."""

    layer: HeartbeatLayer | None
    reason: str


UNEXPECTED_ERROR = Failure(None, "unexpected_error")
# A run that uses up its export attempts ends without an exception.
EXPORT_ATTEMPTS_EXHAUSTED = Failure("spool", "export_attempts_exhausted")
# Reasons of runs that did not fail: a `warn` without a health report, and the `held` statuses.
HEALTH_UNAVAILABLE = "health_unavailable"
HELD_REASONS = HELD_STATUSES | {SKIPPED_BUSY}

FAILURES: Mapping[type[BaseException], Failure] = MappingProxyType(
    {
        TCCPermissionError: Failure("preflight", "tcc_denied"),
        SystemLibraryMismatchError: Failure("preflight", "system_library_mismatch"),
        CanaryFailedError: Failure("preflight", "photos_canary_failed"),
        LockHeldError: Failure("preflight", "run_lock_held"),
        ConfigError: Failure("preflight", "config_invalid"),
        UnsafePathError: Failure("preflight", "unsafe_path"),
        SpoolError: Failure("spool", "export_failed"),
        SkipListAbortError: Failure("transfer", "skip_list_abort"),
        RemoteLibraryMismatchError: Failure("transfer", "nas_library_mismatch"),
        TransferError: Failure("transfer", "nas_transfer_failed"),
        ImmichApiError: Failure("bridge", "immich_api_failed"),
        MetadataBridgeError: Failure("bridge", "photos_writeback_failed"),
        CredentialError: Failure("bridge", "credentials_unavailable"),
        ArchiveManifestVersionError: Failure("transfer", "manifest_version_unsupported"),
        ArchiveManifestFormatError: Failure("transfer", "manifest_format_invalid"),
        ArchiveManifestError: Failure("transfer", "manifest_failed"),
        # Only `cas menubar` raises this, which sends no heartbeat.
        MenuBarError: Failure(None, "menubar_app_failed"),
    }
)


def failure_for(exc: BaseException) -> Failure:
    """Codes for the class of `exc`, or for its nearest listed parent; the text is never read."""
    for cls in type(exc).__mro__:
        if cls in FAILURES:
            return FAILURES[cls]
    return UNEXPECTED_ERROR


@dataclass(frozen=True)
class Heartbeat:
    """Everything a monitoring service learns about a run.

    `reason` takes fixed codes and `warn_layers` names of health layers, never free text.
    """

    status: HeartbeatStatus
    command: HeartbeatCommand
    layer: HeartbeatLayer | None = None
    reason: str | None = None
    warn_layers: tuple[str, ...] = ()
    finished_at: datetime | None = None
    cas_version: str = __version__
    schema: int = 1

    def payload(self) -> dict[str, Any]:
        """The JSON body; redaction is a second barrier that leaves the fixed codes unchanged."""
        return {
            "schema": self.schema,
            "status": redact_sensitive_text(self.status),
            "command": redact_sensitive_text(self.command),
            "layer": _redacted(self.layer),
            "reason": _fixed(self.reason, _REASON_CODES),
            "warn_layers": [_fixed(layer, _LAYER_NAMES) for layer in self.warn_layers],
            "finished_at": None if self.status == "start" else _utc_text(self.finished_at),
            "cas_version": redact_sensitive_text(self.cas_version),
        }


# Runs fail in a `HeartbeatLayer`; the health report has one more layer, `freshness`.
_LAYER_NAMES = frozenset(get_args(HeartbeatLayer)) | {"freshness"}
_REASON_CODES = frozenset(
    {UNEXPECTED_ERROR.reason, EXPORT_ATTEMPTS_EXHAUSTED.reason, HEALTH_UNAVAILABLE}
    | HELD_REASONS
    | {failure.reason for failure in FAILURES.values()}
)
_UNKNOWN = "unknown"


def parse_payload(raw: object) -> Heartbeat:
    """Rebuild the final heartbeat of a saved `payload()`; raises `ValueError` or `OverflowError`.

    Only listed codes are accepted and other fields are ignored. `cas_version` is free text, so the
    rebuilt heartbeat has the running version instead.
    """
    if not isinstance(raw, dict):
        raise ValueError("expected a JSON object")
    if type(raw.get("schema")) is not int or raw["schema"] != Heartbeat.schema:
        raise ValueError("not a supported payload")
    status: Any = raw.get("status")
    command: Any = raw.get("command")
    layer: Any = raw.get("layer")
    if status == "start" or status not in get_args(HeartbeatStatus):
        raise ValueError("unknown status")
    if command not in get_args(HeartbeatCommand):
        raise ValueError("unknown command")
    if layer is not None and layer not in get_args(HeartbeatLayer):
        raise ValueError("unknown layer")
    return Heartbeat(
        status,
        command,
        layer=layer,
        reason=_parse_reason(raw.get("reason")),
        warn_layers=_parse_warn_layers(raw.get("warn_layers")),
        finished_at=_parse_utc(raw.get("finished_at"), "finished_at"),
    )


def _parse_reason(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in _REASON_CODES:
        raise ValueError("unknown reason")
    return value


def _parse_warn_layers(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("warn_layers must be a list")
    names = tuple(name for name in value if isinstance(name, str) and name in _LAYER_NAMES)
    if len(names) != len(value) or len(set(names)) != len(names):
        raise ValueError("unknown or repeated layer in warn_layers")
    return names


def _redacted(text: str | None) -> str | None:
    return None if text is None else redact_sensitive_text(text)


def _fixed(text: str | None, allowed: frozenset[str]) -> str | None:
    """Only a listed code is sent; any other text, such as an album name, becomes `unknown`."""
    if text is None:
        return None
    return text if text in allowed else _UNKNOWN


def _utc_text(when: datetime | None) -> str | None:
    return None if when is None else when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class PingResult:
    """What became of a ping; `detail` is a fixed text without any part of the URL."""

    outcome: PingOutcome
    detail: str = ""


_SKIPPED = PingResult("skipped")  # the provider does not take this event
_INVALID_URL = PingResult("rejected", "invalid URL")  # sending it again cannot help
_SETUP_FAILED = PingResult("unsent", "HTTP client setup failed")
_TIMEOUT = PingResult("unsent", "timeout")
_NO_CONNECTION = PingResult("unsent", "connection failed")
_NOT_FOUND = PingResult("rejected", "check not found")
_RATE_LIMITED = PingResult("unsent", "rate limited")

_FIXED_RESULTS = (
    PingResult("sent"),
    _SKIPPED,
    _INVALID_URL,
    _SETUP_FAILED,
    _TIMEOUT,
    _NO_CONNECTION,
    _NOT_FOUND,
    _RATE_LIMITED,
)
_HTTP_DETAIL_RE = re.compile(r"HTTP [0-9]{3}")


def parse_result(outcome: object, detail: object) -> PingResult:
    """Rebuild a saved result; raises `ValueError` unless `send_heartbeat` could return it."""
    for result in _FIXED_RESULTS:
        if (outcome, detail) == (result.outcome, result.detail):
            return result
    if isinstance(detail, str) and _HTTP_DETAIL_RE.fullmatch(detail):
        status = int(detail[5:])
        if 100 <= status <= 599 and not (200 <= status < 300):
            expected: PingOutcome = "unsent" if status == 429 or status >= 500 else "rejected"
            if outcome == expected:
                return PingResult(expected, detail)
    raise ValueError("unknown outcome or detail")


_HEALTHCHECKS_SUFFIXES: Mapping[str, str] = MappingProxyType({"start": "/start", "fail": "/fail"})


# Each builder returns None for an event that its provider does not send, and raises `ValueError`
# or `httpx.InvalidURL` for an unusable URL.
def healthchecks_request(url: str, heartbeat: Heartbeat) -> httpx.Request | None:
    """POST the payload; the path tells Healthchecks about a start or a failure."""
    parts = _split_http_url(url)
    path = parts.path.rstrip("/") + _HEALTHCHECKS_SUFFIXES.get(heartbeat.status, "")
    return httpx.Request(
        "POST",
        parts._replace(path=path).geturl(),
        json=heartbeat.payload(),
        headers=_headers(heartbeat),
        extensions=_timeouts(),
    )


_KUMA_PARAMETERS = frozenset({"status", "msg", "ping"})


def uptime_kuma_request(url: str, heartbeat: Heartbeat) -> httpx.Request | None:
    """GET the push URL; `status`, `msg` and `ping` of a copied URL are replaced."""
    if heartbeat.status == "start":
        return None
    parts = _split_http_url(url)
    kept = [
        item
        for item in parts.query.split("&")
        if item and unquote_plus(item.partition("=")[0]) not in _KUMA_PARAMETERS
    ]
    own = {
        "status": "down" if heartbeat.status == "fail" else "up",
        "msg": _summary(heartbeat.status, heartbeat),
        "ping": "",
    }
    return httpx.Request(
        "GET",
        parts._replace(query="&".join([*kept, urlencode(own)])).geturl(),
        headers=_headers(heartbeat),
        extensions=_timeouts(),
    )


def ntfy_request(url: str, heartbeat: Heartbeat) -> httpx.Request | None:
    """POST a readable message about a failed run to the topic URL."""
    if heartbeat.status != "fail":
        return None
    parts = _split_http_url(url)
    return httpx.Request(
        "POST",
        parts._replace(path=parts.path.rstrip("/")).geturl(),
        content=_summary(f"{heartbeat.payload()['command']} failed", heartbeat),
        headers={
            **_headers(heartbeat),
            "Content-Type": "text/plain; charset=utf-8",
            "Title": "CloudAlbumSync run failed",
        },
        extensions=_timeouts(),
    )


_REQUEST_BUILDERS: Mapping[MonitoringProvider, Callable[[str, Heartbeat], httpx.Request | None]] = (
    MappingProxyType(
        {
            "disabled": lambda _url, _heartbeat: None,
            "healthchecks": healthchecks_request,
            "uptime_kuma": uptime_kuma_request,
            "ntfy": ntfy_request,
        }
    )
)


def _summary(prefix: str, heartbeat: Heartbeat) -> str:
    """One line of `prefix` and the fixed codes of the payload."""
    body = heartbeat.payload()
    codes = [code for code in (body["layer"], body["reason"], *body["warn_layers"]) if code]
    return f"{prefix}: {', '.join(codes)}" if codes else prefix


def _split_http_url(url: str) -> SplitResult:
    parts = urlsplit(url)
    # Reading `port` also checks its range, which httpx leaves to the socket call.
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
        raise ValueError("Not an HTTP URL")
    return parts


def _headers(heartbeat: Heartbeat) -> dict[str, str]:
    return {
        "Accept-Encoding": "identity",  # so that the size limit applies to what is sent
        "User-Agent": f"cloudalbumsync/{heartbeat.cas_version}",
    }


def _timeouts() -> dict[str, Any]:
    return {"timeout": httpx.Timeout(TIMEOUT_SECONDS).as_dict()}


def send_heartbeat(
    url: str,
    heartbeat: Heartbeat,
    *,
    provider: MonitoringProvider,
    transport: httpx.BaseTransport | None = None,
) -> PingResult:
    """Send one ping to `provider`, without a retry; every problem becomes a `PingResult`."""
    try:
        request = _REQUEST_BUILDERS[provider](url, heartbeat)
    except (httpx.InvalidURL, ValueError):
        return _INVALID_URL
    if request is None:
        return _SKIPPED
    try:
        client = httpx.Client(transport=transport, follow_redirects=False)
    except (httpx.InvalidURL, ImportError, OSError, ValueError):
        # Unusable proxy variables, a SOCKS proxy without its package, or a bad SSL_CERT_FILE.
        return _SETUP_FAILED
    with client, _without_request_log():
        return _exchange(client, request)


def _exchange(client: httpx.Client, request: httpx.Request) -> PingResult:
    try:
        response = client.send(request, stream=True)
        try:
            return _read_answer(response)
        finally:
            response.close()
    except httpx.TimeoutException:
        return _TIMEOUT
    except (httpx.HTTPError, OSError):
        return _NO_CONNECTION
    except (httpx.InvalidURL, ValueError):  # such as a host name that cannot be encoded
        return _INVALID_URL


def _read_answer(response: httpx.Response) -> PingResult:
    status = response.status_code
    if not response.is_success:
        retryable = status == 429 or status >= 500
        return PingResult("unsent" if retryable else "rejected", f"HTTP {status}")
    # hc-ping.com answers 200 even for an unknown check or a ping it dropped.
    text = next(response.iter_bytes(MAX_ANSWER_BYTES), b"").lower()
    if b"not found" in text:
        return _NOT_FOUND
    if b"rate limited" in text:
        return _RATE_LIMITED
    return PingResult("sent")


_TRANSPORT_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "hpack",
)


@contextmanager
def _without_request_log() -> Iterator[None]:
    """Drop this thread's `httpx` and `httpcore` log records.

    `httpx` logs the full URL at INFO level; `httpcore` logs hosts and response headers at DEBUG
    level, and a redirect's `Location` header could hold the ping URL.
    """
    sender = threading.get_ident()

    def from_other_thread(_record: logging.LogRecord) -> bool:
        return threading.get_ident() != sender

    loggers = [logging.getLogger(name) for name in _TRANSPORT_LOGGERS]
    for logger in loggers:
        logger.addFilter(from_other_thread)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeFilter(from_other_thread)
