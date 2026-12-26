"""Live checks for `cas setup`: NAS host key, SSH access, remote path, and Immich path.

Every check runs on an in-memory `AppConfig` before any configuration is written. The only
file a check can change is `known_hosts`, and only after the user typed `yes` for the exact
key whose fingerprint was shown. Nothing is ever changed on the NAS.
"""

from __future__ import annotations

import os
import re
import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ._safe_io import PinnedDir, resolve_trusted_binary, validate_ssh_host
from .canary import verify_photos_library_schema
from .exceptions import (
    CloudAlbumSyncError,
    ImmichApiError,
    TransferError,
    UnsafePathError,
)
from .immich import ExportDbPathIndex, ImmichClient, strip_external_root
from .models import AppConfig
from .remote_probe import SSH_FAILURE_EXIT, classify_ssh_failure
from .sanitizers import terminal_safe_text
from .transfer import build_ssh_config_query_cmd, verify_remote_library_marker

SSH_DEFAULT_PORT = 22
IMMICH_SAMPLE_SIZE = 1000
_TOOL_TIMEOUT_SECONDS = 15.0
_SCAN_TIMEOUT_SECONDS = 30.0
_MAX_SHOWN_PATH = 200
# Preference order for the single key that is shown and added.
_KEY_FILES: dict[str, str] = {
    "ssh-ed25519": "ssh_host_ed25519_key.pub",
    "ecdsa-sha2-nistp256": "ssh_host_ecdsa_key.pub",
    "ecdsa-sha2-nistp384": "ssh_host_ecdsa_key.pub",
    "ecdsa-sha2-nistp521": "ssh_host_ecdsa_key.pub",
    "ssh-rsa": "ssh_host_rsa_key.pub",
}
_KEY_BLOB_RE = re.compile(r"[A-Za-z0-9+/]{16,}={0,2}")
_FINGERPRINT_RE = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_KNOWN_HOSTS_NAME_RE = re.compile(r"[A-Za-z0-9._:\[\]-]+")
_HOST_KEY_REJECTED = ("host key verification failed", "remote host identification has changed")

Emit = Callable[[str], None]
Confirm = Callable[[str], str]


class SetupCheckError(CloudAlbumSyncError):
    """A live setup check failed; the message is already safe to print."""


class HostKeyMismatchError(SetupCheckError):
    """The NAS presents a host key that conflicts with `known_hosts`; setup must stop."""


@dataclass(frozen=True)
class SshTarget:
    """The connection `ssh` would really use for the configured NAS host."""

    hostname: str
    port: int
    known_hosts_name: str
    known_hosts_files: tuple[Path, ...]


@dataclass(frozen=True)
class HostKey:
    """A public host key; `marker` is `@revoked`, `@cert-authority`, or empty."""

    key_type: str
    blob: str
    marker: str = ""

    def same_key(self, other: HostKey) -> bool:
        return (self.key_type, self.blob) == (other.key_type, other.blob)


@dataclass(frozen=True)
class ImmichPathResult:
    """Outcome of the Immich path check: `verified`, `mismatch`, or `unverified`."""

    status: str
    message: str


def _run(
    cmd: list[str], *, input_text: str | None = None, timeout: float = _TOOL_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            cmd,
            input=input_text if input_text is not None else "",
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else "could not run"
        raise SetupCheckError(f"{Path(cmd[0]).name} {reason}.") from None


# --------------------------------------------------------------------------- SSH target


def _query_ssh_config(host: str, user: str) -> dict[str, str]:
    """Return the options printed by `ssh -G` by lower-case name (no connection is made)."""
    res = _run(build_ssh_config_query_cmd(host, user))
    if res.returncode != 0:
        raise SetupCheckError(
            f"ssh could not read its configuration: {terminal_safe_text(res.stderr).strip()}"
        )
    options: dict[str, str] = {}
    for line in res.stdout.splitlines():
        name, _, value = line.partition(" ")
        options[name.lower()] = value.strip()
    return options


def _config_port(options: dict[str, str]) -> int:
    raw = options.get("port", str(SSH_DEFAULT_PORT))
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535:
        raise SetupCheckError("ssh reported an unusable port for the NAS host.")
    return int(raw)


def ssh_config_port(host: str, user: str) -> int | None:
    """Return a non-default port that the SSH configuration sets for `host`, if any."""
    try:
        port = _config_port(_query_ssh_config(host, user))
    except CloudAlbumSyncError:
        return None  # The full check reports the problem later.
    return port if port != SSH_DEFAULT_PORT else None


def _known_hosts_name(hostname: str, port: int, alias: str | None) -> str:
    """Name `ssh` looks up: HostKeyAlias as is, else the host with any non-default port."""
    name = alias or (hostname if port == SSH_DEFAULT_PORT else f"[{hostname}]:{port}")
    if name.startswith("-") or not _KNOWN_HOSTS_NAME_RE.fullmatch(name):
        raise SetupCheckError("The HostKeyAlias in your SSH configuration cannot be used.")
    return name


def resolve_ssh_target(cfg: AppConfig, emit: Emit) -> SshTarget:
    """Resolve an SSH alias with `ssh -G`; `nas.port` always wins, as it does in a sync."""
    options = _query_ssh_config(cfg.nas.host, cfg.nas.user)
    hostname = validate_ssh_host(options.get("hostname") or cfg.nas.host).strip("[]")
    port = cfg.nas.port
    configured = _config_port(options)
    if configured not in (SSH_DEFAULT_PORT, port):
        emit(
            f"Note: your SSH configuration uses port {configured} for this host, but nas.port "
            f"is {port}. CloudAlbumSync uses nas.port."
        )
    user_files = (options.get("userknownhostsfile") or "~/.ssh/known_hosts").split()
    all_files = [*user_files, *options.get("globalknownhostsfile", "").split()]
    return SshTarget(
        hostname=hostname,
        port=port,
        known_hosts_name=_known_hosts_name(hostname, port, options.get("hostkeyalias")),
        known_hosts_files=tuple(Path(os.path.expanduser(f)) for f in all_files),
    )


# --------------------------------------------------------------------------- host key


def _parse_key(line: str) -> HostKey | None:
    """Parse one `[marker] host type blob` line; None for comments and malformed lines."""
    fields = line.split()
    marker = fields.pop(0) if fields and fields[0].startswith("@") else ""
    if len(fields) < 3 or fields[0].startswith("#"):
        return None
    if not _KEY_BLOB_RE.fullmatch(fields[2]):
        return None
    return HostKey(key_type=fields[1], blob=fields[2], marker=marker)


def _parse_keys(text: str) -> list[HostKey]:
    return [key for line in text.splitlines() if (key := _parse_key(line)) is not None]


def _recorded_keys(target: SshTarget, name: str) -> list[HostKey]:
    """Look `name` up in every known_hosts file `ssh` would read (hashed entries included)."""
    keygen = resolve_trusted_binary("ssh-keygen")
    keys: list[HostKey] = []
    for path in target.known_hosts_files:
        if not path.is_absolute() or not os.path.isfile(path):
            continue
        res = _run([keygen, "-F", name, "-f", str(path)])
        if res.returncode not in (0, 1):
            raise SetupCheckError(f"ssh-keygen could not search {path} for the NAS host key.")
        keys.extend(_parse_keys(res.stdout))
    return keys


def _scan_keys(target: SshTarget) -> list[HostKey]:
    """Ask the host for its public keys once; an unreachable host yields no keys."""
    cmd = [resolve_trusted_binary("ssh-keyscan"), "-T", "10", "-p", str(target.port)]
    cmd += ["-t", "ed25519,ecdsa,rsa", "--", target.hostname]
    try:
        res = _run(cmd, timeout=_SCAN_TIMEOUT_SECONDS)
    except SetupCheckError:
        return []
    return [key for key in _parse_keys(res.stdout) if key.key_type in _KEY_FILES]


def _known_hosts_line(target: SshTarget, key: HostKey) -> str:
    return f"{target.known_hosts_name} {key.key_type} {key.blob}"


def _fingerprint(line: str) -> str:
    """SHA256 fingerprint of exactly the key in `line`."""
    cmd = [resolve_trusted_binary("ssh-keygen"), "-l", "-E", "sha256", "-f", "-"]
    res = _run(cmd, input_text=line + "\n")
    match = _FINGERPRINT_RE.search(res.stdout)
    if res.returncode != 0 or match is None:
        raise SetupCheckError("ssh-keygen could not compute the host key fingerprint.")
    return match.group(0)


def _matches(keys: list[HostKey], others: list[HostKey]) -> list[HostKey]:
    return [key for key in keys if any(key.same_key(other) for other in others)]


def _fingerprint_or_note(line: str) -> str:
    """Fingerprint for an error message; a tool failure must not hide the mismatch itself."""
    try:
        return _fingerprint(line)
    except SetupCheckError:
        return "(fingerprint unavailable)"


def _mismatch_error(target: SshTarget, scanned: list[HostKey], reason: str) -> HostKeyMismatchError:
    shown = "\n".join(
        f"    {key.key_type} {_fingerprint_or_note(_known_hosts_line(target, key))}"
        for key in scanned
    )
    return HostKeyMismatchError(
        f"{reason}\n"
        f"  Host: {target.known_hosts_name}\n"
        f"  Keys the host presents now:\n{shown}\n"
        "  This can mean the NAS was reinstalled, or that another machine is answering in its\n"
        "  place. Setup stopped; the recorded key was kept and no configuration was written.\n"
        "  If you are sure the new key is right, remove the old one with:\n"
        f"    ssh-keygen -R '{target.known_hosts_name}'"
    )


def _is_known(target: SshTarget, *, unattended: bool) -> tuple[bool, list[HostKey]]:
    """Return (key already known, scanned keys); raise when the recorded key conflicts."""
    recorded = _recorded_keys(target, target.known_hosts_name)
    if any(key.marker == "@cert-authority" for key in recorded):
        return True, []  # Only ssh itself can validate a host certificate.
    revoked = [key for key in recorded if key.marker == "@revoked"]
    trusted = [key for key in recorded if not key.marker]
    portless: list[HostKey] = []
    if not trusted and target.known_hosts_name == f"[{target.hostname}]:{target.port}":
        # ssh also accepts a matching key that is recorded without the port.
        portless = [k for k in _recorded_keys(target, target.hostname) if not k.marker]
    if unattended and not (recorded or portless):
        return False, []
    scanned = _scan_keys(target)
    if bad := _matches(scanned, revoked):
        raise _mismatch_error(target, bad, "The NAS host key is marked as revoked in known_hosts.")
    if _matches(scanned, [*trusted, *portless]):
        return True, scanned
    if trusted and scanned:
        raise _mismatch_error(
            target, scanned, "A different NAS host key is already recorded in known_hosts."
        )
    # A recorded key that could not be compared is left to ssh's own strict check.
    return bool(trusted), scanned


def _needs_leading_newline(pinned: PinnedDir, name: str) -> bool:
    if pinned.lstat(name) is None:
        return False
    with pinned.open_bytes(name) as handle:
        if handle.seek(0, os.SEEK_END) == 0:
            return False
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) != b"\n"


def _writable_known_hosts(target: SshTarget) -> Path:
    """First absolute, non-`/dev/null` known_hosts path; else `~/.ssh/known_hosts`."""
    for path in target.known_hosts_files:
        if path.is_absolute() and str(path) != os.devnull:
            return path
    return Path(os.path.expanduser("~/.ssh/known_hosts"))


def _append_known_host(target: SshTarget, line: str) -> Path:
    path = _writable_known_hosts(target)
    try:
        with PinnedDir(path.parent, create=True, mode=0o700) as pinned:
            prefix = "\n" if _needs_leading_newline(pinned, path.name) else ""
            return pinned.append_line(path.name, prefix + line)
    except (UnsafePathError, OSError):
        raise SetupCheckError(
            f"{path} cannot be edited safely (for example, it is a symbolic link), so the key "
            f"was not added. Add this line to it yourself, then retry:\n{line}"
        ) from None


def check_host_key(cfg: AppConfig, emit: Emit, confirm: Confirm | None) -> None:
    """Require a known NAS host key; add an unknown one only after the user types `yes`.

    `confirm` is None for unattended setup, where an unknown key is always an error.
    """
    target = resolve_ssh_target(cfg, emit)
    known, scanned = _is_known(target, unattended=confirm is None)
    if known:
        return
    if confirm is None:
        raise SetupCheckError(
            f"The NAS host key for {target.known_hosts_name} is not in known_hosts. It is never "
            "added automatically. Run 'cas setup' in Terminal, or add the verified key yourself."
        )
    if not scanned:
        raise SetupCheckError(
            f"Could not read the host key of {target.hostname} on port {target.port}. Check the "
            "NAS host and port. If the NAS is reached through a jump host, connect once with ssh "
            "by hand to record its key."
        )
    key = min(scanned, key=lambda k: list(_KEY_FILES).index(k.key_type))
    line = _known_hosts_line(target, key)
    emit(
        f"The host key of {target.known_hosts_name} is not known yet.\n"
        f"  Type:        {key.key_type}\n"
        f"  Fingerprint: {_fingerprint(line)}\n"
        "  Compare it with the fingerprint shown on the NAS itself, for example with:\n"
        f"    ssh-keygen -lf /etc/ssh/{_KEY_FILES[key.key_type]}"
    )
    answer = confirm("Does it match the one on the NAS? Type 'yes' to add this key: ")
    if answer.strip() != "yes":
        raise SetupCheckError("The host key was not confirmed, so it was not added.")
    emit(f"Added the NAS host key to {_append_known_host(target, line)}.")


# --------------------------------------------------------------------------- SSH and remote path


def _library_uuid(cfg: AppConfig) -> str:
    try:
        return str(verify_photos_library_schema(cfg.photos.library_path)["library_uuid"])
    except PermissionError:
        raise SetupCheckError(
            "macOS denied access to the Photos library. Allow Full Disk Access for your terminal "
            "in System Settings > Privacy & Security > Full Disk Access."
        ) from None
    except (CloudAlbumSyncError, OSError, sqlite3.Error) as exc:
        raise SetupCheckError(
            f"Could not read the Photos library: {terminal_safe_text(exc)}"
        ) from None


def _explain_ssh_failure(
    cfg: AppConfig, error: TransferError, last: subprocess.CompletedProcess[str] | None
) -> SetupCheckError:
    """Turn the last SSH result into a specific, printable error."""
    where = f"{cfg.nas.user}@{cfg.nas.host} (port {cfg.nas.port})"
    if last is not None and last.returncode == SSH_FAILURE_EXIT:
        stderr = last.stderr or ""
        if any(text in stderr.lower() for text in _HOST_KEY_REJECTED):
            return HostKeyMismatchError(
                f"ssh rejected the host key of {where}: it does not match known_hosts. "
                "Setup stopped and no configuration was written."
            )
        if classify_ssh_failure(stderr) == "auth_failed":
            return SetupCheckError(
                f"The NAS refused the login for {where}. Check the user name and that your SSH "
                "key is authorized on the NAS and loaded in ssh-agent."
            )
        return SetupCheckError(f"Could not connect to {where} with SSH.")
    if last is not None and last.returncode == 1 and str(last.args[-1]).startswith("test "):
        return SetupCheckError(f"The remote path {cfg.nas.remote_path} does not exist on the NAS.")
    return SetupCheckError(terminal_safe_text(error))


def check_remote_path(cfg: AppConfig) -> None:
    """Check SSH access, the remote directory, and its library marker without changing them."""
    library_uuid = _library_uuid(cfg)
    last: subprocess.CompletedProcess[str] | None = None

    def recording_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal last
        last = subprocess.run(cmd, **kwargs)
        return last

    try:
        verify_remote_library_marker(cfg, library_uuid, dry_run=True, runner=recording_runner)
    except TransferError as exc:
        raise _explain_ssh_failure(cfg, exc, last) from None
    except subprocess.TimeoutExpired:
        raise SetupCheckError("The SSH connection to the NAS timed out.") from None
    except (CloudAlbumSyncError, OSError, ValueError) as exc:
        raise SetupCheckError(f"The SSH check failed: {terminal_safe_text(exc)}") from None


def check_nas(cfg: AppConfig, emit: Emit, confirm: Confirm | None) -> None:
    """Run every NAS check in order: host key, SSH access, remote path, library marker."""
    check_host_key(cfg, emit, confirm)
    check_remote_path(cfg)
    emit("NAS check: the host key, SSH access and remote path are OK.")


# --------------------------------------------------------------------------- Immich


def _is_external(item: dict[str, Any]) -> bool:
    return item.get("libraryId") is not None or bool(item.get("isExternal"))


def _sample_items(cfg: AppConfig, api_key: str) -> list[dict[str, Any]]:
    try:
        with ImmichClient(
            cfg.immich.url, api_key, timeout_seconds=cfg.immich.request_timeout_seconds
        ) as client:
            # Not filtered by path: assets outside external_root are what reveals a wrong root.
            items = client.search_external_assets(size=IMMICH_SAMPLE_SIZE).items
    except ImmichApiError as exc:
        # HTTP library errors can quote a rejected header value, so remove the key itself.
        text = terminal_safe_text(str(exc).replace(api_key, "<REDACTED>"))
        raise SetupCheckError(f"The Immich check failed: {text}") from None
    except (httpx.InvalidURL, TypeError, ValueError):
        raise SetupCheckError(
            "The Immich check failed: the URL, API key or server response is not usable."
        ) from None
    return items


def _export_match_note(cfg: AppConfig, under_root: list[str]) -> str:
    """Describe the export.db match rate; empty before the first sync."""
    export_db = cfg.state_dir / "export.db"
    if not export_db.exists():
        return ""
    try:
        index = ExportDbPathIndex.from_export_db(export_db, cfg.spool.dir)
    except ImmichApiError:
        return " export.db could not be read, so its match rate is not shown."
    matched = sum(1 for path in under_root if index.resolve(path, cfg.immich.external_root))
    return f" {matched} of {len(under_root)} of those match export.db."


def check_immich_path(cfg: AppConfig, api_key: str) -> ImmichPathResult:
    """Compare a sample of Immich asset paths with `external_root`.

    The sample can include normal uploads, so a partial match is fine; only zero is a mismatch.
    """
    root = cfg.immich.external_root
    items = _sample_items(cfg, api_key)
    paths = [str(item.get("originalPath") or "") for item in items]
    if not paths:
        return ImmichPathResult(
            "unverified",
            "Immich path check: unverified. Immich returned no assets, so external_root could "
            "not be compared. This is normal before the first library scan.",
        )
    under_root = [path for path in paths if strip_external_root(path, root) is not None]
    shown_root = terminal_safe_text(root)
    if not under_root and not any(_is_external(item) for item in items):
        return ImmichPathResult(
            "unverified",
            "Immich path check: unverified. Only non-external uploads appeared in the first "
            "sample, so external_root could not be compared. This is normal before the first "
            "External Library scan.",
        )
    if not under_root:
        example = terminal_safe_text(paths[0])[:_MAX_SHOWN_PATH]
        return ImmichPathResult(
            "mismatch",
            f"Immich path check: mismatch. None of the {len(paths)} sampled assets are under "
            f"{shown_root}. Example path in Immich: {example}",
        )
    return ImmichPathResult(
        "verified",
        f"Immich path check: verified. {len(under_root)} of {len(paths)} sampled assets are "
        f"under {shown_root}.{_export_match_note(cfg, under_root)}",
    )
