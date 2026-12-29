"""Text sanitization and redaction helpers for terminal, SwiftBar, MCP, CSV, and logs."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

_TERMINAL_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[\]PX^_][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[ -/]*[0-~]?"
)
_TERMINAL_WHITESPACE_RE = re.compile(r"[\t\n\v\f\r]+")
_TERMINAL_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")

_BEARER_RE = re.compile(r"(?i)(['\"]?authorization['\"]?\s*:\s*['\"]?bearer\s+)[A-Za-z0-9._~+/=-]+")
_API_KEY_RE = re.compile(
    r"(?i)(['\"]?(?:x-api-key|api[_-]?key|token)['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9._~+/=-]{6,}"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# A Homebrew `/python@3.12/` path segment is a formula name, not `user@host`; doctor must show it.
# `_redact_user_host` keeps Homebrew formula paths like /opt/homebrew/Cellar/python@3.X/ and
# redacts actual user@host patterns like user@nas-host or python@nas-host.
# The host is optional, so that a token without one matches at once instead of backtracking.
_USER_HOST_RE = re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z0-9._-]+(@[A-Za-z0-9.-]+\b)?")
_PYTHON_FORMULA_RE = re.compile(r"python[a-z0-9-]*@\d+(?:\.\d+)*")
_IPV4_RE = re.compile(
    r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,6}(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:]|\.\d)"
)
_UUID_RE = re.compile(
    r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b"
)
_HOME_PATH_RE = re.compile(r"/(Users|home)/[^/\s'\"]+")


def terminal_safe_text(val: Any) -> str:
    """Strip ANSI/ECMA-48 escape sequences and control characters for terminal output."""
    if val is None:
        return ""
    text = _TERMINAL_ESCAPE_RE.sub("", str(val))
    text = _TERMINAL_WHITESPACE_RE.sub(" ", text)
    return _TERMINAL_CONTROL_RE.sub("", text)


def display_text(text: str) -> str:
    """Make a file, album or keyword name safe to print or serialise.

    Also replaces lone surrogates (names that are not valid UTF-8) and drops `Cf` characters.
    """
    cleaned = terminal_safe_text(text.encode("utf-8", "replace").decode("utf-8"))
    return "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")


def swiftbar_safe_text(val: Any, *, max_len: int = 160) -> str:
    """Neutralize SwiftBar DSL directives (`|`, newlines, escapes) in menu text."""
    cleaned = terminal_safe_text(val).replace("|", "\u00a6").strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + "\u2026"
    return cleaned


def mcp_safe_text(val: Any, *, max_len: int = 240) -> str:
    """Strip control/format (`Cf`) characters and cap length for untrusted MCP payloads."""
    cleaned = terminal_safe_text(val)
    filtered = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf").strip()
    if len(filtered) > max_len:
        return filtered[: max_len - 1] + "\u2026"
    return filtered


def csv_safe_cell(val: Any) -> Any:
    """Prefix leading formula characters with a single quote against CSV injection."""
    if isinstance(val, str) and (
        val.startswith(_CSV_FORMULA_PREFIXES) or val.lstrip().startswith(_CSV_FORMULA_PREFIXES)
    ):
        return "'" + val
    return val


_TOKEN_CHARS = r"A-Za-z0-9._\-"


def redact_literal_tokens(text: str, replacements: Mapping[str, str]) -> str:
    """Replace configured literal values (host, user, path) only where they form whole tokens.

    Longer values are replaced first. A value never matches inside a longer word, so a user
    named `sync` leaves `synced` untouched; a path may still be followed by `/`.
    """
    redacted = text
    for value in sorted((v for v in replacements if v), key=len, reverse=True):
        pattern = rf"(?<![{_TOKEN_CHARS}]){re.escape(value)}(?![{_TOKEN_CHARS}])"
        # Escape backslashes so the placeholder is inserted literally, never as a group ref.
        redacted = re.sub(pattern, replacements[value].replace("\\", "\\\\"), redacted)
    return redacted


def _redact_user_host(match: re.Match[str]) -> str:
    """Return the placeholder, or the text itself without a host or for a Homebrew formula."""
    found, start, end = match.group(), match.start(), match.end()
    if match.group(1) is None:
        return found
    before = match.string[max(start - 1, 0) : start]
    after = match.string[end : end + 2]
    is_segment = before == "/" and (after.startswith("/") or after in ("", "\n"))
    if is_segment and _PYTHON_FORMULA_RE.fullmatch(found):
        return found
    return "<USER>@<HOST>"


def redact_sensitive_text(text: str) -> str:
    """Redact API keys, emails, hosts, IPs, home directory usernames, and UUIDs."""
    redacted = _BEARER_RE.sub(r"\1<REDACTED>", text)
    redacted = _API_KEY_RE.sub(r"\1<REDACTED>", redacted)
    redacted = _EMAIL_RE.sub("<EMAIL>", redacted)
    redacted = _USER_HOST_RE.sub(_redact_user_host, redacted)
    redacted = _IPV4_RE.sub("<IP>", redacted)
    redacted = _UUID_RE.sub("<UUID>", redacted)
    redacted = _HOME_PATH_RE.sub(r"/\1/<USER>", redacted)
    return redacted
