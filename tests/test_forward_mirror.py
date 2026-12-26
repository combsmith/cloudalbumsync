"""`cas bridge --forward-albums --dry-run`: the read-only plan of the album mirror (#155)."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cloudalbumsync.cli import main
from cloudalbumsync.config import forward_mirror_settings
from cloudalbumsync.exceptions import ConfigError
from cloudalbumsync.forward_mirror import FORWARD_MIRROR_FILE, SKIP_REASONS
from cloudalbumsync.immich import ExportDbPathIndex, ImmichClient
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ForwardMirrorConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    SpoolConfig,
)
from cloudalbumsync.photos_jxa import SNAPSHOT_FILE
from tests.immich_benchmark import (
    ALBUM_DETAIL,
    ALBUM_LIST,
    BASE_URL,
    SEARCH,
    LibrarySpec,
    SyntheticImmichServer,
)
from tests.immich_benchmark import (
    VERSION as VERSION_REQUEST,
)

NOW = 1_800_000_000.0
ME, OTHER = "user-me", "user-other"
Version = tuple[int, int, int]
V2, V3, V4 = (2, 3, 1), (3, 0, 0), (4, 0, 1)
COMMAND = ["bridge", "--forward-albums", "--dry-run"]


def _uuid(number: int) -> str:
    return f"{number:08X}-0000-4000-8000-000000000000"


@pytest.fixture(autouse=True)
def _no_retry_sleep() -> Iterator[None]:
    with patch("cloudalbumsync.immich.time.sleep", return_value=None):
        yield


@dataclass
class StrictImmich:
    """Immich that answers only the four allowed reads, in the shape of its version."""

    version: Version | None = V4
    assets: dict[str, dict[str, Any]] = field(default_factory=dict)
    albums: list[dict[str, Any]] = field(default_factory=list)
    members: dict[str, list[str]] = field(default_factory=dict)
    owner_fields: bool = True
    requests: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    album_reads: set[str] = field(default_factory=set)
    sizes: set[int] = field(default_factory=set)

    def put_asset(self, asset_id: str, path: str, **changes: Any) -> None:
        self.assets[asset_id] = {
            "id": asset_id,
            "originalPath": path,
            "ownerId": ME,
            "visibility": "timeline",
        } | changes

    def put_album(
        self, album_id: str, name: str, members: list[str], *, owner: str = ME, **changes: Any
    ) -> None:
        self.members[album_id] = members
        row: dict[str, Any] = {"id": album_id, "albumName": name, "assetCount": len(members)}
        if self.owner_fields and self.version is not None and self.version < V3:
            row["ownerId"] = owner
        elif self.owner_fields:
            row["albumUsers"] = [{"user": {"id": owner}, "role": "owner"}]
        self.albums.append(row | changes | {"_owner": owner})

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(f"{request.method} {path}")
        if request.method == "GET" and path == "/api/server/version":
            if self.version is None:
                return httpx.Response(404)
            return httpx.Response(
                200, json=dict(zip(("major", "minor", "patch"), self.version, strict=True))
            )
        if request.method == "GET" and path == "/api/albums":
            return self._album_list(dict(request.url.params))
        if request.method == "GET" and path.startswith("/api/albums/"):
            album_id = path.removeprefix("/api/albums/")
            self.album_reads.add(album_id)
            detail: dict[str, Any] = {"id": album_id}
            if self.version is not None and self.version < V3:
                detail["assets"] = [self.assets[i] for i in self.members[album_id]]
            return httpx.Response(200, json=detail)
        if request.method == "POST" and path == "/api/search/metadata":
            return self._search(json.loads(request.content))
        self.unexpected.append(f"{request.method} {path}")
        return httpx.Response(500)

    def _album_list(self, params: dict[str, str]) -> httpx.Response:
        owned_only = self.version is not None
        if self.version is not None and self.version >= V3:
            owned_only = params == {"isOwned": "true"}
        elif params:
            return httpx.Response(400)
        rows = [a for a in self.albums if not owned_only or a["_owner"] == ME]
        return httpx.Response(
            200, json=[{k: v for k, v in a.items() if k != "_owner"} for a in rows]
        )

    def _search(self, body: dict[str, Any]) -> httpx.Response:
        structured = self.version is not None and self.version >= (3, 2, 0)
        self.sizes.add(body["size"])
        if structured:
            tree = body["filter"]
            album_ids = tree.get("albumIds", {}).get("any")
            first = int(body.get("cursor", "at-0").removeprefix("at-"))
        else:
            album_ids = body.get("albumIds")
            first = (body["page"] - 1) * body["size"]
        ids = list(self.assets)
        if album_ids:
            self.album_reads.add(album_ids[0])
            ids = self.members[album_ids[0]]
        end = first + body["size"]
        more = end < len(ids)
        page: dict[str, Any] = {"items": [self.assets[i] for i in ids[first:end]]}
        if structured:
            page["nextCursor"] = f"at-{end}" if more else None
        else:
            page["nextPage"] = str(end // body["size"] + 1) if more else None
        return httpx.Response(200, json={"assets": page})


@dataclass
class Mirror:
    """A state folder plus server, run through the real command line."""

    cfg: AppConfig
    server: StrictImmich
    capsys: pytest.CaptureFixture[str]
    exported: dict[str, str] = field(default_factory=dict)
    albums: dict[str, dict[str, Any]] = field(default_factory=dict)
    photos: dict[str, dict[str, Any]] = field(default_factory=dict)

    def album(self, album_id: str, title: str, *folders: str, shared: bool = False) -> None:
        self.albums[album_id] = {
            "id": album_id,
            "folders": list(folders),
            "title": title,
            "shared": shared,
        }

    def photo(
        self,
        number: int,
        *album_ids: str,
        hidden: bool = False,
        exported: bool = True,
        in_immich: bool = True,
    ) -> str:
        """Add a photo; it gets the Immich asset `as<number>` when it is in Immich."""
        uid, name = _uuid(number), f"2026/IMG_{number}.heic"
        self.photos[uid] = {
            "uuid": uid,
            "user_albums": [self.albums[i] for i in album_ids],
            "hidden": hidden,
        }
        if exported:
            self.exported[name] = uid
        if in_immich:
            self.server.put_asset(f"as{number}", f"/ext/{name}")
        return uid

    def save(self) -> None:
        (self.cfg.state_dir / SNAPSHOT_FILE).write_text(json.dumps(self.photos), encoding="utf-8")
        os.utime(self.cfg.state_dir / SNAPSHOT_FILE, (NOW - 7200, NOW - 7200))
        _write_export_db(self.cfg.state_dir / "export.db", self.exported)

    def main(self, argv: list[str] = COMMAND) -> tuple[int, str, str]:
        transport = httpx.MockTransport(self.server.handle)

        def client(url: str, key: str, *, timeout_seconds: float) -> ImmichClient:
            return ImmichClient(url, key, timeout_seconds=timeout_seconds, transport=transport)

        with (
            patch("cloudalbumsync.cli.load_config", return_value=self.cfg),
            patch("cloudalbumsync.cli._require_isolated_profile"),
            patch("cloudalbumsync.cli.resolve_config_api_key", return_value="k"),
            patch("cloudalbumsync.cli.ImmichClient", side_effect=client),
            patch("cloudalbumsync.cli._run_bridge_phase", side_effect=AssertionError),
            patch("cloudalbumsync.cli.time.time", return_value=NOW),
        ):
            code = main(argv)
        out = self.capsys.readouterr()
        assert self.server.unexpected == []
        return code, out.out, out.err

    def plan(self) -> dict[str, Any]:
        self.save()
        code, out, err = self.main()
        assert (code, err) == (0, "")
        payload = json.loads(out)
        assert list(payload) == ["forward_mirror"]
        result: dict[str, Any] = payload["forward_mirror"]
        return result

    def error(self, argv: list[str] = COMMAND) -> str:
        code, out, err = self.main(argv)
        assert (code, out) == (1, "")
        assert err.startswith("ERROR: ")
        return err


def _write_export_db(path: Path, rows: dict[str, str]) -> None:
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE export_data (uuid TEXT, filepath TEXT)")
    conn.executemany("INSERT INTO export_data VALUES (?, ?)", [(u, p) for p, u in rows.items()])
    conn.commit()
    conn.close()


@pytest.fixture
def mirror(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Mirror:
    root = tmp_path.resolve()
    (root / "state").mkdir()
    (root / "spool").mkdir()
    cfg = AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(url=BASE_URL, external_root="/ext"),
        photos=PhotosConfig(library_path=root / "P.photoslibrary"),
    )
    return Mirror(cfg, StrictImmich(), capsys)


def _skipped(result: dict[str, Any]) -> dict[str, int]:
    assert set(result["skipped_albums"]) == set(SKIP_REASONS)
    return {reason: count for reason, count in result["skipped_albums"].items() if count}


def _names(result: dict[str, Any]) -> list[str]:
    return [album["name"] for album in result["albums"]]


# Command line


def test_works_without_a_section_and_without_write_back(mirror: Mirror) -> None:
    mirror.cfg = replace(mirror.cfg, photos=replace(mirror.cfg.photos, writeback_enabled=False))
    assert mirror.cfg.forward_mirror is None
    mirror.album("A1", "Alps", "Travel")
    mirror.photo(1, "A1")
    result = mirror.plan()
    assert result["state"] == "planned"
    assert result["album_prefix"] == "Photos/"
    assert _names(result) == ["Photos/Travel/Alps"]


def test_uses_the_configured_prefix(mirror: Mirror) -> None:
    mirror.cfg = replace(mirror.cfg, forward_mirror=ForwardMirrorConfig("Mac/"))
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    assert _names(mirror.plan()) == ["Mac/Alps"]


def test_default_prefix_gets_the_same_overlap_check(mirror: Mirror) -> None:
    photos = replace(mirror.cfg.photos, managed_album_prefixes=("photos/",))
    mirror.cfg = replace(mirror.cfg, photos=photos)
    mirror.save()
    assert "must not overlap" in mirror.error()
    assert mirror.server.requests == []
    with pytest.raises(ConfigError, match="must not overlap"):
        forward_mirror_settings(mirror.cfg)


def test_writing_is_not_available_yet(mirror: Mirror) -> None:
    assert "not available yet" in mirror.error(["bridge", "--forward-albums"])
    assert mirror.server.requests == []


def test_full_reconcile_cannot_be_combined(mirror: Mirror) -> None:
    assert "--full-reconcile" in mirror.error([*COMMAND, "--full-reconcile"])


def test_plan_stacks_cannot_be_combined_with_forward_albums(mirror: Mirror) -> None:
    assert "--forward-albums" in mirror.error([*COMMAND, "--plan-stacks"])


@pytest.mark.parametrize("mode", ["jsonl_queue", "disabled"])
def test_other_immich_modes_are_an_error(mirror: Mirror, mode: str) -> None:
    mirror.cfg = replace(mirror.cfg, immich=replace(mirror.cfg.immich, mode=mode))
    mirror.save()
    assert "immich_api" in mirror.error()


def test_missing_api_key_is_an_error(mirror: Mirror) -> None:
    mirror.save()
    with (
        patch("cloudalbumsync.cli.load_config", return_value=mirror.cfg),
        patch("cloudalbumsync.cli._require_isolated_profile"),
        patch("cloudalbumsync.cli.resolve_config_api_key", return_value=None),
    ):
        assert main(COMMAND) == 1
    assert "API key not configured" in mirror.capsys.readouterr().err


# Plan


@pytest.mark.parametrize("version", [None, V2, V3, V4], ids=str)
def test_counts_every_photo_under_one_reason(mirror: Mirror, version: Version | None) -> None:
    mirror.server.version = version
    mirror.cfg = replace(mirror.cfg, immich=replace(mirror.cfg.immich, page_size=2))
    mirror.album("A1", "Alps")
    mirror.album("A2", "New")
    mirror.photo(1, "A1")  # already there
    mirror.photo(2, "A1", "A2")  # would be added
    mirror.photo(3, "A1", hidden=True)
    mirror.photo(4, "A1", exported=False, in_immich=False)
    mirror.photo(5, "A1", in_immich=False)
    mirror.photo(6)
    mirror.server.put_album("alb1", "Photos/Alps", ["as1", "as6"])
    mirror.server.put_album("alb2", "Immich/Alps", ["as1"])
    mirror.server.put_album("alb3", "Photos/Old", ["as1"])
    result = mirror.plan()
    counts = {
        "already_there": 1,
        "to_add": 1,
        "hidden": 1,
        "not_exported": 1,
        "not_in_immich": 1,
    }
    nothing = dict.fromkeys(counts, 0)
    assert result["albums"] == [
        {"name": "Photos/Alps", "exists": True, "membership_verified": True, "photos": counts},
        {
            "name": "Photos/New",
            "exists": False,
            "membership_verified": True,
            "photos": nothing | {"to_add": 1},
        },
    ]
    assert result["album_photos"] == counts | {"to_add": 2}
    assert (result["albums_planned"], result["albums_existing"]) == (2, 1)
    assert mirror.server.album_reads == {"alb1"}
    assert mirror.server.sizes == {2}
    assert result["immich_requests"] == len(mirror.server.requests)


def test_a_photo_is_there_only_when_all_its_visible_files_are(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    for number in (1, 2):
        uid = mirror.photo(number, "A1")
        mirror.exported[f"2026/IMG_{number}.mov"] = uid
        mirror.exported[f"2026/IMG_{number}_edited.jpeg"] = uid
        mirror.server.put_asset(
            f"video{number}", f"/ext/2026/IMG_{number}.mov", visibility="hidden"
        )
        mirror.server.put_asset(f"edit{number}", f"/ext/2026/IMG_{number}_edited.jpeg")
    mirror.server.put_album("alb1", "Photos/Alps", ["as1", "edit1", "as2"])
    result = mirror.plan()
    assert result["albums"][0]["photos"]["already_there"] == 1
    assert result["albums"][0]["photos"]["to_add"] == 1
    assert (result["live_assets"], result["matched_assets"]) == (6, 6)


def test_a_photo_with_only_hidden_files_is_not_found(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1", in_immich=False)
    mirror.server.put_asset("as1", "/ext/2026/IMG_1.heic", visibility="hidden")
    assert mirror.plan()["album_photos"]["not_in_immich"] == 1


def test_names_are_compared_in_nfc(mirror: Mirror) -> None:
    mirror.album("A1", unicodedata.normalize("NFD", "Zürich"))
    mirror.photo(1, "A1")
    mirror.server.put_album("alb1", unicodedata.normalize("NFD", "Photos/Zürich"), ["as1"])
    result = mirror.plan()
    assert _names(result) == [unicodedata.normalize("NFC", "Photos/Zürich")]
    assert result["albums"][0]["exists"] is True


def test_reports_membership_that_could_not_be_verified(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.server.put_album("alb1", "Photos/Alps", ["as1"], assetCount=5)
    result = mirror.plan()
    assert result["albums"][0]["membership_verified"] is False
    assert result["albums_unverified"] == 1


def test_photos_without_album_details_are_counted(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.photos[mirror.photo(2)]["user_albums"] = None
    assert mirror.plan()["photos_without_album_details"] == 1


# Skipped albums


def test_skipped_albums_are_counted_by_reason(mirror: Mirror) -> None:
    photos = replace(mirror.cfg.photos, protected_albums=("Family", "Private", "Work/Secret"))
    mirror.cfg = replace(mirror.cfg, photos=photos)
    albums: list[tuple[str, tuple[str, ...], bool]] = [
        ("Immich/Trips", (), False),  # flat bridge album
        ("2026-Alps", ("Immich", "Travel"), False),  # nested bridge album
        ("Family", (), False),
        ("Any", ("Private",), False),
        ("Secret", ("Work",), False),
        ("Friends", (), True),
        ("", ("Travel",), False),
        ("A/B", (), False),
        ("Any", ("C/D",), False),
        ("Any", ("",), False),
        ("Café", (), False),
        (unicodedata.normalize("NFD", "Café"), (), False),
        ("Twice", (), False),
        ("Good", (), False),
    ]
    for number, (title, folders, shared) in enumerate(albums, start=1):
        mirror.album(f"A{number}", title, *folders, shared=shared)
        mirror.photo(number, f"A{number}")
    mirror.server.put_album("alb1", "Photos/Twice", ["as1"])
    mirror.server.put_album("alb2", "Photos/Twice", [])
    result = mirror.plan()
    assert _names(result) == ["Photos/Good"]
    assert _skipped(result) == {
        "bridge_managed": 2,
        "protected": 3,
        "shared": 1,
        "no_title": 1,
        "unmappable_name": 3,
        "duplicate_name": 2,
        "ambiguous_in_immich": 1,
    }
    assert mirror.server.album_reads == set()


def _record(mirror: Mirror, status: str, name: str, album_id: str | None) -> None:
    ids = {} if album_id is None else {name: album_id}
    ProvenanceLedger(mirror.cfg.state_dir).append_entries(
        [LedgerEntry(_uuid(1), name, status, 1.0, albums_added=(name,), album_ids=ids)]
    )


@pytest.mark.parametrize(
    "status", ["pending_sqlite_visibility", "confirmed_in_sqlite", "quarantined_unwritable"]
)
def test_bridge_album_under_a_changed_prefix_is_never_planned(mirror: Mirror, status: str) -> None:
    """The ledger holds JXA ids, the snapshot plain ones; the user also renamed the album."""
    _record(mirror, status, "Old/Trips", "abcd-1/L0/040")
    mirror.album("ABCD-1", "Renamed")
    mirror.album("ABCD-2", "Mine")
    mirror.photo(1, "ABCD-1", "ABCD-2")
    result = mirror.plan()
    assert _names(result) == ["Photos/Mine"]
    assert _skipped(result) == {"bridge_managed": 1}


def test_bridge_album_recorded_without_an_id_is_matched_by_path(mirror: Mirror) -> None:
    _record(mirror, "confirmed_in_sqlite", "Old/Trips", None)
    _record(mirror, "confirmed_in_sqlite", "Old/Pets", "P1/L0/040")
    mirror.album("A1", "Trips", "Old")
    mirror.album("A2", "Pets", "Old")  # the user's own: the bridge album has another id
    mirror.photo(1, "A1", "A2")
    result = mirror.plan()
    assert _names(result) == ["Photos/Old/Pets"]
    assert _skipped(result) == {"bridge_managed": 1}


def test_album_of_an_unsettled_bridge_write_is_never_planned(mirror: Mirror) -> None:
    ProvenanceLedger(mirror.cfg.state_dir).record_add_intents(
        [
            LedgerEntry(
                _uuid(1),
                "h",
                "intent",
                1.0,
                albums_added=("Old/Trips",),
                album_ids={"Old/Trips": "A1/L0/040"},
            )
        ]
    )
    mirror.album("A1", "Trips", "Old")
    mirror.photo(1, "A1")
    assert _skipped(mirror.plan()) == {"bridge_managed": 1}


def test_idless_intent_keeps_name_fallback_alongside_earlier_id_entry(mirror: Mirror) -> None:
    _record(mirror, "confirmed_in_sqlite", "Old/Trips", "A0/L0/040")
    ProvenanceLedger(mirror.cfg.state_dir).record_add_intents(
        [
            LedgerEntry(
                _uuid(2),
                "h2",
                "intent",
                2.0,
                albums_added=("Old/Trips",),
                album_ids={},
            )
        ]
    )
    mirror.album("B1", "Trips", "Old")
    mirror.photo(1, "B1")
    assert _skipped(mirror.plan()) == {"bridge_managed": 1}


def test_unreadable_ledger_stops_the_run(mirror: Mirror) -> None:
    mirror.save()
    (mirror.cfg.state_dir / "bridge_writes.jsonl").write_text('{"uuid": "x"', encoding="utf-8")
    assert "ledger" in mirror.error()
    assert mirror.server.requests == []


# Album ownership


@pytest.mark.parametrize("version", [None, V3, V4], ids=str)
def test_an_album_shared_with_the_user_is_not_used(mirror: Mirror, version: Version | None) -> None:
    mirror.server.version = version
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.server.put_album("alb1", "Photos/Alps", ["as1"], owner=OTHER)
    result = mirror.plan()
    assert result["albums"][0]["exists"] is False
    assert mirror.server.album_reads == set()


@pytest.mark.parametrize("unknown", ["no_owner_fields", "bad_owner_fields", "two_asset_owners"])
def test_unknown_version_and_unclear_owner_is_ambiguous(mirror: Mirror, unknown: str) -> None:
    mirror.server.version = None
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.photo(2)
    if unknown == "two_asset_owners":
        mirror.server.assets["as2"]["ownerId"] = OTHER
    mirror.server.owner_fields = unknown == "two_asset_owners"
    extra: dict[str, Any] = (
        {"albumUsers": [{"role": "editor"}]} if unknown == "bad_owner_fields" else {}
    )
    mirror.server.put_album("alb1", "Photos/Alps", ["as1"], **extra)
    result = mirror.plan()
    assert _skipped(result) == {"ambiguous_in_immich": 1}
    assert result["albums"] == []


def test_unknown_version_accepts_the_owner_id_field(mirror: Mirror) -> None:
    mirror.server.version = None
    mirror.server.owner_fields = False
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.server.put_album("alb1", "Photos/Alps", ["as1"], ownerId=ME)
    assert mirror.plan()["albums"][0]["exists"] is True


def test_album_without_an_id_is_ambiguous(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.server.put_album("alb1", "Photos/Alps", ["as1"], id=None)
    assert _skipped(mirror.plan()) == {"ambiguous_in_immich": 1}


def test_malformed_album_list_is_an_error(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.save()
    with patch.object(StrictImmich, "_album_list", return_value=httpx.Response(200, json={})):
        assert "malformed album list" in mirror.error()


# Match rate


def _blocked(mirror: Mirror) -> dict[str, Any]:
    result = mirror.plan()
    assert result["state"] == "blocked"
    for key in ("albums", "skipped_albums", "album_photos", "albums_planned"):
        assert key not in result
    assert "GET /api/albums" not in mirror.server.requests
    return result


def test_blocked_without_assets_under_the_root(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1", in_immich=False)
    mirror.server.put_asset("upload", "/data/upload/x.heic")
    result = _blocked(mirror)
    assert result["reason"] == "no_live_assets"
    assert "immich.external_root" in result["hint"]
    assert (result["match_rate"], result["live_assets"], result["matched_assets"]) == (None, 0, 0)


@pytest.mark.parametrize(("unmatched", "state"), [(1, "planned"), (2, "blocked")])
def test_blocked_below_ninety_percent(mirror: Mirror, unmatched: int, state: str) -> None:
    mirror.album("A1", "Alps")
    for number in range(1, 10):
        mirror.photo(number, "A1")
    for number in range(unmatched):
        mirror.server.put_asset(f"x{number}", f"/ext/other/{number}.heic")
    # Ordinary uploads do not lower the rate.
    mirror.server.put_asset("upload", "/data/upload/x.heic")
    result = mirror.plan() if state == "planned" else _blocked(mirror)
    assert result["state"] == state
    assert result["reason"] == (None if state == "planned" else "path_mismatch")
    assert result["match_rate"] == 9 / (9 + unmatched)
    assert (result["live_assets"], result["matched_assets"]) == (9 + unmatched, 9)


def test_missing_export_db_blocks(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.save()
    (mirror.cfg.state_dir / "export.db").unlink()
    code, out, _err = mirror.main()
    assert code == 0
    assert json.loads(out)["forward_mirror"]["reason"] == "path_mismatch"


# Snapshot


@pytest.mark.parametrize("profile", [None, "archive"])
def test_missing_snapshot_names_the_command(mirror: Mirror, profile: str | None) -> None:
    mirror.cfg = replace(mirror.cfg, profile=profile)
    command = "cas export" if profile is None else "cas --profile archive export"
    assert f"`{command}`" in mirror.error()
    assert mirror.server.requests == []


@pytest.mark.parametrize(
    "text", ['{"U": {"uuid": "U", "albums": []}}', "{", "[1]", '{"U": {"user_albums": [{}]}}']
)
def test_snapshot_without_usable_album_data_names_the_command(mirror: Mirror, text: str) -> None:
    (mirror.cfg.state_dir / SNAPSHOT_FILE).write_text(text, encoding="utf-8")
    assert "`cas export`" in mirror.error()


def test_reports_the_snapshot_age(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    assert mirror.plan()["snapshot_age_seconds"] == 7200


# Requests


@pytest.mark.parametrize("shape", ["2.x", "3.x"])
def test_request_budget_on_a_large_library(mirror: Mirror, shape: Any) -> None:
    class PhotosLibrary(LibrarySpec):
        def album(self, number: int) -> dict[str, Any]:
            return super().album(number) | {"albumName": f"Photos/Album {number:04d}"}

    spec = PhotosLibrary(
        name="mirror", seed=155, library_assets=100_000, other_assets=0, albums=300
    )
    server = SyntheticImmichServer(spec, shape, version=V2 if shape == "2.x" else V4)
    albums = [
        {"id": f"A{n}", "folders": [], "title": f"Album {n:04d}", "shared": False}
        for n in range(spec.albums)
    ]
    in_albums: dict[int, list[dict[str, Any]]] = {}
    for n in range(spec.albums):
        for position in range(spec.album_size(n)):
            in_albums.setdefault(spec.album_asset_index(n, position), []).append(albums[n])
    for index in range(spec.timeline_assets):
        path = spec.asset(index)["originalPath"].removeprefix("/ext/")
        uid = _uuid(int(path[-13:-5], 16))
        mirror.exported[path] = uid
        mirror.photos[uid] = {"user_albums": in_albums.get(index, []), "hidden": False}
    with patch.object(mirror.server, "handle", server.handle):
        result = mirror.plan()
    assert result["match_rate"] == 1.0
    assert result["albums_existing"] == result["albums_planned"] > 290
    assert result["album_photos"]["already_there"] == sum(map(len, in_albums.values()))
    assert result["album_photos"]["to_add"] == 0
    assert set(server.requests) <= {VERSION_REQUEST, ALBUM_LIST, ALBUM_DETAIL, SEARCH}
    assert result["immich_requests"] == server.requests.total() <= 410


# Summary file


def _files(state_dir: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in state_dir.rglob("*") if p.is_file()}


@pytest.mark.parametrize("blocked", [False, True])
def test_only_the_summary_is_saved_without_personal_data(mirror: Mirror, blocked: bool) -> None:
    mirror.album("ALBUM-ID", "Alps", "Travel")
    uid = mirror.photo(1, "ALBUM-ID", in_immich=not blocked)
    mirror.server.put_album("immich-album", "Photos/Travel/Alps", [])
    _record(mirror, "confirmed_in_sqlite", "Immich/X", "X1/L0/040")
    mirror.save()
    before = _files(mirror.cfg.state_dir)
    code, out, _err = mirror.main()
    assert code == 0
    after = _files(mirror.cfg.state_dir)
    path = mirror.cfg.state_dir / FORWARD_MIRROR_FILE
    text = after.pop(str(path)).decode()
    assert after == before
    assert sorted(p.name for p in mirror.cfg.state_dir.iterdir()) == sorted(
        [Path(name).name for name in before] + [FORWARD_MIRROR_FILE]
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    printed = json.loads(out)["forward_mirror"]
    printed.pop("albums", None)
    del printed["album_prefix"]
    saved = json.loads(text)
    assert saved == printed
    assert saved["checked_at"] == NOW
    assert saved["state"] == ("blocked" if blocked else "planned")
    for private in ("Alps", "Travel", "Photos/", uid, "ALBUM-ID", "immich-album", "as1", "/ext"):
        assert private not in text


def test_unwritable_summary_only_warns(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    mirror.photo(1, "A1")
    mirror.save()
    with patch("cloudalbumsync.cli.save_mirror_summary", side_effect=OSError("disk full")):
        code, out, err = mirror.main()
    assert code == 0
    assert json.loads(out)["forward_mirror"]["state"] == "planned"
    assert err.startswith(f"WARNING: cannot save {FORWARD_MIRROR_FILE}")


def test_control_characters_in_names_are_escaped(mirror: Mirror) -> None:
    mirror.album("A1", "Alps\x1b[31m")
    mirror.photo(1, "A1")
    mirror.save()
    _code, out, _err = mirror.main()
    assert "\x1b" not in out
    assert _names(json.loads(out)["forward_mirror"]) == ["Photos/Alps\x1b[31m"]


def test_path_index_lists_its_uuids() -> None:
    index = ExportDbPathIndex({"a.heic": _uuid(1).lower(), "b.heic": _uuid(2)})
    assert index.uuids == {_uuid(1), _uuid(2)}


def test_wal_export_db_is_read_without_touching_state_dir(mirror: Mirror) -> None:
    mirror.album("A1", "Alps")
    uid = mirror.photo(1, "A1", exported=False)
    mirror.save()
    db_path = mirror.cfg.state_dir / "export.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO export_data VALUES (?, ?)", (uid, "2026/IMG_1.heic"))
        conn.commit()
        before = _files(mirror.cfg.state_dir)
        assert any(name.endswith("export.db-wal") for name in before)
        code, out, err = mirror.main()
        assert (code, err) == (0, "")
        after = _files(mirror.cfg.state_dir)
        after.pop(str(mirror.cfg.state_dir / FORWARD_MIRROR_FILE))
        assert after == before
    finally:
        conn.close()
    assert json.loads(out)["forward_mirror"]["matched_assets"] == 1
