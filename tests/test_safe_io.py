from __future__ import annotations

import io
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cloudalbumsync._safe_io import (
    PinnedDir,
    bounded_iter_jsonl,
    resolve_trusted_binary,
    sqlite_ro_uri,
    validate_remote_posix_path,
    validate_ssh_host,
    validate_ssh_user,
    verify_owner_only_file,
)
from cloudalbumsync.exceptions import UnsafePathError


def test_pinned_dir_atomic_write_and_read(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    with PinnedDir(root, create=True) as pinned:
        written = pinned.write_atomic("state.json", '{"ok": true}\n', mode=0o600)
        assert written.exists()
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        assert pinned.read_text("state.json") == '{"ok": true}\n'
        assert pinned.listdir() == ["state.json"]
        pinned.append_line("log.jsonl", '{"n": 1}', mode=0o600)
        pinned.append_line("log.jsonl", '{"n": 2}', mode=0o600)
        assert len(pinned.read_text("log.jsonl").splitlines()) == 2
        pinned.unlink("state.json")
        assert pinned.lstat("state.json") is None


def test_pinned_dir_rejects_symlinks_and_hardlinks(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    target = root / "real.txt"
    target.write_text("secret", encoding="utf-8")
    link = root / "link.txt"
    link.symlink_to(target)
    hard = root / "hard.txt"
    os.link(target, hard)

    with PinnedDir(root) as pinned:
        with pytest.raises(UnsafePathError):
            pinned.open_text("link.txt")
        with pytest.raises(UnsafePathError):
            pinned.open_text("hard.txt")
        with pytest.raises(UnsafePathError):
            pinned.append_line("link.txt", "x")
        with pytest.raises(UnsafePathError):
            pinned.open_text("../escape.txt")

    symdir = root / "symdir"
    symdir.symlink_to(root)
    with pytest.raises(UnsafePathError):
        PinnedDir(symdir)
    with pytest.raises(UnsafePathError):
        PinnedDir(Path("relative/dir"))


def test_pinned_dir_rejects_fifo_and_closed_handle(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    fifo = root / "pipe"
    os.mkfifo(fifo)
    with PinnedDir(root) as pinned:
        with pytest.raises(UnsafePathError):
            pinned.open_text("pipe")
        child = pinned.subdir("sub", create=True)
        child.close()
        with pytest.raises(UnsafePathError):
            child.listdir()
    pinned.close()
    pinned.close()


def test_bounded_iter_jsonl_caps_line_bytes() -> None:
    stream = io.StringIO('{"a": 1}\n\n{"b": 2}\n')
    assert list(bounded_iter_jsonl(stream, max_line_bytes=64)) == [{"a": 1}, {"b": 2}]

    oversized = io.StringIO('{"x": "' + "a" * 80 + '"}\n')
    with pytest.raises(ValueError, match="exceeded max line size"):
        list(bounded_iter_jsonl(oversized, max_line_bytes=32, source="queue.jsonl"))

    not_obj = io.StringIO("[1, 2, 3]\n")
    with pytest.raises(ValueError, match="JSON object"):
        list(bounded_iter_jsonl(not_obj, max_line_bytes=64))


@pytest.mark.parametrize("user", ["photos", "sync_user-1", "a.b"])
def test_validate_ssh_user_accepts_valid(user: str) -> None:
    assert validate_ssh_user(user) == user


@pytest.mark.parametrize("user", ["", "-oProxyCommand=id", "bad user", "user@host", "a;id"])
def test_validate_ssh_user_rejects_injection(user: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_ssh_user(user)


@pytest.mark.parametrize(
    "host", ["nas.example.invalid", "192.0.2.10", "2001:db8::1", "[2001:db8::1]"]
)
def test_validate_ssh_host_accepts_valid(host: str) -> None:
    assert validate_ssh_host(host) == host


@pytest.mark.parametrize("host", ["", "-oProxyCommand=id", "bad host", "u@host", "host:22"])
def test_validate_ssh_host_rejects_injection(host: str) -> None:
    with pytest.raises(UnsafePathError):
        validate_ssh_host(host)


def test_validate_remote_posix_path() -> None:
    assert validate_remote_posix_path("/volume1/photos/cas") == "/volume1/photos/cas"
    for bad in ("relative/path", "/volume1/../etc", "/bad path/a", "/bad;cmd", "/a'b"):
        with pytest.raises(UnsafePathError):
            validate_remote_posix_path(bad)


def test_sqlite_ro_uri_escapes_special_chars(tmp_path: Path) -> None:
    special = tmp_path / "lib #1?50%" / "Photos.sqlite"
    uri = sqlite_ro_uri(special)
    assert uri.startswith("file:/")
    assert uri.endswith("?mode=ro")
    assert "%231%3F50%25" in uri


def test_verify_owner_only_file_and_trusted_binary(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    good = root / "cfg.yaml"
    good.write_text("ok: true\n", encoding="utf-8")
    os.chmod(good, 0o600)
    assert verify_owner_only_file(good) == good

    writable = SimpleNamespace(st_mode=stat.S_IFREG | 0o660, st_uid=os.getuid())
    with (
        patch("cloudalbumsync._safe_io.os.lstat", return_value=writable),
        pytest.raises(UnsafePathError),
    ):
        verify_owner_only_file(good)

    link = root / "cfg-link.yaml"
    link.symlink_to(good)
    with pytest.raises(UnsafePathError):
        verify_owner_only_file(link)

    bin_dir = root / "bin"
    bin_dir.mkdir(mode=0o700)
    script = bin_dir / "fake-tool"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(script, 0o700)
    assert resolve_trusted_binary("fake-tool", extra_dirs=(bin_dir,)) == str(script)

    with pytest.raises(UnsafePathError):
        resolve_trusted_binary("definitely-nonexistent-cas-tool")


def test_pinned_dir_open_bytes_returns_raw_bytes_and_rejects_unsafe(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    raw = b"\xef\xbb\xbfline\r\n\xff\x00"
    (root / "side.xmp").write_bytes(raw)
    (root / "link.xmp").symlink_to(root / "side.xmp")
    os.mkfifo(root / "pipe.xmp")
    with PinnedDir(root) as pinned:
        with pinned.open_bytes("side.xmp") as handle:
            assert handle.read() == raw
        with pytest.raises(UnsafePathError):
            pinned.open_bytes("link.xmp")
        with pytest.raises(UnsafePathError):
            pinned.open_bytes("pipe.xmp")
        with pytest.raises(UnsafePathError):
            pinned.open_bytes("../side.xmp")
