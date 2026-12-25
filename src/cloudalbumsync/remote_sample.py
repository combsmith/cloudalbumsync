"""Pure helpers for the bounded `--probe-remote` archive sample.

Selects which synced files to compare, screens and batches their paths, and parses `stat` and
SHA-256 replies from GNU, BusyBox, and FreeBSD. Nothing here performs I/O; `remote_probe.py` sends
the commands. Relpaths are compared exactly as recorded, without Unicode normalisation.
"""

from __future__ import annotations

import hashlib
import re
import shlex
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import PurePosixPath

from .models import DriftExample, RemoteDriftResult, SidecarCheckResult, SyncedAssetRecord
from .sanitizers import terminal_safe_text

ROTATING_ASSETS = 200
RECENT_ASSETS = 25
MAX_EXAMPLE_PATHS = 5
# Linux caps one argument at 128 KiB. Staying well below also limits what a timeout can lose.
MAX_REMOTE_COMMAND_BYTES = 32 * 1024
MAX_RELPATH_BYTES = 4096
# Keyed by `uname -s`. GNU and BusyBox `stat` accept the same Linux template.
STAT_TEMPLATES: Mapping[str, tuple[str, ...]] = {
    "Linux": ("stat", "-c", "%s %n", "--"),
    "FreeBSD": ("stat", "-f", "%z %N", "--"),
    "Darwin": ("stat", "-f", "%z %N", "--"),
}
# Also keyed by `uname -s`. Both tools print the hash first, then the file name.
HASH_TEMPLATES: Mapping[str, tuple[str, ...]] = {
    "Linux": ("sha256sum", "--"),
    "FreeBSD": ("sha256", "-r", "--"),
}
# A nearby epoch keeps the window offset small, so archive growth shifts it by only a few places.
_ROTATION_EPOCH = date(2026, 12, 21)  # a Monday, the first day of an ISO week

_NOT_FOUND_SUFFIX = ": No such file or directory"
_STAT_LINE_RE = re.compile(r"(\d+) (.+)", re.ASCII | re.DOTALL)
_HASH_LINE_RE = re.compile(r"([0-9a-fA-F]{64}) [ *]?(/.+)", re.DOTALL)
_STAT_ERROR_RE = re.compile(r"stat: (?:cannot statx? |can't stat )?(.+)", re.DOTALL)
_SHELL_TOKEN_RE = re.compile(rb"'([^']*+)'|\$'((?:\\[0-7]{3}|[^'\\])*+)'|\"([^\"]*+)\"|\\(')")
_C_ESCAPE_RE = re.compile(rb"\\([0-7]{3}|')")
_DATE_DIR_RES = tuple(re.compile(p) for p in (r"[0-9]{4}", r"[0-9]{1,2}", r"[0-9]{1,2}"))
_SAFE_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,8}")


@dataclass(frozen=True)
class StatReply:
    """Definite answers from `stat`: sizes of files that exist, and paths reported absent."""

    sizes: Mapping[str, int]
    missing: frozenset[str]


@dataclass(frozen=True)
class SidecarVerdicts:
    """Hash comparison of sampled sidecars, by relpath.

    `recorded` have a hash to compare with; `matched` and `changed` were compared. `replaced`
    were exported again during the probe, so an old baseline says nothing about them.
    """

    recorded: frozenset[str] = frozenset()
    matched: frozenset[str] = frozenset()
    changed: frozenset[str] = frozenset()
    replaced: frozenset[str] = frozenset()

    def result(self) -> SidecarCheckResult:
        checked = len(self.matched) + len(self.changed)
        if self.changed:
            state = "changed"
        elif checked:
            state = "ok"
        else:
            state = "unknown" if self.recorded else "not_available"
        return SidecarCheckResult(
            state=state,
            checked=checked,
            changed=len(self.changed),
            not_verified=len(self.recorded) - checked,
        )


# --- selection ----------------------------------------------------------------------------


def select_assets(
    assets: Iterable[SyncedAssetRecord],
    library_uuid: str,
    day: date,
    *,
    rotating: int = ROTATING_ASSETS,
    recent: int = RECENT_ASSETS,
) -> list[SyncedAssetRecord]:
    """Pick this ISO week's window over a stable hash order, plus the newest synced assets."""

    def order(asset: SyncedAssetRecord) -> tuple[str, str]:
        key = f"{library_uuid}:{asset.uuid}".encode()
        return hashlib.sha256(key).hexdigest(), asset.uuid

    ordered = sorted(assets, key=order)
    if not ordered:
        return []
    week = (day - _ROTATION_EPOCH).days // 7
    offset = week * rotating % len(ordered)
    window = (ordered[offset:] + ordered[:offset])[:rotating]
    newest = sorted(ordered, key=lambda a: (-a.synced_at, a.uuid))[:recent]
    return list({a.uuid: a for a in [*window, *newest]}.values())


def select_files(
    assets: Iterable[SyncedAssetRecord],
    library_uuid: str,
    day: date,
    spooled: Collection[str],
) -> list[str]:
    """Every recorded relpath of the sampled assets that is not waiting in the local spool."""
    chosen = select_assets(assets, library_uuid, day)
    relpaths = dict.fromkeys(rel for asset in chosen for rel in asset.exported_relpaths)
    return [rel for rel in relpaths if rel not in spooled]


def is_sidecar(relpath: str) -> bool:
    return PurePosixPath(relpath).suffix.lower() == ".xmp"


# --- outgoing paths -----------------------------------------------------------------------


def _to_bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def is_sendable_relpath(relpath: str) -> bool:
    """True for a plain relative path that `stat` can echo back unambiguously on one line."""
    if any(part in ("", ".", "..") for part in relpath.split("/")):
        return False  # empty, absolute, or traversing
    if "\\" in relpath or any(unicodedata.category(ch) == "Cc" for ch in relpath):
        return False
    try:
        return len(_to_bytes(relpath)) <= MAX_RELPATH_BYTES
    except UnicodeEncodeError:
        return False


def _quoted_size(arg: str) -> int:
    return len(_to_bytes(shlex.quote(arg))) + 1  # plus the separating space


def batch_paths(template: Sequence[str], paths: Iterable[str]) -> Iterator[list[str]]:
    """Split `paths` so each shell-quoted command stays within `MAX_REMOTE_COMMAND_BYTES`."""
    base = sum(_quoted_size(arg) for arg in template)
    batch: list[str] = []
    used = base
    for path in paths:
        size = _quoted_size(path)
        if batch and used + size > MAX_REMOTE_COMMAND_BYTES:
            yield batch
            batch, used = [], base
        batch.append(path)
        used += size
    if batch:
        yield batch


# --- replies ------------------------------------------------------------------------------


def _unescape_octal(raw: bytes) -> bytes:
    def decode(match: re.Match[bytes]) -> bytes:
        token = match.group(1)
        return token if token == b"'" else bytes([int(token, 8) & 0xFF])

    return _C_ESCAPE_RE.sub(decode, raw)


def _unquote_shell(raw: bytes) -> bytes | None:
    """Undo GNU shell-escape quoting such as `'a '$'\\303\\211'' b'`; None if it is not that."""
    out = b""
    pos = 0
    while pos < len(raw):
        match = _SHELL_TOKEN_RE.match(raw, pos)
        if match is None:
            return None
        plain, ansi_c, double, quote = match.groups()
        out += _unescape_octal(ansi_c) if ansi_c is not None else (plain or double or quote or b"")
        pos = match.end()
    return out


def _path_candidates(operand: str) -> Iterator[str]:
    """Every reading of the operand in a `stat` error, across the supported quoting styles."""
    yield operand  # FreeBSD, newer form
    yield operand.removesuffix(": stat")  # FreeBSD
    inner = operand[1:-1]
    yield inner  # BusyBox, and curly quotes from older GNU releases
    readings = (_unescape_octal(_to_bytes(inner)), _unquote_shell(_to_bytes(operand)))
    for raw in readings:
        if raw is not None:
            yield raw.decode("utf-8", "surrogateescape")


def parse_stat_reply(stdout: str, stderr: str, asked: Collection[str]) -> StatReply:
    """Match `stat` output to the requested paths; anything unrecognised is left unanswered.

    Lines are split on newline only, because names may contain other Unicode line separators.
    """
    sizes: dict[str, int] = {}
    for raw_line in stdout.split("\n"):
        line = raw_line.removesuffix("\r")
        found = _STAT_LINE_RE.fullmatch(line)
        if found and found.group(2) in asked:
            sizes[found.group(2)] = int(found.group(1))
    missing: set[str] = set()
    for raw_line in stderr.split("\n"):
        line = raw_line.removesuffix("\r")
        error = _STAT_ERROR_RE.fullmatch(line.removesuffix(_NOT_FOUND_SUFFIX))
        if error and line.endswith(_NOT_FOUND_SUFFIX):
            operand = error.group(1)
            if operand in asked:
                missing.add(operand)
            else:
                missing.update(p for p in _path_candidates(operand) if p in asked and p != operand)
    return StatReply(sizes=sizes, missing=frozenset(missing - sizes.keys()))


def parse_hash_reply(stdout: str, asked: Collection[str]) -> dict[str, str]:
    """Lower-case SHA-256 by requested path from `sha256sum` or `sha256 -r` output."""
    hashes: dict[str, str] = {}
    for raw_line in stdout.split("\n"):
        found = _HASH_LINE_RE.fullmatch(raw_line.removesuffix("\r"))
        if found and found.group(2) in asked:
            hashes[found.group(2)] = found.group(1).lower()
    return hashes


# --- results ------------------------------------------------------------------------------


def _display_relpath(relpath: str) -> str:
    """Make a relpath safe to print or serialise: no lone surrogates, escapes, or `Cf` chars."""
    text = relpath.encode("utf-8", "replace").decode("utf-8")
    text = terminal_safe_text(text)
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def summarize_drift(
    relpaths: Sequence[str],
    reply: StatReply,
    baselines: Mapping[str, int],
    sidecars: SidecarVerdicts | None = None,
) -> RemoteDriftResult:
    """Compare `stat` answers, keyed by relpath, with the recorded sizes.

    A sidecar's hash verdict takes precedence over its size, so each file is reported once.
    """
    verdicts = sidecars or SidecarVerdicts()
    size_settled = verdicts.matched | verdicts.replaced
    issues: list[DriftExample] = []
    checked = no_baseline = 0
    for rel in relpaths:
        size = reply.sizes.get(rel)
        if size is None and rel not in reply.missing:
            continue
        checked += 1
        expected = baselines.get(rel)
        no_baseline += expected is None
        if size is None:
            issues.append(DriftExample("missing", _display_relpath(rel)))
        elif rel in verdicts.changed:
            issues.append(DriftExample("sidecar_changed", _display_relpath(rel)))
        elif expected is not None and size != expected and rel not in size_settled:
            issues.append(DriftExample("size_mismatch", _display_relpath(rel)))
    counts = Counter(issue.issue for issue in issues)
    state = "drift" if issues else "ok"
    return RemoteDriftResult(
        state=state if checked else "unknown",
        checked=checked,
        missing=counts["missing"],
        size_mismatch=counts["size_mismatch"],
        no_baseline=no_baseline,
        not_verified=len(relpaths) - checked,
        examples=tuple(issues[:MAX_EXAMPLE_PATHS]),
        sidecars=verdicts.result(),
    )


def redact_relpath(relpath: str) -> str:
    """Keep only the leading `YYYY/MM/DD` directories and the file extension."""
    path = PurePosixPath(relpath)
    kept: list[str] = []
    for part, pattern in zip(path.parts[:-1], _DATE_DIR_RES, strict=False):
        if not pattern.fullmatch(part):
            break
        kept.append(part)
    suffix = path.suffix if _SAFE_SUFFIX_RE.fullmatch(path.suffix) else ""
    return "/".join([*kept, f"<FILE>{suffix}"])


def redact_drift(drift: RemoteDriftResult) -> RemoteDriftResult:
    """Copy of `drift` whose example paths no longer carry file names."""
    examples = tuple(replace(e, relpath=redact_relpath(e.relpath)) for e in drift.examples)
    return replace(drift, examples=examples)
