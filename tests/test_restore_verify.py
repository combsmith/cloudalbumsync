"""`cas restore --verify` against a fake NAS and a made-up Photos library (#133)."""

from __future__ import annotations

import json
import shlex
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync import cli
from cloudalbumsync.album_paths import AlbumPath
from cloudalbumsync.archive_manifest import (
    MANIFEST_NAME,
    ArchiveManifest,
    AssetMetadata,
    ManifestAsset,
    encode_manifest,
)
from cloudalbumsync.exceptions import (
    ArchiveManifestError,
    CanaryFailedError,
    CloudAlbumSyncError,
    MetadataBridgeError,
    RemoteLibraryMismatchError,
    TransferError,
)
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
)
from cloudalbumsync.remote_probe import READ_ONLY_PROGRAMS
from cloudalbumsync.remote_sample import MAX_REMOTE_COMMAND_BYTES
from cloudalbumsync.restore_check import RestoreReport
from cloudalbumsync.restore_verify import (
    VERIFY_BUDGET_SECONDS,
    VERIFY_CALL_TIMEOUT_SECONDS,
    verify_archive,
)
from cloudalbumsync.transfer import MARKER_FILENAME
from tests.photos_schema import create_photos_schema

LIBRARY = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
OTHER = "99999999-8888-4777-8666-555555555555"
HOST, USER, REMOTE = "nas.example.invalid", "photos-sync", "/volume1/photos"
CHANGED_AT = 1_700_000_000.0
Proc = subprocess.CompletedProcess[str]


def uid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def proc(rc: int = 0, out: str = "", err: str = "") -> Proc:
    return subprocess.CompletedProcess([], rc, out, err)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeNas:
    """Files by relpath. `before` runs ahead of each call and may return or raise its result."""

    def __init__(self, sizes: dict[str, int], manifest: str, clock: FakeClock) -> None:
        self.sizes = sizes
        self.contents = {
            MARKER_FILENAME: json.dumps({"library_uuid": LIBRARY}),
            MANIFEST_NAME: manifest,
        }
        self.clock = clock
        self.system = "Linux"
        self.before: Callable[[list[str]], Proc | None] = lambda _argv: None
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> Proc:
        assert kwargs["stdin"] is subprocess.DEVNULL
        argv = shlex.split(cmd[-1])
        self.calls.append(argv)
        self.timeouts.append(kwargs["timeout"])
        result = self.before(argv)
        if result is not None:
            return result
        if argv[0] == "test":
            return proc()
        if argv[0] == "uname":
            return proc(out=f"{self.system}\n")
        if argv[0] == "cat":
            content = self.contents.get(argv[1].rsplit("/", 1)[1])
            if content is None:
                return proc(1, err=f"cat: {argv[1]}: No such file or directory")
            return proc(out=content)
        assert argv[:4] == ["stat", "-c", "%s %n", "--"]
        return self.stat(argv[4:])

    def stat(self, paths: list[str]) -> Proc:
        out, err = "", ""
        for path in paths:
            size = self.sizes.get(path.removeprefix(f"{REMOTE}/"))
            if size is None:
                err += f"stat: cannot statx '{path}': No such file or directory\n"
            else:
                out += f"{size} {path}\n"
        return proc(1 if err else 0, out, err)

    @property
    def programs(self) -> list[str]:
        return [argv[0] for argv in self.calls]


class World:
    """One archive that matches its library, until a test changes a part of it."""

    def __init__(self, root: Path) -> None:
        self.assets = [self.asset(1), self.asset(2)]
        self.live = {uid(n): self.photo(n) for n in (1, 2)}
        self.clock = FakeClock()
        self.nas = FakeNas({}, "", self.clock)
        self.store_archive()
        self.photos_calls: list[dict[str, Any]] = []
        self.photos_result: Proc | Exception | None = None
        self.config = AppConfig(
            state_dir=root / "state",
            spool=SpoolConfig(dir=root / "spool"),
            nas=NasConfig(host=HOST, user=USER, remote_path=REMOTE),
            immich=ImmichConfig(mode="disabled"),
            photos=PhotosConfig(library_path=root / "Test.photoslibrary"),
        )
        database = self.config.photos.library_path / "database"
        database.mkdir(parents=True)
        with sqlite3.connect(database / "Photos.sqlite") as conn:
            create_photos_schema(conn)
            conn.execute("INSERT INTO Z_METADATA (Z_UUID) VALUES (?)", (LIBRARY,))
        conn.close()

    @staticmethod
    def asset(number: int, *relpaths: str, in_library: bool = True) -> ManifestAsset:
        return ManifestAsset(
            uuid=uid(number),
            relpaths=relpaths or (f"2026/{number}.heic", f"2026/{number}.heic.xmp"),
            apple_mod_ts=0.0,
            metadata_sig="sig",
            metadata=AssetMetadata((AlbumPath(("Trips",), "Alps"),), ("snow",), True),
            in_library=in_library,
        )

    @staticmethod
    def photo(number: int) -> dict[str, Any]:
        return {
            "uuid": uid(number),
            "original_filename": f"IMG_{number}.HEIC",
            "albums": ["Alps"],
            "album_paths": [["Trips", "Alps"]],
            "keywords": ["snow"],
            "favorite": True,
        }

    def store_archive(self, library: str = LIBRARY) -> None:
        """Put the manifest of `assets` and all files it lists on the NAS."""
        manifest = ArchiveManifest(library, CHANGED_AT, tuple(self.assets))
        self.nas.contents[MANIFEST_NAME] = encode_manifest(manifest).decode("ascii")
        self.nas.sizes = {rel: 100 for asset in self.assets for rel in asset.relpaths}

    def photos_runner(self, _cmd: list[str], **kwargs: Any) -> Proc:
        self.photos_calls.append(kwargs)
        if isinstance(self.photos_result, Exception):
            raise self.photos_result
        return self.photos_result or proc(out=json.dumps(self.live))

    def verify(self, config: AppConfig | None = None) -> RestoreReport:
        return verify_archive(
            config or self.config,
            runner=self.nas,
            photos_runner=self.photos_runner,
            clock=self.clock,
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    for module in ("transfer", "photos_jxa"):
        monkeypatch.setattr(
            f"cloudalbumsync.{module}.resolve_trusted_binary", lambda name: f"/usr/bin/{name}"
        )
    monkeypatch.setattr(
        "cloudalbumsync.photos_jxa.resolve_osxphotos_python", lambda _bin: "/usr/bin/python3"
    )
    built = World(tmp_path.resolve())
    yield built
    assert set(built.nas.programs) <= READ_ONLY_PROGRAMS


def files(report: RestoreReport) -> tuple[int, int, int]:
    result = report.files
    return result.recovered, len(result.missing), result.not_verified


# --- report --------------------------------------------------------------------------------------


def test_a_complete_archive_is_fully_recovered(world: World) -> None:
    report = world.verify()
    assert report.complete
    assert files(report) == (2, 0, 0)
    assert report.albums.percent == report.favorites.percent == 100
    assert not report.keywords.checked
    assert report.manifest_changed_at == CHANGED_AT
    assert not report.sandbox
    assert world.nas.programs == ["test", "cat", "cat", "uname", "stat"]


def test_a_missing_and_an_empty_file_are_missing(world: World) -> None:
    del world.nas.sizes["2026/1.heic"]
    world.nas.sizes["2026/2.heic.xmp"] = 0
    report = world.verify()
    assert not report.complete
    assert files(report) == (0, 2, 0)
    assert [item.names for item in report.files.missing] == [("2026/1.heic",), ("2026/2.heic.xmp",)]


def test_files_without_a_clear_answer_are_not_verified(world: World) -> None:
    def denied(argv: list[str]) -> Proc | None:
        if argv[0] != "stat":
            return None
        return proc(1, err="".join(f"stat: '{p}': Permission denied\n" for p in argv[4:]))

    world.nas.before = denied
    report = world.verify()
    assert files(report) == (0, 0, 2)
    assert not report.complete


def test_an_unknown_nas_system_leaves_files_not_verified(world: World) -> None:
    world.nas.system = "Plan9"
    assert files(world.verify()) == (0, 0, 2)


def test_a_name_that_cannot_be_sent_is_not_verified(world: World) -> None:
    world.assets[0] = world.asset(1, "2026/a\nb.heic")
    world.store_archive()
    assert files(world.verify()) == (1, 0, 1)


def test_every_listed_file_is_checked_in_bounded_batches(world: World) -> None:
    world.assets = [world.asset(n) for n in range(1, 1001)]
    world.live = {uid(n): world.photo(n) for n in range(1, 1001)}
    world.store_archive()
    assert files(world.verify()) == (1000, 0, 0)
    stats = [argv for argv in world.nas.calls if argv[0] == "stat"]
    asked = [path.removeprefix(f"{REMOTE}/") for argv in stats for path in argv[4:]]
    assert sorted(asked) == sorted(world.nas.sizes)
    assert len(stats) > 1
    assert all(len(shlex.join(argv).encode()) <= MAX_REMOTE_COMMAND_BYTES for argv in stats)


def test_files_of_photos_that_left_the_library_are_checked_last(world: World) -> None:
    world.assets = [world.asset(1, in_library=False), world.asset(2)]
    del world.live[uid(1)]
    world.store_archive()
    del world.nas.sizes["2026/1.heic"]
    report = world.verify()
    assert report.complete  # ADR-0006: extra items in the archive do not lower a percentage
    assert files(report) == (1, 0, 0)
    assert report.archive_only is not None
    assert [item.names for item in report.archive_only.missing] == [("2026/1.heic",)]
    assert [path.rsplit("/", 1)[1][0] for path in world.nas.calls[-1][4:]] == ["2", "2", "1", "1"]


def test_an_empty_manifest_needs_no_file_check(world: World) -> None:
    world.assets = []
    world.store_archive()
    report = world.verify()
    assert report.not_archived == 2
    assert report.complete
    assert "stat" not in world.nas.programs


# --- time limit and lost connection ---------------------------------------------------------------


def many_photos(world: World) -> int:
    """Fill the archive so that the file check needs several calls; return how many."""
    world.assets = [world.asset(n) for n in range(1, 2001)]
    world.live = {uid(n): world.photo(n) for n in range(1, 2001)}
    world.store_archive()
    world.verify()
    calls = world.nas.programs.count("stat")
    world.nas.calls.clear()
    world.nas.timeouts.clear()
    assert calls >= 3
    return calls


def on_second_stat(world: World, action: Callable[[], Proc | None]) -> None:
    def before(argv: list[str]) -> Proc | None:
        return action() if argv[0] == "stat" and world.nas.programs.count("stat") == 2 else None

    world.nas.before = before


def test_a_timeout_leaves_the_rest_not_verified(world: World) -> None:
    many_photos(world)

    def hang() -> Proc | None:
        raise subprocess.TimeoutExpired("ssh", 1)

    on_second_stat(world, hang)
    recovered, missing, not_verified = files(world.verify())
    assert recovered > 0 and missing == 0 and not_verified > 0
    assert recovered + not_verified == 2000


def test_a_lost_connection_leaves_the_rest_not_verified(world: World) -> None:
    many_photos(world)
    on_second_stat(world, lambda: proc(255, err=f"Connection to {HOST} closed"))
    recovered, missing, not_verified = files(world.verify())
    assert recovered > 0 and missing == 0 and not_verified > 0


def test_the_check_stops_after_30_minutes_in_total(world: World) -> None:
    calls = many_photos(world)
    assert VERIFY_BUDGET_SECONDS == 30 * 60
    start = world.clock.now

    def spend() -> Proc | None:
        world.clock.now = start + VERIFY_BUDGET_SECONDS
        return None

    on_second_stat(world, spend)
    recovered, missing, not_verified = files(world.verify())
    assert recovered > 0 and missing == 0 and not_verified > 0
    assert world.nas.programs.count("stat") == 2 < calls


def test_each_step_gets_only_the_time_that_is_left(world: World) -> None:
    def spend(_argv: list[str]) -> Proc | None:
        world.clock.now += 100
        return None

    world.nas.before = spend
    world.verify()
    # test, marker, manifest, uname, stat
    capped = [VERIFY_CALL_TIMEOUT_SECONDS] * 2
    assert world.nas.timeouts[:2] == capped and world.nas.timeouts[3:] == capped
    assert world.nas.timeouts[2] <= VERIFY_BUDGET_SECONDS - 200
    assert world.photos_calls[0]["timeout"] == VERIFY_BUDGET_SECONDS - 300


def test_the_manifest_read_is_limited_by_the_time_left(world: World) -> None:
    def spend(argv: list[str]) -> Proc | None:
        if argv[0] == "test":
            world.clock.now += VERIFY_BUDGET_SECONDS - 50
        return None

    world.nas.before = spend
    world.verify()
    assert world.nas.timeouts[2] == 50


def test_a_library_read_that_takes_too_long_is_an_error(world: World) -> None:
    world.photos_result = subprocess.TimeoutExpired("osxphotos", 1)
    with pytest.raises(MetadataBridgeError, match="30 minutes"):
        world.verify()


# --- problems that stop the check -------------------------------------------------------------


def answer(program: str, result: Proc, nth: int = 1) -> Callable[[World], None]:
    """Make the `nth` call of `program` return `result`."""

    def change(world: World) -> None:
        world.nas.before = lambda argv: (
            result if argv[0] == program and world.nas.programs.count(program) == nth else None
        )

    return change


def content(name: str, text: str | None) -> Callable[[World], None]:
    def change(world: World) -> None:
        if text is None:
            del world.nas.contents[name]
        else:
            world.nas.contents[name] = text

    return change


def hang(world: World) -> None:
    def before(_argv: list[str]) -> Proc | None:
        raise subprocess.TimeoutExpired("ssh", 1)

    world.nas.before = before


def hang_on_marker(world: World) -> None:
    def before(argv: list[str]) -> Proc | None:
        if argv[0] == "cat":
            raise subprocess.TimeoutExpired("ssh", 1)
        return None

    world.nas.before = before


PRIVATE_ERR = f"{USER}@{HOST}: {REMOTE}: "

PROBLEMS: list[tuple[Callable[[World], None], type[CloudAlbumSyncError], str]] = [
    (answer("test", proc(255, err=PRIVATE_ERR + "No route")), TransferError, "be reached"),
    (hang, TransferError, "be reached"),
    (hang_on_marker, TransferError, "be reached"),
    (answer("test", proc(255, err=PRIVATE_ERR + "Permission denied")), TransferError, "SSH key"),
    (answer("test", proc(1)), TransferError, "nas.remote_path"),
    (answer("test", proc(127, err=PRIVATE_ERR)), TransferError, "clear answer"),
    (answer("cat", proc(255, err=PRIVATE_ERR)), TransferError, "be reached"),
    (answer("cat", proc(1, err=PRIVATE_ERR + "Permission denied")), TransferError, "clear answer"),
    (content(MARKER_FILENAME, None), TransferError, "cas sync"),
    (content(MARKER_FILENAME, "{"), TransferError, "damaged"),
    (
        content(MARKER_FILENAME, json.dumps({"library_uuid": OTHER})),
        RemoteLibraryMismatchError,
        "another Photos library",
    ),
    (content(MANIFEST_NAME, None), ArchiveManifestError, "run 'cas sync' first"),
    (content(MANIFEST_NAME, ""), ArchiveManifestError, "run 'cas sync' first"),
    (content(MANIFEST_NAME, "{"), ArchiveManifestError, "[Dd]elete it on the NAS.*cas sync"),
    (
        content(MANIFEST_NAME, '{"schema_version": 99}'),
        ArchiveManifestError,
        "[Uu]pdate CloudAlbumSync",
    ),
    (lambda world: world.store_archive(OTHER), RemoteLibraryMismatchError, "another"),
    (answer("cat", proc(1, err=PRIVATE_ERR + "denied"), nth=2), ArchiveManifestError, "be read"),
    (answer("cat", proc(255, err=PRIVATE_ERR), nth=2), TransferError, "connection"),
]


@pytest.mark.parametrize(("change", "error", "message"), PROBLEMS)
def test_a_problem_stops_the_check_with_a_clear_message(
    world: World,
    change: Callable[[World], None],
    error: type[CloudAlbumSyncError],
    message: str,
) -> None:
    change(world)
    with pytest.raises(error, match=message) as raised:
        world.verify()
    for private in (HOST, USER, REMOTE, OTHER, LIBRARY):
        assert private not in str(raised.value)
    assert world.photos_calls == []  # the slow library read comes last
    assert "stat" not in world.nas.programs


def test_an_unusable_remote_path_is_not_repeated(world: World) -> None:
    config = replace(world.config, nas=NasConfig(host=HOST, user=USER, remote_path="/a/../secret"))
    with pytest.raises(TransferError, match=r"nas\.remote_path") as raised:
        world.verify(config)
    assert "secret" not in str(raised.value)
    assert world.nas.calls == []


def test_an_unsupported_library_stops_before_the_nas_is_contacted(world: World) -> None:
    (world.config.photos.library_path / "database" / "Photos.sqlite").unlink()
    with pytest.raises(CanaryFailedError):
        world.verify()
    assert world.nas.calls == []


# --- command -------------------------------------------------------------------------------


def write_config(world: World, path: Path) -> None:
    config = world.config
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(
        json.dumps(  # JSON is valid YAML
            {
                "state_dir": str(config.state_dir),
                "spool": {"dir": str(config.spool.dir)},
                "nas": {"host": HOST, "user": USER, "remote_path": REMOTE},
                "immich": {"mode": "disabled"},
                "photos": {"library_path": str(config.photos.library_path)},
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)


@pytest.fixture
def command(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Arguments of the real command, with only the NAS and `osxphotos` replaced."""
    monkeypatch.setattr(cli, "verify_archive", world.verify)
    path = tmp_path.resolve() / "config.yaml"
    write_config(world, path)
    return ["--config", str(path), "restore", "--verify"]


def tree(root: Path) -> dict[str, tuple[bytes, int, int]]:
    return {
        str(path.relative_to(root)): (
            path.read_bytes() if path.is_file() else b"",
            path.stat().st_mtime_ns,
            path.stat().st_ino,
        )
        for path in [root, *root.rglob("*")]
    }


def test_command_exits_0_for_a_complete_archive(
    world: World, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    world.live[uid(3)] = world.photo(3)  # not archived yet
    assert cli.main(command) == 0
    out = capsys.readouterr().out
    assert "files: 100% (2 of 2" in out
    assert "keywords: not checked" in out
    assert "2023-11-14" in out  # CHANGED_AT
    assert "Not archived yet: 1 " in out
    assert "cas sync" in out
    for private in (HOST, USER, REMOTE):
        assert private not in out


@pytest.mark.parametrize("gap", ["file", "answer", "album", "favorite"])
def test_command_exits_1_for_any_gap(
    world: World, command: list[str], gap: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if gap == "file":
        del world.nas.sizes["2026/1.heic"]
    elif gap == "answer":
        world.nas.system = "Plan9"
    elif gap == "album":
        world.live[uid(1)]["album_paths"] = [["Trips", "New"]]
    else:
        unmarked = AssetMetadata((AlbumPath(("Trips",), "Alps"),), ("snow",), False)
        world.assets[0] = replace(world.assets[0], metadata=unmarked)
        world.store_archive()
    assert cli.main(command) == 1
    captured = capsys.readouterr()
    assert "Restore check" in captured.out
    assert captured.err == ""


def test_command_ignores_missing_keywords(world: World, command: list[str]) -> None:
    world.live[uid(1)]["keywords"] = ["never archived"]
    assert cli.main(command) == 0


def test_command_prints_json(
    world: World, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main([*command, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["fields"]["keywords"]["checked"] is False
    assert payload["fields"]["files"]["percent"] == 100
    assert payload["manifest_changed_at"] == CHANGED_AT
    assert payload["sandbox"] is False


def test_command_reports_a_problem_on_stderr(
    world: World, command: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    content(MANIFEST_NAME, None)(world)
    assert cli.main(command) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("ERROR: ") and "cas sync" in captured.err


def test_command_works_with_a_profile(
    world: World, command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path.resolve() / "profiles" / "archive.yaml"
    write_config(world, path)
    asked: list[str] = []

    def config_path(name: str) -> Path:
        asked.append(name)
        return path

    monkeypatch.setattr(cli, "profile_config_path", config_path)
    assert cli.main(["--profile", "archive", *command[2:]]) == 0
    assert asked == ["archive"]


@pytest.mark.parametrize("fails", [False, True])
def test_command_leaves_the_state_dir_alone(world: World, command: list[str], fails: bool) -> None:
    state = world.config.state_dir
    (state / "sub").mkdir(parents=True)
    for name in ("photos_snapshot.json", "sync_state.db", "sub/other"):
        (state / name).write_text("kept", encoding="utf-8")
    if fails:
        hang(world)
    before = tree(state)
    assert cli.main(command) == int(fails)
    assert tree(state) == before


def test_command_does_not_create_the_state_dir(world: World, command: list[str]) -> None:
    assert cli.main(command) == 0
    assert not world.config.state_dir.exists()
    assert not world.config.spool.dir.exists()
