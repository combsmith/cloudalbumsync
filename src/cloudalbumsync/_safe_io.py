"""Directory-anchored safe I/O, bounded readers, and operand validators.

Adapted from CloudAlbumSync's CombSmith reference architecture:
- Uses `dir_fd` + `O_NOFOLLOW` + `O_DIRECTORY` + `O_CLOEXEC` to resist CWE-367 races.
- Opens reads non-blocking (`O_NONBLOCK`) to defeat FIFO hangs, enforces regular
  files with `st_nlink == 1` and current-user ownership, and clears `O_NONBLOCK`.
- Uses Darwin `F_FULLFSYNC` (falling back to `os.fsync`) and fsyncs parent dir fd.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import ipaddress
import json
import math
import os
import re
import stat
import sys
import urllib.parse
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import IO, Any

from .exceptions import UnsafePathError

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_DIR_SEARCH = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
_SYMLINK_ERRNOS = frozenset({errno.ELOOP, errno.EMLINK, errno.ENOTDIR})
_F_FULLFSYNC = getattr(fcntl, "F_FULLFSYNC", None)

DEFAULT_MAX_LINE_BYTES = 1 << 20  # 1 MiB
DEFAULT_TRUSTED_BIN_DIRS: tuple[str, ...] = (
    "/usr/bin",
    "/bin",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)

_SSH_USER_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,63}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
    r"(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*$"
)
_REMOTE_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


def _check_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or os.sep in name or "\x00" in name:
        raise UnsafePathError(f"Invalid single path component: {name!r}")


def _flush_and_sync_fd(fd: int) -> None:
    if sys.platform == "darwin" and _F_FULLFSYNC is not None:
        try:
            fcntl.fcntl(fd, _F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def _open_dir_at(parent_fd: int, name: str, create: bool, mode: int, display: Path) -> int:
    _check_name(name)
    flags = _O_DIR_SEARCH | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
    try:
        try:
            return os.open(name, flags, dir_fd=parent_fd)
        except FileNotFoundError:
            if not create:
                raise
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, mode, dir_fd=parent_fd)
            return os.open(name, flags, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in _SYMLINK_ERRNOS:
            raise UnsafePathError(f"Refusing symlinked or non-directory path: {display}") from exc
        raise


class PinnedDir:
    """POSIX directory handle pinned component-by-component with `O_NOFOLLOW`."""

    def __init__(self, path: str | Path, *, create: bool = False, mode: int = 0o700) -> None:
        raw = Path(path)
        if not raw.is_absolute():
            raise UnsafePathError(f"PinnedDir path must be absolute: {raw}")
        self.path = raw
        self.fd: int | None = self._open_chain(raw, create=create, mode=mode)

    @classmethod
    def _from_fd(cls, path: Path, fd: int) -> PinnedDir:
        obj = cls.__new__(cls)
        obj.path = path
        obj.fd = fd
        return obj

    @staticmethod
    def _open_chain(path: Path, *, create: bool, mode: int) -> int:
        flags = _O_DIR_SEARCH | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC
        parts = path.parts
        fd = os.open(parts[0], flags)
        try:
            for name in parts[1:]:
                nxt = _open_dir_at(fd, name, create, mode, path)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _require_fd(self) -> int:
        if self.fd is None:
            raise UnsafePathError(f"PinnedDir is already closed: {self.path}")
        return self.fd

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> PinnedDir:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def subdir(self, name: str, *, create: bool = False, mode: int = 0o700) -> PinnedDir:
        dir_fd = self._require_fd()
        child_fd = _open_dir_at(dir_fd, name, create, mode, self.path / name)
        return PinnedDir._from_fd(self.path / name, child_fd)

    def lstat(self, name: str) -> os.stat_result | None:
        _check_name(name)
        dir_fd = self._require_fd()
        try:
            return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def listdir(self) -> list[str]:
        dir_fd = self._require_fd()
        read_fd = os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC, dir_fd=dir_fd)
        try:
            return sorted(os.listdir(read_fd))
        finally:
            os.close(read_fd)

    def unlink(self, name: str, *, missing_ok: bool = True) -> None:
        _check_name(name)
        dir_fd = self._require_fd()
        try:
            os.unlink(name, dir_fd=dir_fd)
        except FileNotFoundError:
            if not missing_ok:
                raise

    def unlink_if_matches(self, name: str, matches: Callable[[os.stat_result], bool]) -> bool:
        """Atomically claim `name` by rename, then unlink it only if the claimed inode matches.

        A concurrent replacement can no longer be deleted: the entry is moved aside first and
        the check runs on the claimed inode. A non-matching claim is restored without clobbering.
        """
        _check_name(name)
        dir_fd = self._require_fd()
        # Bounded, media-name-independent claim basename (long filenames hit NAME_MAX).
        claim = f".cas-claim-{os.getpid()}-{uuid.uuid4().hex}.tmp"  # `.*.tmp` is rsync-excluded
        try:
            os.rename(name, claim, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        try:
            st = os.lstat(claim, dir_fd=dir_fd)
            keep = not (stat.S_ISREG(st.st_mode) and matches(st))
        except BaseException:
            keep = True
        if not keep:
            os.unlink(claim, dir_fd=dir_fd)
            return True
        try:
            os.link(claim, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
        except FileExistsError as exc:
            # A writer recreated `name`; the claim holds the only copy of the original, keep it.
            raise UnsafePathError(
                f"Cannot restore {self.path / name}: path re-created concurrently; "
                f"preserved original as {self.path / claim}"
            ) from exc
        os.unlink(claim, dir_fd=dir_fd)
        return False

    def rmdir(self, name: str) -> None:
        _check_name(name)
        dir_fd = self._require_fd()
        os.rmdir(name, dir_fd=dir_fd)

    def open_text(
        self,
        name: str,
        *,
        encoding: str = "utf-8",
        check_owner: bool = True,
        check_nlink: bool = True,
    ) -> IO[str]:
        """Open a single regular file safely without following symlinks or blocking on FIFOs."""
        fd = self._open_regular_fd(name, check_owner=check_owner, check_nlink=check_nlink)
        try:
            return os.fdopen(fd, "r", encoding=encoding)
        except BaseException:
            os.close(fd)
            raise

    def open_bytes(
        self,
        name: str,
        *,
        check_owner: bool = True,
        check_nlink: bool = True,
    ) -> IO[bytes]:
        """Open a single regular file for raw binary reads (no decoding), as `open_text` does."""
        fd = self._open_regular_fd(name, check_owner=check_owner, check_nlink=check_nlink)
        try:
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def _open_regular_fd(self, name: str, *, check_owner: bool, check_nlink: bool) -> int:
        _check_name(name)
        dir_fd = self._require_fd()
        flags = os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafePathError(f"Refusing symlinked file: {self.path / name}") from exc
            raise
        try:
            st = os.fstat(fd)
            _validate_opened_regular_file(
                st,
                self.path / name,
                check_owner=check_owner,
                check_nlink=check_nlink,
            )
            if _O_NONBLOCK:
                os.set_blocking(fd, True)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read_text(self, name: str, *, encoding: str = "utf-8", max_bytes: int | None = None) -> str:
        """Read a whole file; with `max_bytes`, raise `ValueError` if it is larger."""
        with self.open_text(name, encoding=encoding) as handle:
            if max_bytes is None:
                return handle.read()
            text = handle.read(max_bytes + 1)
        if len(text.encode(encoding)) > max_bytes:
            raise ValueError(f"file is too large (> {max_bytes} bytes)")
        return text

    def write_atomic(
        self,
        name: str,
        content: str | Callable[[IO[str]], Any],
        *,
        mode: int = 0o600,
    ) -> Path:
        """Write via exclusive temp sibling, sync file, atomic replace, and sync dir fd."""
        _check_name(name)
        dir_fd = self._require_fd()
        tmp_name = f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
        fd = os.open(tmp_name, flags, mode & 0o666, dir_fd=dir_fd)
        try:
            try:
                os.fchmod(fd, mode & 0o666)
                with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
                    if callable(content):
                        content(handle)
                    else:
                        handle.write(content)
                    handle.flush()
                    _flush_and_sync_fd(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            sync_fd = os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC, dir_fd=dir_fd)
            try:
                os.fsync(sync_fd)
            finally:
                os.close(sync_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        return self.path / name

    def symlink(self, target: Path, name: str, *, replace: bool = False) -> Path:
        """Create a symlink; an existing entry is replaced atomically only when `replace` is set."""
        _check_name(name)
        dir_fd = self._require_fd()
        if not replace:
            os.symlink(target, name, dir_fd=dir_fd)
            return self.path / name
        tmp_name = f".{name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        os.symlink(target, tmp_name, dir_fd=dir_fd)
        try:
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        return self.path / name

    def append_line(self, name: str, line: str, *, mode: int = 0o600) -> Path:
        """Append one UTF-8 line to an owner-only regular file without following symlinks."""
        _check_name(name)
        dir_fd = self._require_fd()
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK
        try:
            fd = os.open(name, flags, mode & 0o600, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise UnsafePathError(
                    f"Refusing symlinked append target: {self.path / name}"
                ) from exc
            raise
        try:
            st = os.fstat(fd)
            _validate_opened_regular_file(st, self.path / name, check_owner=True, check_nlink=True)
            if _O_NONBLOCK:
                os.set_blocking(fd, True)
            os.fchmod(fd, st.st_mode & 0o600)
            payload = (line if line.endswith("\n") else line + "\n").encode("utf-8")
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "append made no progress")
                view = view[written:]
            _flush_and_sync_fd(fd)
        finally:
            os.close(fd)
        sync_fd = os.open(".", os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC, dir_fd=dir_fd)
        try:
            os.fsync(sync_fd)
        finally:
            os.close(sync_fd)
        return self.path / name


def _validate_opened_regular_file(
    st: os.stat_result,
    display: Path,
    *,
    check_owner: bool,
    check_nlink: bool,
) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePathError(f"Refusing non-regular file: {display}")
    if check_nlink and st.st_nlink != 1:
        raise UnsafePathError(f"Refusing hardlinked file (nlink={st.st_nlink}): {display}")
    if check_owner and st.st_uid != os.getuid():
        raise UnsafePathError(f"Refusing file owned by uid {st.st_uid}: {display}")


def bounded_iter_jsonl(
    stream: IO[str],
    *,
    max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
    source: str = "<stream>",
) -> Iterator[dict[str, Any]]:
    """Yield decoded JSON objects from a stream while capping per-line memory."""
    if max_line_bytes <= 0:
        raise ValueError("max_line_bytes must be positive")
    line_no = 0
    while True:
        raw = stream.readline(max_line_bytes + 1)
        if raw == "":
            break
        line_no += 1
        if len(raw.encode("utf-8")) > max_line_bytes:
            raise ValueError(f"{source}:{line_no} exceeded max line size ({max_line_bytes} bytes)")
        if raw.endswith("\n") is False and len(raw) == max_line_bytes + 1:
            raise ValueError(f"{source}:{line_no} exceeded max line size ({max_line_bytes} bytes)")
        stripped = raw.strip()
        if not stripped:
            continue
        parsed = json.loads(stripped)
        if not isinstance(parsed, dict):
            raise ValueError(f"{source}:{line_no} must be a JSON object")
        yield parsed


def is_count(value: object) -> bool:
    """True for a non-negative JSON integer (booleans excluded)."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_timestamp(value: object) -> bool:
    """True for a finite JSON number that fits a float (booleans excluded)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_ssh_user(user: str) -> str:
    """Validate an SSH username against option injection (leading `-`) and metacharacters."""
    if not user or user.startswith("-") or not _SSH_USER_RE.fullmatch(user):
        raise UnsafePathError(f"Invalid SSH user: {user!r}")
    return user


def validate_ssh_host(host: str) -> str:
    """Validate an SSH host (RFC 1123 hostname, IPv4, or bracketed/bare IPv6)."""
    if not host or host.startswith("-") or any(c.isspace() for c in host) or "@" in host:
        raise UnsafePathError(f"Invalid SSH host: {host!r}")
    bare = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ipaddress.ip_address(bare)
        return host
    except ValueError:
        pass
    if ":" in host or not _HOSTNAME_RE.fullmatch(host):
        raise UnsafePathError(f"Invalid SSH host: {host!r}")
    return host


def validate_remote_posix_path(path: str) -> str:
    """Validate an absolute POSIX remote path without traversal or shell metacharacters."""
    if not _REMOTE_PATH_RE.fullmatch(path):
        raise UnsafePathError(f"Invalid remote POSIX path: {path!r}")
    pure = PurePosixPath(path)
    if not pure.is_absolute() or ".." in pure.parts:
        raise UnsafePathError(f"Remote path must be absolute without '..': {path!r}")
    return str(pure)


def sqlite_ro_uri(db_path: Path) -> str:
    """Build a properly escaped SQLite read-only URI (`?mode=ro`)."""
    resolved = db_path.resolve()
    quoted = urllib.parse.quote(os.fsdecode(resolved), safe="/")
    return f"file:{quoted}?mode=ro"


def verify_owner_only_file(
    path: Path,
    *,
    allow_root: bool = True,
    require_private: bool = False,
) -> Path:
    """Verify a config/secret/helper file is a non-symlink regular file with safe permissions."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError(f"Refusing symlinked sensitive file: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise UnsafePathError(f"Refusing non-regular sensitive file: {path}")
    allowed_uids = {os.getuid(), 0} if allow_root else {os.getuid()}
    if st.st_uid not in allowed_uids:
        raise UnsafePathError(f"Refusing file owned by unexpected uid {st.st_uid}: {path}")
    mask = 0o077 if require_private else 0o022
    if st.st_mode & mask:
        label = (
            "non-private (group/other accessible)" if require_private else "group/world-writable"
        )
        raise UnsafePathError(f"Refusing {label} file ({oct(st.st_mode & 0o777)}): {path}")
    return path


def osxphotos_extra_dirs() -> tuple[Path, ...]:
    """Per-user install directory used by `pipx install osxphotos` (still ownership-checked)."""
    return (Path.home() / ".local" / "bin",)


def resolve_trusted_binary(
    name: str,
    *,
    extra_dirs: Iterable[str | Path] = (),
) -> str:
    """Locate an executable only inside trusted root/owner-only directories."""
    _check_name(name)
    pipx_dirs = osxphotos_extra_dirs() if name == "osxphotos" else ()
    candidates = [*extra_dirs, *DEFAULT_TRUSTED_BIN_DIRS, *pipx_dirs]
    for raw_dir in candidates:
        directory = Path(raw_dir)
        if not directory.is_absolute():
            continue
        candidate = directory / name
        try:
            dir_st = os.lstat(directory)
            if not stat.S_ISDIR(dir_st.st_mode) or (dir_st.st_mode & 0o022):
                continue
            st = os.lstat(candidate)
        except OSError:
            continue
        if (
            stat.S_ISREG(st.st_mode)
            and os.access(candidate, os.X_OK)
            and st.st_uid in (0, os.getuid())
            and not (st.st_mode & 0o022)
        ):
            return str(candidate)
        if stat.S_ISLNK(st.st_mode) and os.access(candidate, os.X_OK):
            resolved = candidate.resolve()
            if resolved.is_file():
                rst = os.lstat(resolved)
                if rst.st_uid in (0, os.getuid()) and not (rst.st_mode & 0o022):
                    return str(candidate)
    raise UnsafePathError(f"Trusted executable not found: {name}")
