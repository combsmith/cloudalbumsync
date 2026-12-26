"""Nested Photos folders: payload contract, lookup order, and migration in both directions.

`FakePhotos` models albums and folders. Every scenario runs twice where possible: once against a
Python model of the payload contract, and once running the real `JXA_APPLY_SCRIPT` under Node with
a stubbed `Application("Photos")`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync import cli, health, mcp_server
from cloudalbumsync.exceptions import MetadataBridgeError
from cloudalbumsync.ledger import ProvenanceLedger
from cloudalbumsync.models import (
    AppConfig,
    ImmichConfig,
    LedgerEntry,
    NasConfig,
    PhotosConfig,
    PhotoSnapshotItem,
    SpoolConfig,
    WritebackOperation,
)
from cloudalbumsync.photos_jxa import JXA_APPLY_SCRIPT, apply_jxa_batches, run_photokit_removals
from cloudalbumsync.reconciler import reconcile_operations

U1 = "11111111-1111-4111-8111-111111111111"
U2 = "22222222-2222-4222-8222-222222222222"
ALPS = "Immich/Travel/2026-Alps"
NODE = shutil.which("node")

NODE_HARNESS = r"""
var fs = require("fs");
var input = JSON.parse(fs.readFileSync(0, "utf8"));
var state = input.state;
function noSuchObject() {
  var e = new Error("Can't get object.");
  e.errorNumber = -1728;
  return e;
}
function row(id) { return state.containers.find(function (c) { return c.id === id; }); }
function element(id) {
  var need = function () { var r = row(id); if (!r) { throw noSuchObject(); } return r; };
  return {
    id: function () { return need().id; },
    name: function () { return need().name; },
    exists: function () { return Boolean(row(id)); },
    parent: function () {
      var p = need().parent;
      if (p === null && state.parent_throws) { throw noSuchObject(); }
      return p === null ? null : element(p);
    },
    get albums() { return collection("album", function (c) { return c.parent === id; }); },
    get folders() { return collection("folder", function (c) { return c.parent === id; }); }
  };
}
function collection(kind, keep) {
  var rows = function () {
    return state.containers.filter(function (c) { return c.kind === kind && keep(c); });
  };
  return {
    id: function () { return rows().map(function (c) { return c.id; }); },
    name: function () { return rows().map(function (c) { return c.name; }); },
    byId: function (id) {
      return rows().some(function (c) { return c.id === id; }) ? element(id) : element("gone");
    },
    whose: function (q) {
      return rows().filter(function (c) { return c.name === q.name; })
        .map(function (c) { return element(c.id); });
    }
  };
}
function mediaItem(uuid) {
  var values = {keywords: [], favorite: false};
  var item = {
    id: function () { return uuid; },
    exists: function () { return state.uuids.indexOf(uuid) !== -1; }
  };
  Object.keys(values).forEach(function (key) {
    Object.defineProperty(item, key, {
      get: function () { return function () { return values[key]; }; },
      set: function (v) { values[key] = v; }
    });
  });
  return item;
}
var visible = function (c) { return !state.top_level_only || c.parent === null; };
var photos = {
  albums: collection("album", visible),
  folders: collection("folder", visible),
  mediaItems: {
    byId: function (id) { return mediaItem(id.replace("/L0/001", "")); },
    whose: function (q) {
      var prefix = q.id._beginsWith;
      return state.uuids.filter(function (u) { return u.startsWith(prefix); }).map(mediaItem);
    }
  },
  make: function (args) {
    if (state.fail_make === args.new) { throw new Error("make " + args.new + " refused"); }
    var name = args.named !== undefined ? args.named : args.withProperties.name;
    var parent = args.at && !state.ignore_at ? args.at.id() : null;
    var made = {id: "NEW-" + (state.next_id++), kind: args.new, name: name, parent: parent,
                items: []};
    state.containers.unshift(made);
    return element(made.id);
  },
  add: function (items, opts) {
    var album = row(opts.to.id());
    items.forEach(function (i) {
      if (album.items.indexOf(i.id()) === -1) { album.items.push(i.id()); }
    });
  }
};
global.Application = function () { return photos; };
global.ObjC = {import: function () {}, unwrap: function (v) { return v; }};
global.$ = {
  NSUTF8StringEncoding: 4,
  NSData: {dataWithContentsOfFile: function (p) { return fs.readFileSync(p, "utf8"); }},
  NSString: {alloc: {initWithDataEncoding: function (d) { return d; }}}
};
var out = new Function(input.script + "\nreturn run;")()([input.payload]);
process.stdout.write(JSON.stringify({state: state, out: out}));
"""


@dataclass
class FakePhotos:
    """Photos library model; `state` is plain JSON so the Node harness can mutate it too."""

    engine: str
    state: dict[str, Any] = field(
        default_factory=lambda: {
            "containers": [],
            "uuids": [U1, U2],
            "next_id": 1,
            "fail_make": "",
            "ignore_at": False,
            "top_level_only": False,
            "parent_throws": False,
        }
    )
    payloads: list[list[dict[str, Any]]] = field(default_factory=list)

    @property
    def rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = self.state["containers"]
        return rows

    def seed(self, kind: str, name: str, parent: str | None = None, cid: str = "") -> str:
        cid = cid or f"SEED-{len(self.rows)}"
        self.rows.append({"id": cid, "kind": kind, "name": name, "parent": parent, "items": []})
        return cid

    def path_of(self, row: dict[str, Any]) -> list[str]:
        parents = [r for r in self.rows if r["id"] == row["parent"]]
        return [*(self.path_of(parents[0]) if parents else []), row["name"]]

    def paths(self, kind: str) -> list[list[str]]:
        return sorted(self.path_of(r) for r in self.rows if r["kind"] == kind)

    def members(self, cid: str) -> list[str]:
        return next(list(r["items"]) for r in self.rows if r["id"] == cid)

    def snapshot(self) -> dict[str, PhotoSnapshotItem]:
        albums: dict[str, set[str]] = {u: set() for u in self.state["uuids"]}
        for r in self.rows:
            for uid in r["items"]:
                path = self.path_of(r)
                albums[uid].add(r["name"])
                if len(path) > 1 and not any("/" in p for p in path):
                    albums[uid].add("/".join(path))
        return {
            u: PhotoSnapshotItem(
                uuid=u, original_filename="a.heic", date="", albums=tuple(sorted(names))
            )
            for u, names in albums.items()
        }

    def runner(self, cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        payload = Path(cmd[4]).read_text(encoding="utf-8")
        self.payloads.append(json.loads(payload))
        if self.engine == "node":
            assert NODE is not None
            assert kw["input"] == JXA_APPLY_SCRIPT
            proc = subprocess.run(
                [NODE, "-e", NODE_HARNESS],
                input=json.dumps({"state": self.state, "script": kw["input"], "payload": cmd[4]}),
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            result = json.loads(proc.stdout)
            self.state = result["state"]
            stdout = str(result["out"])
        else:
            stdout = json.dumps([self._apply(op) for op in json.loads(payload)])
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")

    def _apply(self, op: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "uuid": op["uuid"],
            "op_hash": op["op_hash"],
            "status": "ok",
            "album_ids": {},
        }
        try:
            for name in op["albums_to_add"]:
                album = self._ensure(name, op.get("album_targets", {}).get(name))
                if op["uuid"] not in album["items"]:
                    album["items"].append(op["uuid"])
                out["album_ids"][name] = album["id"]
        except RuntimeError as exc:
            out.update(status="error", error=str(exc))
        return out

    def _named(self, kind: str, name: str, parents: list[str | None] | None) -> list[Any]:
        return [
            r
            for r in self.rows
            if r["kind"] == kind
            and unicodedata.normalize("NFC", r["name"]) == unicodedata.normalize("NFC", name)
            and (parents is None or r["parent"] in parents)
        ]

    def _ensure(self, name: str, target: dict[str, Any] | None) -> dict[str, Any]:
        for cid in target["album_ids"] if target else []:
            for r in self.rows:
                if r["id"] == cid and r["kind"] == "album":
                    return r
        flat = self._named("album", name, None)
        if flat:
            return flat[0]  # type: ignore[no-any-return]
        if not target or not target["folders"]:
            return self._make("album", name, None)
        level: list[str | None] = [None]
        for folder in target["folders"]:
            found = self._named("folder", folder, level)
            if not found:
                if not target["create_nested"]:
                    return self._make("album", name, None)
                found = [self._make("folder", folder, level[0])]
            level = [r["id"] for r in found]
        nested = self._named("album", target["title"], level)
        if nested:
            return nested[0]  # type: ignore[no-any-return]
        if not target["create_nested"]:
            return self._make("album", name, None)
        return self._make("album", target["title"], level[0])

    def _make(self, kind: str, name: str, parent: str | None) -> dict[str, Any]:
        if self.state["fail_make"] == kind:
            raise RuntimeError(f"make {kind} refused")
        if parent is not None and self.state["ignore_at"]:
            raise RuntimeError(f"Photos did not create {kind}")
        cid = f"NEW-{self.state['next_id']}"
        self.state["next_id"] += 1
        self.seed(kind, name, parent, cid)
        return self.rows[-1]


@pytest.fixture(
    params=[
        "python",
        pytest.param("node", marks=pytest.mark.skipif(NODE is None, reason="needs node")),
    ]
)
def photos(request: pytest.FixtureRequest) -> FakePhotos:
    return FakePhotos(engine=str(request.param))


def _cfg(root: Path, *, nested: bool, protected: tuple[str, ...] = ()) -> AppConfig:
    root = root.resolve()
    return AppConfig(
        state_dir=root / "state",
        spool=SpoolConfig(dir=root / "spool"),
        nas=NasConfig(host="nas.example.invalid", user="sync", remote_path="/volume1/photos"),
        immich=ImmichConfig(mode="jsonl_queue", queue_path=root / "queue.jsonl"),
        photos=PhotosConfig(
            library_path=root / "Photos.photoslibrary",
            nested_album_folders=nested,
            protected_albums=protected,
        ),
    )


def _ledger(cfg: AppConfig) -> ProvenanceLedger:
    return ProvenanceLedger(
        cfg.state_dir,
        protected_albums=cfg.photos.protected_albums,
        folder_albums=cfg.photos.nested_album_folders,
    )


def _apply(cfg: AppConfig, photos: FakePhotos, ops: list[WritebackOperation], **kw: Any) -> None:
    with patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="osascript"):
        apply_jxa_batches(ops, config=cfg, ledger=_ledger(cfg), runner=photos.runner, **kw)


def _add(uid: str, *albums: str) -> WritebackOperation:
    return WritebackOperation(uuid=uid, op_hash=f"h-{uid[:4]}-{albums}", albums_to_add=albums)


def _confirm(cfg: AppConfig, uid: str, name: str, album_id: str, op_hash: str = "h0") -> None:
    ids = {name: album_id} if album_id else {}
    _ledger(cfg).append_entries(
        [
            LedgerEntry(
                uuid=uid,
                op_hash=op_hash,
                status="confirmed_in_sqlite",
                timestamp=1.0,
                albums_added=(name,),
                album_ids=ids,
            )
        ]
    )


def _tick(
    cfg: AppConfig, photos: FakePhotos, membership: dict[str, list[str]], watermark: float
) -> list[WritebackOperation]:
    """One bridge tick; asserts that it adds no tombstones and plans no removals."""
    ledger = _ledger(cfg)
    snapshot = photos.snapshot()
    added, quarantined = ledger.reconcile_snapshot_confirmation(snapshot, watermark=watermark)
    assert (added, quarantined, ledger.load_tombstones()) == (0, set(), set())
    records = [{"uuid": uid, "albums": names} for uid, names in membership.items()]
    ops = reconcile_operations(records, ledger=ledger, snapshot=snapshot)
    assert [op.albums_to_remove for op in ops if op.albums_to_remove] == []
    _apply(cfg, photos, ops, watermark=watermark)
    return ops


# --- Setting off: nothing changes (AC 1) -------------------------------------------------------


def test_setting_off_keeps_payload_and_flat_creation(tmp_path: Path, photos: FakePhotos) -> None:
    cfg = _cfg(tmp_path, nested=False)
    op = _add(U1, ALPS)
    _apply(cfg, photos, [op])
    assert photos.payloads == [[op.to_dict()]]
    assert photos.paths("album") == [[ALPS]]
    assert photos.paths("folder") == []


def _removal_request(cfg: AppConfig, album: str, album_id: str = "ID-1") -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _helper(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        captured.update(json.loads(Path(cmd[1]).read_text(encoding="utf-8")))
        out = json.dumps({"removed_count": 1, "skipped_count": 0})
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=out, stderr="")

    op = WritebackOperation(
        uuid=U1,
        op_hash="rem",
        albums_to_remove=(album,),
        album_ids_to_remove={album: album_id} if album_id else {},
    )
    helper = cfg.state_dir / "helper"
    run_photokit_removals([op], config=cfg, ledger=_ledger(cfg), runner=_helper, helper_path=helper)
    request: dict[str, Any] = captured["removals"][0]
    return request


def test_removal_request_carries_leaf_title_only_for_nested_mode(tmp_path: Path) -> None:
    off = _cfg(tmp_path, nested=False)
    _confirm(off, U1, ALPS, "ID-1")
    legacy = {"uuid": U1, "album_title": ALPS, "album_id": "ID-1"}
    assert _removal_request(off, ALPS) == legacy
    on = _cfg(tmp_path, nested=True)
    assert _removal_request(on, ALPS) == {**legacy, "leaf_title": "2026-Alps"}
    # Without a recorded id the leaf title is still sent, so the helper refuses.
    assert _removal_request(on, ALPS, "") == {**legacy, "album_id": "", "leaf_title": "2026-Alps"}


def test_removal_request_after_switching_back(tmp_path: Path, photos: FakePhotos) -> None:
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, ALPS)])
    off = _cfg(tmp_path, nested=False, protected=("Immich/Family",))
    assert _removal_request(off, ALPS)["leaf_title"] == "2026-Alps"
    # Without an id, or below a protected parent, only the exact flat title may match.
    assert "leaf_title" not in _removal_request(off, ALPS, "")
    _confirm(off, U1, "Immich/Family/Kids", "ID-2", "h-kids")
    # Nested albums exist, so the protected parent folder still blocks removal in flat mode.
    with pytest.raises(KeyError):
        _removal_request(off, "Immich/Family/Kids", "ID-2")


# --- Creation (AC 2, 5) ------------------------------------------------------------------------


@pytest.mark.parametrize("parent_throws", [False, True])
def test_creates_only_missing_folders(
    tmp_path: Path, photos: FakePhotos, parent_throws: bool
) -> None:
    photos.state["parent_throws"] = parent_throws
    other = photos.seed("folder", "Personal")
    photos.seed("folder", "Immich", other)  # same name, wrong place
    root = photos.seed("folder", "Immich")
    cfg = _cfg(tmp_path, nested=True)
    _apply(cfg, photos, [_add(U1, ALPS, "Immich/Travel/2027-Rome"), _add(U2, ALPS)])
    assert photos.paths("folder") == [
        ["Immich"],
        ["Immich", "Travel"],
        ["Personal"],
        ["Personal", "Immich"],
    ]
    assert photos.paths("album") == [
        ["Immich", "Travel", "2026-Alps"],
        ["Immich", "Travel", "2027-Rome"],
    ]
    travel = next(r for r in photos.rows if r["name"] == "Travel")
    assert travel["parent"] == root
    alps = next(r for r in photos.rows if r["name"] == "2026-Alps")
    assert sorted(alps["items"]) == [U1, U2]
    first, second = _ledger(cfg).read_entries()[:2]
    assert (first.uuid, first.albums_added) == (U1, (ALPS,))
    assert (second.uuid, second.albums_added) == (U1, ("Immich/Travel/2027-Rome",))
    assert first.album_ids[ALPS] == alps["id"]


def test_name_without_folders_stays_flat(tmp_path: Path, photos: FakePhotos) -> None:
    cfg = _cfg(tmp_path, nested=True)
    _apply(cfg, photos, [_add(U1, "Immich//Odd")])
    assert photos.paths("album") == [["Immich//Odd"]]
    assert photos.paths("folder") == []


# --- Lookup order (AC 3) -----------------------------------------------------------------------


def _seed_all_candidates(photos: FakePhotos) -> dict[str, str]:
    root = photos.seed("folder", "Immich")
    travel = photos.seed("folder", "Travel", root)
    return {
        "nested": photos.seed("album", "2026-Alps", travel, "NESTED"),
        "flat": photos.seed("album", ALPS, None, "FLAT"),
        "elsewhere": photos.seed("album", "2026-Alps", None, "ELSEWHERE"),
        "recorded": photos.seed("album", "Renamed", None, "RECORDED"),
    }


@pytest.mark.parametrize(
    ("missing", "expected"),
    [((), "RECORDED"), (("RECORDED",), "FLAT"), (("RECORDED", "FLAT"), "NESTED")],
)
def test_lookup_order(
    tmp_path: Path, photos: FakePhotos, missing: tuple[str, ...], expected: str
) -> None:
    _seed_all_candidates(photos)
    photos.state["containers"] = [r for r in photos.rows if r["id"] not in missing]
    before = len(photos.rows)
    cfg = _cfg(tmp_path, nested=True)
    _confirm(cfg, U2, ALPS, "RECORDED")
    _apply(cfg, photos, [_add(U1, ALPS)])
    assert photos.members(expected) == [U1]
    assert len(photos.rows) == before
    assert _ledger(cfg).read_entries()[-1].album_ids == {ALPS: expected}


def test_same_leaf_title_elsewhere_is_never_used(tmp_path: Path, photos: FakePhotos) -> None:
    personal = photos.seed("folder", "Personal")
    decoys = [
        photos.seed("album", "2026-Alps"),
        photos.seed("album", "2026-Alps", personal),
        photos.seed("album", "2026-Alps", photos.seed("folder", "Travel")),
        photos.seed("album", "2026-ALPS", photos.seed("folder", "Travel", personal)),
    ]
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, ALPS)])
    assert [photos.members(d) for d in decoys] == [[], [], [], []]
    assert ["Immich", "Travel", "2026-Alps"] in photos.paths("album")


def test_album_found_in_second_folder_of_same_name(tmp_path: Path, photos: FakePhotos) -> None:
    photos.seed("folder", "Immich")
    second = photos.seed("folder", "Immich")
    album = photos.seed("album", "2026-Alps", photos.seed("folder", "Travel", second))
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, ALPS)])
    assert photos.members(album) == [U1]
    assert len(photos.rows) == 4


def test_recorded_ids_are_sent_newest_first_without_blanks(
    tmp_path: Path, photos: FakePhotos
) -> None:
    cfg = _cfg(tmp_path, nested=True)
    _confirm(cfg, U1, ALPS, "OLD", "a")
    _confirm(cfg, U2, ALPS, "NEW", "b")
    _confirm(cfg, U2, "Immich/Other", "", "c")
    _apply(cfg, photos, [_add(U1, ALPS, "Immich/Other")])
    assert [row["album_targets"] for row in photos.payloads[0]] == [
        {
            ALPS: {
                "folders": ["Immich", "Travel"],
                "title": "2026-Alps",
                "album_ids": ["NEW", "OLD"],
                "create_nested": True,
            }
        },
        {
            "Immich/Other": {
                "folders": ["Immich"],
                "title": "Other",
                "album_ids": [],
                "create_nested": True,
            }
        },
    ]


def test_later_batches_receive_ids_created_by_earlier_ones(
    tmp_path: Path, photos: FakePhotos
) -> None:
    cfg = _cfg(tmp_path, nested=True)
    cfg = replace(cfg, photos=replace(cfg.photos, batch_size=1))
    _apply(cfg, photos, [_add(U1, ALPS), _add(U2, ALPS)])
    created = _ledger(cfg).read_entries()[0].album_ids[ALPS]
    assert photos.payloads[1][0]["album_targets"][ALPS]["album_ids"] == [created]


def test_unicode_spellings_reuse_the_same_album(tmp_path: Path, photos: FakePhotos) -> None:
    name = "Immich/Caf\u00e9/Z\u00fcrich"
    nfd = unicodedata.normalize("NFD", name)
    assert nfd != name
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, nfd)])
    # The spelling from Immich is kept, so the snapshot still matches the desired name.
    assert photos.paths("album") == [nfd.split("/")]
    (tmp_path / "state" / "bridge_writes.jsonl").unlink()
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U2, name)])
    assert len(photos.paths("album")) == 1


# --- Migration (AC 4) --------------------------------------------------------------------------


@pytest.mark.parametrize("top_level_only", [False, True])
@pytest.mark.parametrize("start_nested", [False, True])
def test_switching_the_setting_creates_no_duplicates(
    tmp_path: Path, photos: FakePhotos, start_nested: bool, top_level_only: bool
) -> None:
    photos.state["top_level_only"] = top_level_only
    before, after = _cfg(tmp_path, nested=start_nested), _cfg(tmp_path, nested=not start_nested)
    _tick(before, photos, {U1: [ALPS]}, 1.0)
    recorded = _ledger(before).bridge_written_albums()[U1]
    paths = photos.paths("album")
    assert paths == [ALPS.split("/") if start_nested else [ALPS]]

    # Same Immich state after the switch: nothing to do.
    assert _tick(after, photos, {U1: [ALPS]}, 2.0) == []
    # A second photo joins the existing album instead of creating a new one.
    assert len(_tick(after, photos, {U1: [ALPS], U2: [ALPS]}, 3.0)) == 1
    assert _tick(after, photos, {U1: [ALPS], U2: [ALPS]}, 4.0) == []
    # And back again.
    assert _tick(before, photos, {U1: [ALPS], U2: [ALPS]}, 5.0) == []

    assert photos.paths("album") == paths
    assert photos.members(recorded[ALPS]) == [U1, U2]
    assert _ledger(after).bridge_written_albums() == {U1: recorded, U2: recorded}


@pytest.mark.parametrize("ledger_has_id", [False, True])
def test_switching_back_finds_nested_album_and_creates_new_ones_flat(
    tmp_path: Path, photos: FakePhotos, ledger_has_id: bool
) -> None:
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, ALPS)])
    if not ledger_has_id:
        (tmp_path / "state" / "bridge_writes.jsonl").unlink()
    _apply(_cfg(tmp_path, nested=False), photos, [_add(U2, ALPS, "Immich/New/Rome")])
    assert photos.paths("album") == [["Immich", "Travel", "2026-Alps"], ["Immich/New/Rome"]]
    assert photos.paths("folder") == [["Immich"], ["Immich", "Travel"]]


def test_switching_back_never_reaches_into_protected_folders(
    tmp_path: Path, photos: FakePhotos
) -> None:
    _apply(_cfg(tmp_path, nested=True), photos, [_add(U1, ALPS)])
    family = photos.seed("folder", "Family", photos.rows[0]["id"])
    kids = photos.seed("album", "Kids", family)
    off = _cfg(tmp_path, nested=False, protected=("Immich/Family",))
    _apply(off, photos, [_add(U2, "Immich/Family/Kids")])
    assert photos.members(kids) == []
    assert "album_targets" not in photos.payloads[-1][0]


# --- Failures (AC 7) ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "value"), [("fail_make", "folder"), ("fail_make", "album"), ("ignore_at", True)]
)
def test_failed_creation_is_an_error_without_flat_fallback(
    tmp_path: Path, photos: FakePhotos, flag: str, value: Any
) -> None:
    photos.state[flag] = value
    good = photos.seed("album", "Immich/Good")
    cfg = _cfg(tmp_path, nested=True)
    with pytest.raises(MetadataBridgeError, match=r"JXA failed for 1 operation\(s\): " + U1):
        _apply(cfg, photos, [_add(U1, ALPS), _add(U2, "Immich/Good")])
    assert [ALPS] not in photos.paths("album")
    assert photos.members(good) == [U2]
    assert [e.uuid for e in _ledger(cfg).read_entries()] == [U2]


# --- Script and helper hygiene -----------------------------------------------------------------


def test_no_names_are_interpolated_into_the_script(tmp_path: Path) -> None:
    photos = FakePhotos(engine="python")
    seen: list[str] = []

    def _runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.extend([kw["input"], " ".join(cmd)])
        return photos.runner(cmd, **kw)

    with patch("cloudalbumsync.photos_jxa.resolve_trusted_binary", return_value="osascript"):
        cfg = _cfg(tmp_path, nested=True)
        apply_jxa_batches([_add(U1, ALPS)], config=cfg, ledger=_ledger(cfg), runner=_runner)
    assert seen[0] == JXA_APPLY_SCRIPT
    assert not any("Alps" in text for text in seen)


def test_swift_leaf_title_is_optional() -> None:
    root = Path(__file__).resolve().parents[1]
    swift = root / "src/cloudalbumsync/templates/AlbumRemoveHelper.swift"
    assert "let leaf_title: String?" in swift.read_text(encoding="utf-8")


# --- Ledger mode follows the setting -----------------------------------------------------------


@pytest.mark.parametrize("nested", [False, True])
def test_production_ledgers_follow_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool
) -> None:
    monkeypatch.delenv("CLOUDALBUMSYNC_SANDBOX", raising=False)
    cfg = _cfg(tmp_path, nested=nested)
    cfg.state_dir.mkdir()
    modes: list[bool] = []

    def _spy(*args: Any, **kw: Any) -> ProvenanceLedger:
        ledger = ProvenanceLedger(*args, **kw)
        modes.append(ledger.folder_albums)
        return ledger

    calls: list[tuple[Any, Callable[[], object]]] = [
        (cli, lambda: cli._run_bridge_phase(cfg, dry_run=True)),
        (health, lambda: health.evaluate_health(cfg)),
        (mcp_server, mcp_server.get_recent_ledger_entries),
    ]
    monkeypatch.setattr(cli, "verify_system_photo_library", lambda _path: None)
    monkeypatch.setattr(cli, "check_photos_automation_tcc", lambda: None)
    monkeypatch.setattr(cli, "_fetch_bridge_records", lambda _cfg, **_kw: ([], frozenset()))
    monkeypatch.setattr(mcp_server, "load_config", lambda: cfg)
    for module, call in calls:
        monkeypatch.setattr(module, "ProvenanceLedger", _spy)
        call()
    assert modes == [nested] * 3


def test_switching_back_keeps_folder_and_leaf_protection(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(
        tmp_path / "state",
        managed_album_prefixes=("Immich/",),
        protected_albums=("Immich/Family", "Keep"),
        folder_albums=True,
    )
    ledger.mark_nested_albums_used()
    flat = ProvenanceLedger(
        tmp_path / "state",
        managed_album_prefixes=("Immich/",),
        protected_albums=("Immich/Family", "Keep"),
        folder_albums=False,
    )
    assert not flat.is_managed_album("Immich/Family/2024")
    assert not flat.is_managed_album("Immich/Trips/Keep")
    assert flat.is_managed_album("Immich/Trips/2024")


def test_flat_mode_without_nested_albums_is_nfc_safe(tmp_path: Path) -> None:
    nfd = unicodedata.normalize("NFD", "Immich/Café")
    flat = ProvenanceLedger(
        tmp_path / "state",
        protected_albums=(unicodedata.normalize("NFC", "Immich/Café"),),
    )
    assert not flat.is_managed_album(nfd)


def test_nested_marker_symlink_is_refused(tmp_path: Path) -> None:
    from cloudalbumsync.exceptions import UnsafePathError

    ledger = ProvenanceLedger(tmp_path / "state")
    (tmp_path / "state" / "nested_albums.json").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(UnsafePathError):
        ledger.nested_albums_used()


def test_nested_marker_absent_state_dir(tmp_path: Path) -> None:
    ledger = ProvenanceLedger(tmp_path / "missing", create=False)
    assert ledger.nested_albums_used() is False
