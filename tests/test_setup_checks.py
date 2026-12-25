"""Tests for the live NAS and Immich checks that `cas setup` runs before writing files."""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from cloudalbumsync import immich, setup_checks, setup_wizard, transfer
from cloudalbumsync.cli import main
from cloudalbumsync.config import load_config
from cloudalbumsync.credentials import ENV_API_KEY, read_stored_api_key
from cloudalbumsync.exceptions import CanaryFailedError, CloudAlbumSyncError, TCCPermissionError
from cloudalbumsync.setup_checks import HostKeyMismatchError, SetupCheckError
from cloudalbumsync.setup_wizard import SetupCancelledError, SetupIO, run_setup

SENTINEL = "sentinel-value-must-never-leak-" + "x7q"
LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
OTHER_UUID = "BBBBBBBB-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
ASSET_UUID = "11111111-1111-4111-8111-111111111111"
HOST = "nas.lan.test"
ROOT = "/ext/photos"
ED_KEY = "ssh-ed25519 " + "A" * 40
ED_OTHER = "ssh-ed25519 " + "B" * 40
RSA_KEY = "ssh-rsa " + "C" * 40


def _fingerprint(line: str) -> str:
    """Deterministic fake SHA256 fingerprint for the key blob in a known_hosts line."""
    return "SHA256:" + (line.split()[-1][:1] * 43)


class FakeSsh:
    """Replays ssh, ssh-keygen and ssh-keyscan; `ssh-keygen -F` reads the real temp file."""

    def __init__(self, known_hosts: Path) -> None:
        self.known_hosts = known_hosts
        self.config_lines = [f"hostname {HOST}", "port 22"]
        self.scanned = [RSA_KEY, ED_KEY]
        self.marker: str | None = None
        self.marker_error = "cat: No such file or directory"
        self.test_result: tuple[int, str] = (0, "")
        self.raises: dict[str, BaseException] = {}
        self.returncodes: dict[str, int] = {}
        self.fingerprint_output: str | None = None
        self.calls: list[list[str]] = []

    def tool_calls(self, name: str) -> list[list[str]]:
        return [c for c in self.calls if self._kind(c) == name]

    @staticmethod
    def _kind(cmd: list[str]) -> str:
        name = Path(cmd[0]).name
        if name == "ssh":
            return "ssh-G" if "-G" in cmd else "ssh"
        if name == "ssh-keygen":
            return "lookup" if "-F" in cmd else "fingerprint"
        return name

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        kind = self._kind(cmd)
        if kind in self.raises:
            raise self.raises[kind]
        if kind in self.returncodes:
            return subprocess.CompletedProcess(cmd, self.returncodes[kind], "", "bad\x1b[2J thing")
        rc, out, err = getattr(self, "_" + kind.replace("-", "_"))(cmd, kwargs)
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def _ssh_G(self, cmd: list[str], kwargs: dict[str, Any]) -> tuple[int, str, str]:
        lines = [*self.config_lines, f"userknownhostsfile {self.known_hosts}"]
        return 0, "\n".join(lines) + "\n", ""

    def _lookup(self, cmd: list[str], kwargs: dict[str, Any]) -> tuple[int, str, str]:
        name = cmd[cmd.index("-F") + 1]
        found = []
        for line in Path(cmd[cmd.index("-f") + 1]).read_text(encoding="utf-8").splitlines():
            fields = line.split()
            if name in fields[:2]:
                found += [f"# Host {name} found: line 1 ", line]
        return (0 if found else 1), "\n".join(found), ""

    def _ssh_keyscan(self, cmd: list[str], kwargs: dict[str, Any]) -> tuple[int, str, str]:
        return 0, "\n".join(["# banner", "", *(f"{cmd[-1]} {k}" for k in self.scanned)]), ""

    def _fingerprint(self, cmd: list[str], kwargs: dict[str, Any]) -> tuple[int, str, str]:
        out = f"256 {_fingerprint(kwargs['input'])} host (KEY)\n"
        return 0, out if self.fingerprint_output is None else self.fingerprint_output, ""

    def _ssh(self, cmd: list[str], kwargs: dict[str, Any]) -> tuple[int, str, str]:
        remote = cmd[-1]
        if remote.startswith("test "):
            return self.test_result[0], "", self.test_result[1]
        if remote.startswith("readlink "):
            return 0, f"{remote.rsplit(' ', 1)[-1]}\n", ""
        if remote.startswith("find "):
            return 0, "", ""
        assert remote.startswith("cat "), f"unexpected remote command: {remote}"
        if self.marker is None:
            return 1, "", self.marker_error
        return 0, self.marker, ""


class FakeImmich:
    def __init__(self) -> None:
        self.paths: list[Any] = [f"{ROOT}/2026/a_11111111.jpg", "/data/upload/b.jpg"]
        self.status = 200
        self.library_id: str | None = "lib-1"
        self.error: Exception | None = None
        self.keys: list[str] = []
        self.sizes: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/server/version":
            return httpx.Response(404)
        self.keys.append(request.headers["x-api-key"])
        self.sizes.append(json.loads(request.content)["size"])
        if self.error is not None:
            raise self.error
        items = [
            {"id": str(i), "originalPath": p, "libraryId": self.library_id}
            for i, p in enumerate(self.paths)
        ]
        return httpx.Response(self.status, json={"assets": {"items": items}})


class Env:
    """One temporary setup environment with scripted answers and fake NAS/Immich."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.known_hosts = root / "dotssh" / "known_hosts"
        self.config = root / "cfg" / "config.yaml"
        self.secrets = root / "cfg" / "secrets.env"
        self.ssh = FakeSsh(self.known_hosts)
        self.immich = FakeImmich()
        self.lines: list[str] = []
        self.prompts: list[str] = []
        self.answers: list[str | BaseException] = []
        self.key_inputs: list[str] = []

    def record(self, *lines: str) -> None:
        self.known_hosts.parent.mkdir(exist_ok=True)
        self.known_hosts.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")

    def _input(self, prompt: str) -> str:
        self.prompts.append(prompt)
        assert self.answers, f"unexpected prompt: {prompt}"
        item = self.answers.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def io(self) -> SetupIO:
        return SetupIO(
            input_fn=self._input,
            secret_fn=lambda _prompt: self.key_inputs.pop(0),
            output_fn=self.lines.append,
            is_interactive=lambda: True,
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines + self.prompts)

    def field_answers(self, *, host: str = HOST, port: str = "22") -> list[str | BaseException]:
        return [
            str(self.root / "Photos Library.photoslibrary"),
            str(self.root / "state"),
            str(self.root / "spool"),
            host,
            "photos-sync",
            port,
            "/volume1/photos/cas",
            "https://immich.lan.test",
            ROOT,
            "y",
        ]

    def interactive(self, *after: str | BaseException, port: str = "22") -> int:
        self.answers = [*self.field_answers(port=port), *after]
        self.key_inputs = self.key_inputs or [SENTINEL]
        rc = run_setup(self.config, io=self.io())
        assert self.answers == []
        return rc

    def answers_file(self, *, port: int = 22) -> Path:
        path = self.root / "answers.yaml"
        data = {
            "state_dir": str(self.root / "state"),
            "spool": {"dir": str(self.root / "spool")},
            "photos": {"library_path": str(self.root / "Photos Library.photoslibrary")},
            "nas": {
                "host": HOST,
                "user": "photos-sync",
                "port": port,
                "remote_path": "/volume1/photos/cas",
            },
            "immich": {"url": "https://immich.lan.test", "external_root": ROOT},
            "immich_readonly_mount_confirmed": True,
        }
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        return path

    def unattended(self, *, port: int = 22) -> int:
        return run_setup(
            self.config,
            answers_path=self.answers_file(port=port),
            io=self.io(),
            environ={ENV_API_KEY: SENTINEL},
        )

    def assert_nothing_written(self) -> None:
        assert not self.config.exists()
        assert not self.secrets.exists()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    e = Env(tmp_path)
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    monkeypatch.setattr(setup_wizard, "detect_system_photo_library", lambda: None)
    monkeypatch.setattr(subprocess, "run", e.ssh)
    for module in (setup_checks, transfer):
        monkeypatch.setattr(module, "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        setup_checks, "verify_photos_library_schema", lambda path: {"library_uuid": LIB_UUID}
    )
    real_client = immich.ImmichClient
    monkeypatch.setattr(
        setup_checks,
        "ImmichClient",
        lambda *a, **kw: real_client(*a, **kw, transport=httpx.MockTransport(e.immich)),
    )
    monkeypatch.setattr("cloudalbumsync.immich.time.sleep", lambda _s: None)
    return e


# --------------------------------------------------------------------------- host key


def test_unknown_host_key_added_only_after_yes(env: Env) -> None:
    assert env.interactive("yes") == 0
    line = f"{HOST} {ED_KEY}"
    assert env.known_hosts.read_text(encoding="utf-8") == line + "\n"
    assert stat.S_IMODE(env.known_hosts.stat().st_mode) == 0o600
    # The fingerprint shown belongs to the key added, and the host was scanned once.
    assert _fingerprint(line) in env.text
    assert "NAS" in env.prompts[-1]
    assert len(env.ssh.tool_calls("ssh-keyscan")) == 1
    assert load_config(env.config).nas.host == HOST
    assert read_stored_api_key(env.secrets) == SENTINEL


@pytest.mark.parametrize("answer", ["y", "YES", "", "no", "yes please"])
def test_other_answers_add_no_host_key(env: Env, answer: str) -> None:
    with pytest.raises(SetupCancelledError):
        env.interactive(answer, "cancel")
    assert not env.known_hosts.exists()
    assert env.ssh.tool_calls("ssh") == []
    env.assert_nothing_written()


def test_append_keeps_existing_line_without_trailing_newline(env: Env) -> None:
    env.known_hosts.parent.mkdir()
    env.known_hosts.write_text(f"other.test {RSA_KEY}", encoding="utf-8")
    env.interactive("yes")
    assert env.known_hosts.read_text(encoding="utf-8").splitlines() == [
        f"other.test {RSA_KEY}",
        f"{HOST} {ED_KEY}",
    ]


@pytest.mark.parametrize("unattended", [False, True])
def test_different_recorded_key_stops_setup(env: Env, unattended: bool) -> None:
    env.record(f"{HOST} {ED_OTHER}")
    before = env.known_hosts.read_bytes()
    with pytest.raises(HostKeyMismatchError, match="different") as excinfo:
        env.unattended() if unattended else env.interactive()
    assert _fingerprint(ED_KEY) in str(excinfo.value)
    assert env.known_hosts.read_bytes() == before
    assert env.ssh.tool_calls("ssh") == []
    env.assert_nothing_written()


def test_mismatch_still_stops_when_fingerprint_fails(env: Env) -> None:
    env.record(f"{HOST} {ED_OTHER}")
    env.ssh.returncodes["fingerprint"] = 1
    with pytest.raises(HostKeyMismatchError, match="fingerprint unavailable"):
        env.interactive()
    env.assert_nothing_written()


def test_empty_known_hosts_file_is_appended_to(env: Env) -> None:
    env.record()
    env.interactive("yes")
    assert env.known_hosts.read_text(encoding="utf-8") == f"{HOST} {ED_KEY}\n"


def test_revoked_key_stops_setup(env: Env) -> None:
    env.record(f"@revoked {HOST} {ED_KEY}")
    with pytest.raises(HostKeyMismatchError, match="revoked"):
        env.interactive()
    env.assert_nothing_written()


def test_unattended_unknown_host_key_is_never_added(env: Env) -> None:
    with pytest.raises(SetupCheckError, match="known_hosts"):
        env.unattended()
    assert not env.known_hosts.exists()
    assert env.ssh.tool_calls("ssh-keyscan") == []
    env.assert_nothing_written()


def test_unattended_unknown_host_key_exits_nonzero(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    rc = main(["--config", str(env.config), "setup", "--answers", str(env.answers_file())])
    assert rc == 1
    captured = capsys.readouterr()
    assert "known_hosts" in captured.err
    assert SENTINEL not in captured.out + captured.err


def test_known_key_unattended_passes(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    assert env.unattended() == 0
    assert env.prompts == []
    assert load_config(env.config).nas.host == HOST


def test_certificate_authority_entry_is_left_to_ssh(env: Env) -> None:
    env.record(f"@cert-authority {HOST} {ED_OTHER}")
    assert env.unattended() == 0
    assert env.ssh.tool_calls("ssh-keyscan") == []


def test_recorded_key_with_failed_scan_is_left_to_ssh(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.raises["ssh-keyscan"] = subprocess.TimeoutExpired("ssh-keyscan", 1)
    assert env.unattended() == 0


def test_alias_is_scanned_by_real_name_and_nondefault_port(env: Env) -> None:
    env.ssh.config_lines = ["hostname real.lan.test", "port 2222", "ignored"]
    # Enter accepts the port from the SSH configuration, which becomes the default.
    assert env.interactive("yes", port="") == 0
    assert any("[2222]" in p for p in env.prompts)
    assert load_config(env.config).nas.port == 2222
    scan = env.ssh.tool_calls("ssh-keyscan")[0]
    assert scan[-1] == "real.lan.test"
    assert scan[scan.index("-p") + 1] == "2222"
    assert env.known_hosts.read_text(encoding="utf-8") == f"[real.lan.test]:2222 {ED_KEY}\n"


def test_host_key_alias_is_recorded_without_port(env: Env) -> None:
    env.ssh.config_lines += ["hostkeyalias my_nas"]
    env.interactive("yes", port="2222")
    assert env.known_hosts.read_text(encoding="utf-8") == f"my_nas {ED_KEY}\n"


def test_host_key_alias_with_leading_dash_is_rejected(env: Env) -> None:
    env.ssh.config_lines += ["hostkeyalias -evil"]
    with pytest.raises(SetupCheckError, match="HostKeyAlias"):
        env.unattended()


def test_dev_null_known_hosts_file_is_skipped_for_writes(env: Env) -> None:
    env.ssh.config_lines += [f"userknownhostsfile /dev/null {env.known_hosts}"]
    env.interactive("yes")
    assert env.known_hosts.read_text(encoding="utf-8") == f"{HOST} {ED_KEY}\n"


def test_port_from_ssh_config_is_noted_when_overridden(env: Env) -> None:
    env.ssh.config_lines = [f"hostname {HOST}", "port 2200"]
    env.record(f"[{HOST}]:2222 {ED_KEY}")
    env.unattended(port=2222)
    assert "2200" in env.text


def test_key_recorded_without_port_is_accepted_like_ssh_does(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    assert env.unattended(port=2222) == 0


def test_unmatched_key_recorded_without_port_is_unknown(env: Env) -> None:
    env.record(f"{HOST} {ED_OTHER}")
    with pytest.raises(SetupCheckError, match="not in known_hosts"):
        env.unattended(port=2222)
    assert env.interactive("yes", port="2222") == 0
    assert f"[{HOST}]:2222 {ED_KEY}" in env.known_hosts.read_text(encoding="utf-8")


def test_symlinked_known_hosts_prints_line_for_manual_add(env: Env) -> None:
    real = env.root / "dotfiles_known_hosts"
    real.write_text("", encoding="utf-8")
    env.known_hosts.parent.mkdir()
    env.known_hosts.symlink_to(real)
    with pytest.raises(SetupCancelledError):
        env.interactive("yes", "cancel")
    assert f"{HOST} {ED_KEY}" in env.text
    assert real.read_text(encoding="utf-8") == ""


def test_unreadable_host_key_scan_offers_menu(env: Env) -> None:
    env.ssh.scanned = ["ssh-unknown AAAA", "ssh-rsa not*base64"]
    with pytest.raises(SetupCancelledError):
        env.interactive("cancel")
    assert "Could not read the host key" in env.text


def test_missing_fingerprint_adds_nothing(env: Env) -> None:
    env.ssh.fingerprint_output = "garbage"
    with pytest.raises(SetupCancelledError):
        env.interactive("cancel")
    assert not env.known_hosts.exists()


@pytest.mark.parametrize(
    ("kind", "failure"),
    [
        ("ssh-G", 255),
        ("ssh-G", OSError("boom")),
        ("lookup", 255),
        ("lookup", subprocess.TimeoutExpired("ssh-keygen", 1)),
    ],
)
def test_ssh_tool_failures_fail_closed(env: Env, kind: str, failure: int | BaseException) -> None:
    env.record(f"{HOST} {ED_KEY}")
    if isinstance(failure, int):
        env.ssh.returncodes[kind] = failure
    else:
        env.ssh.raises[kind] = failure
    with pytest.raises(SetupCheckError) as excinfo:
        env.unattended()
    assert "\x1b" not in str(excinfo.value)
    # An unavailable `ssh -G` must not break the prompts either.
    with pytest.raises(SetupCancelledError):
        env.interactive("cancel")
    env.assert_nothing_written()


@pytest.mark.parametrize(
    "line", ["hostkeyalias bad,*", "port x", "port 0", "hostname -oProxyCommand=x"]
)
def test_unusable_ssh_config_values_rejected(env: Env, line: str) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.config_lines += [line]
    with pytest.raises(CloudAlbumSyncError):
        env.unattended()
    env.assert_nothing_written()


# --------------------------------------------------------------------------- SSH and remote path


def test_ssh_checks_are_strict_and_read_only(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.marker = json.dumps({"library_uuid": LIB_UUID})
    assert env.unattended() == 0
    calls = env.ssh.tool_calls("ssh")
    verbs = [c[-1].split()[0] for c in calls]
    assert verbs[:2] == ["test", "cat"]
    assert set(verbs) <= {"test", "cat", "readlink", "find"}
    for cmd in calls:
        assert "StrictHostKeyChecking=yes" in cmd
        assert "BatchMode=yes" in cmd
    assert not any("StrictHostKeyChecking=no" in arg for c in env.ssh.calls for arg in c)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ((1, ""), "does not exist"),
        ((255, "Permission denied (publickey)."), "refused the login"),
        ((255, "connect: Connection refused"), "Could not connect"),
        ((127, "test: not found"), "Remote NAS path unavailable"),
    ],
)
def test_failed_ssh_check_is_explained(env: Env, result: tuple[int, str], expected: str) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.test_result = result
    with pytest.raises(SetupCheckError, match=expected):
        env.unattended()
    env.assert_nothing_written()


def test_unreadable_marker_is_not_reported_as_missing_path(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.marker_error = "cat: Permission denied"
    with pytest.raises(SetupCheckError, match="Cannot read remote marker"):
        env.unattended()


def test_host_key_rejected_by_ssh_stops_setup(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.test_result = (255, "Host key verification failed.")
    with pytest.raises(HostKeyMismatchError):
        env.interactive()
    env.assert_nothing_written()


def test_ssh_timeout_is_a_failed_check(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.raises["ssh"] = subprocess.TimeoutExpired("ssh", 20)
    with pytest.raises(SetupCheckError, match="timed out"):
        env.unattended()


def test_path_of_another_library_is_refused(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.marker = json.dumps({"library_uuid": OTHER_UUID + "\x1b[2J"})
    with pytest.raises(SetupCheckError, match=OTHER_UUID) as excinfo:
        env.unattended()
    assert "\x1b" not in str(excinfo.value)
    env.assert_nothing_written()


def test_full_disk_access_error_shows_instructions_and_retries(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.record(f"{HOST} {ED_KEY}")
    outcomes: list[Exception | None] = [
        TCCPermissionError("Re-authorize in Full Disk Access."),
        PermissionError(1, "Operation not permitted"),
        CanaryFailedError("Photos.sqlite not found"),
        sqlite3.DatabaseError("file is not a database"),
        None,
    ]

    def fake_schema(path: Path) -> dict[str, Any]:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome
        return {"library_uuid": LIB_UUID}

    monkeypatch.setattr(setup_checks, "verify_photos_library_schema", fake_schema)
    assert env.interactive("retry", "r", "retry", "retry") == 0
    assert outcomes == []
    assert "Re-authorize in Full Disk Access." in env.text
    assert "Photos.sqlite not found" in env.text


# --------------------------------------------------------------------------- Immich


def test_immich_partial_match_is_verified(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    assert env.unattended() == 0
    assert "Immich path check: verified" in env.text
    assert "1 of 2" in env.text
    assert env.immich.keys == [SENTINEL]
    assert "export.db" not in env.text


def test_immich_without_assets_is_unverified_and_does_not_fail(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.immich.paths = []
    assert env.unattended() == 0
    assert "Immich path check: unverified" in env.text
    assert "Immich path check: verified" not in env.text
    assert env.config.exists()


def test_immich_only_non_external_uploads_is_unverified_not_mismatch(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.immich.library_id = None
    env.immich.paths = ["/data/upload/phone/a.jpg"]
    assert env.unattended() == 0
    assert "Immich path check: unverified" in env.text
    assert "non-external" in env.text
    assert env.config.exists()


def test_immich_mismatch_unattended_writes_nothing(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.immich.paths = ["/data/\x1b]0;pwned\x07other/a.jpg", None]
    with pytest.raises(SetupCheckError, match="mismatch") as excinfo:
        env.unattended()
    assert "/data/other/a.jpg" in str(excinfo.value)
    assert "\x1b" not in str(excinfo.value)
    env.assert_nothing_written()


def test_immich_match_rate_shown_when_export_db_exists(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    (env.root / "state").mkdir()
    db = env.root / "state" / "export.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.execute("INSERT INTO export_data VALUES (?, ?)", (ASSET_UUID, "2026/a_11111111.jpg"))
    conn.commit()
    conn.close()
    env.unattended()
    assert "1 of 1 of those match export.db" in env.text


def test_unreadable_export_db_does_not_fail_the_check(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    (env.root / "state").mkdir()
    (env.root / "state" / "export.db").write_text("not a database", encoding="utf-8")
    assert env.unattended() == 0
    assert "export.db could not be read" in env.text


def _http_status(fake: FakeImmich) -> None:
    fake.status = 401


def _transport_error(fake: FakeImmich) -> None:
    fake.error = httpx.LocalProtocolError(f"Illegal header value b'{SENTINEL}'")


def _bad_items(fake: FakeImmich) -> None:
    fake.error = ValueError(f"unexpected {SENTINEL}")


@pytest.mark.parametrize("break_it", [_http_status, _transport_error, _bad_items])
def test_immich_failure_never_shows_the_api_key(
    env: Env, break_it: Callable[[FakeImmich], None]
) -> None:
    env.record(f"{HOST} {ED_KEY}")
    break_it(env.immich)
    with pytest.raises(SetupCheckError, match="Immich") as excinfo:
        env.unattended()
    assert SENTINEL not in str(excinfo.value)
    assert SENTINEL not in env.text
    assert not any(SENTINEL in arg for cmd in env.ssh.calls for arg in cmd)
    env.assert_nothing_written()


def test_immich_check_skipped_outside_api_mode(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.config.parent.mkdir()
    env.config.write_text("immich: {mode: disabled}\n", encoding="utf-8")
    env.answers = ["y", *env.field_answers()]
    assert run_setup(env.config, io=env.io()) == 0
    assert env.immich.keys == []


# --------------------------------------------------------------------------- retry, save, cancel


def test_correcting_nas_settings_and_retrying(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}", f"[{HOST}]:2222 {ED_KEY}")
    env.ssh.test_result = (1, "")
    original = env._input

    def fix_path(prompt: str) -> str:
        if prompt.startswith("NAS remote path [/volume1/photos/cas]"):
            env.ssh.test_result = (0, "")
        return original(prompt)

    env._input = fix_path  # type: ignore[method-assign]
    # Edit re-asks library, host, user, port and path; an invalid library is re-asked.
    edit: list[str] = ["edit", str(env.root / "spool" / "x"), "", "", "2222", "/volume2/cas"]
    edit += [str(env.root / "Photos Library.photoslibrary"), "", "", "", ""]
    assert env.interactive("what", *edit) == 0
    cfg = load_config(env.config)
    assert (cfg.nas.port, cfg.nas.remote_path) == (2222, "/volume2/cas")


def test_correcting_immich_settings_and_key(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.immich.paths = ["/other/a.jpg"]
    env.key_inputs = ["first-value", SENTINEL]
    assert env.interactive("edit", "", "/other", "y") == 0
    assert load_config(env.config).immich.external_root == "/other"
    assert env.immich.keys == ["first-value", SENTINEL]
    assert read_stored_api_key(env.secrets) == SENTINEL


def test_save_anyway_needs_a_second_yes(env: Env) -> None:
    env.record(f"{HOST} {ED_KEY}")
    env.ssh.test_result = (255, "")
    env.immich.paths = ["/other/a.jpg"]
    assert env.interactive("save", "", "save", "yes", "s", "yes") == 0
    assert env.config.exists()
    assert "mismatch" in env.text


@pytest.mark.parametrize("stop", ["cancel", KeyboardInterrupt(), EOFError()])
def test_cancel_after_failed_check_writes_nothing(env: Env, stop: str | BaseException) -> None:
    env.immich.paths = ["/other/a.jpg"]
    with pytest.raises(SetupCancelledError) as excinfo:
        env.interactive("yes", stop)
    # A confirmed host key was added, so the message must not claim that nothing changed.
    assert "no files were changed" not in str(excinfo.value)
    assert "known_hosts" in str(excinfo.value)
    env.assert_nothing_written()


def test_api_key_never_in_interactive_output(env: Env) -> None:
    env.interactive("yes")
    assert SENTINEL not in env.text
