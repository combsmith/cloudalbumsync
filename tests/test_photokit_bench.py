"""Hermetic tests for the PhotoKit benchmark tool; Photos and both write paths are faked."""

from __future__ import annotations

import hashlib
import json
import plistlib
import shutil
import sqlite3
import struct
import subprocess
import zlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync.exceptions import CanaryFailedError
from cloudalbumsync.photos_jxa import JXA_APPLY_SCRIPT
from scripts.photokit_bench import cli, core, photos
from tests.photos_schema import create_photos_schema

ROOT = Path(__file__).resolve().parent.parent
BENCH_DIR = ROOT / "scripts" / "photokit_bench"
WORKLOAD_TEXT = (BENCH_DIR / "workload.json").read_text(encoding="utf-8")
CONFIRM = "--confirm-disposable-library"
NODE = shutil.which("node")


def _library(root: Path, name: str = "CAS-Bench.photoslibrary") -> Path:
    path = root / name
    (path / "database").mkdir(parents=True)
    with sqlite3.connect(path / "database" / "Photos.sqlite") as conn:
        create_photos_schema(conn)
        conn.execute("INSERT INTO Z_METADATA (Z_VERSION, Z_UUID) VALUES (1, 'LIB')")
    conn.close()
    return path


class FakeMac:
    """Applies the writes of both engines to a synthetic `Photos.sqlite`."""

    def __init__(self, library: Path) -> None:
        self.db = library / "database" / "Photos.sqlite"
        self.commands: list[str] = []
        self.failures: dict[str, subprocess.CompletedProcess[str] | Exception] = {}
        self.jxa_batches: list[list[dict[str, Any]]] = []
        self.writes: list[dict[str, Any]] = []
        self.hidden: list[bool] = []
        self.shared: dict[str, str] | None = None
        self.pids = ["500"]
        self.albums: dict[str, list[dict[str, Any]]] = {"jxa": [], "photokit": []}

    def _sql(self, statement: str, *values: object) -> list[Any]:
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(statement, values).fetchall()
        conn.close()
        return rows

    def _add(self, title: str, uuid: str, *, create: bool) -> str:
        found = self._sql("SELECT Z_PK FROM ZGENERICALBUM WHERE ZTITLE = ?", title)
        if create or not found:
            self._sql("INSERT INTO ZGENERICALBUM (ZTITLE) VALUES (?)", title)
            found = self._sql("SELECT max(Z_PK) FROM ZGENERICALBUM")
        self._sql(
            "INSERT INTO Z_30ASSETS SELECT ?, Z_PK FROM ZASSET WHERE ZUUID = ?", found[0][0], uuid
        )
        return f"ALBUM-{found[0][0]}/L0/040"

    def _favorite(self, uuid: str, value: int) -> None:
        self._sql("UPDATE ZASSET SET ZFAVORITE = ? WHERE ZUUID = ?", value, uuid)

    def _jxa(self, payload: list[dict[str, Any]]) -> str:
        self.jxa_batches.append(payload)
        rows = []
        for op in payload:
            row = {"uuid": op["uuid"], "status": "ok", "album_ids": {}, "elapsed_ms": 60}
            if op["uuid"] == photos.MISSING_ASSET_ID.split("/")[0]:
                row["status"] = "missing"
            for title in op["albums_to_add"]:
                row["album_ids"] = {title: self._add(title, op["uuid"], create=False)}
            if op["favorite"]:
                self._favorite(op["uuid"], 1)
            rows.append(row)
        return json.dumps(rows)

    def _write(self, payload: dict[str, Any]) -> str:
        self.writes.append(payload)
        lines = []
        for index, op in enumerate(payload["ops"]):
            uuid = op["asset_id"].split("/")[0]
            if op["asset_id"] == photos.MISSING_ASSET_ID:
                lines.append({"index": index, "status": "error", "error": "asset_not_found"})
                continue
            if payload["kind"] == "favorite":
                self._favorite(uuid, 1)
            else:
                self._add(op["album_title"], uuid, create=payload["kind"] == "create_album")
            lines.append({"index": index, "status": "ok", "ms": 60 / payload["per_transaction"]})
        return "".join(json.dumps(line) + "\n" for line in lines)

    def _helper(self, command: str, payload: Any) -> str:
        if command == "write":
            return self._write(payload)
        if command == "import":
            lines = []
            for index, file in enumerate(payload["files"]):
                assert Path(file).read_bytes().startswith(b"\x89PNG")
                uuid = f"{index:08X}-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
                self._sql("INSERT INTO ZASSET (ZUUID, ZFAVORITE) VALUES (?, 0)", uuid)
                lines.append({"index": index, "status": "ok", "asset_id": f"{uuid}/L0/001"})
            return "".join(json.dumps(line) + "\n" for line in lines)
        if command == "prepare":
            self._sql("UPDATE ZASSET SET ZFAVORITE = 0")
            return "{}"
        if command == "set-hidden":
            self.hidden.append(payload["hidden"])
            return "{}"
        if command == "special-albums":
            return json.dumps(
                {"smart": {"id": "SMART/L0/040", "title": "Smart"}, "shared": self.shared}
            )
        if command == "albums":
            return json.dumps(self.albums["photokit"])
        if command == "permission":
            return json.dumps({"status": "not_determined"})
        assert command == "check-library"
        return "{}"

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("swiftc"):
            Path(cmd[cmd.index("-o") + 1]).write_text("", encoding="utf-8")
            return self._done("swiftc", cmd, "")
        if cmd[0].endswith("pgrep"):
            pid = self.pids.pop(0) if len(self.pids) > 1 else self.pids[0]
            return self._done("pgrep", cmd, pid + "\n")
        if cmd[0].endswith("osascript"):
            if len(cmd) == 4:
                return self._done("jxa-albums", cmd, json.dumps(self.albums["jxa"]))
            payload = json.loads(Path(cmd[4]).read_text(encoding="utf-8"))
            assert kwargs["input"] == JXA_APPLY_SCRIPT
            return self._done("jxa", cmd, lambda: self._jxa(payload))
        paths = [arg for arg in cmd[2:] if not arg.startswith("--")]
        content = json.loads(Path(paths[0]).read_text(encoding="utf-8")) if paths else None
        if cmd[1] in {"import", "prepare", "write", "set-hidden"}:
            assert CONFIRM in cmd
        return self._done(cmd[1], cmd, lambda: self._helper(cmd[1], content))

    def _done(
        self, name: str, cmd: list[str], stdout: str | Callable[[], str]
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(name)
        failure = self.failures.get(name)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        text = stdout if isinstance(stdout, str) else stdout()
        return subprocess.CompletedProcess(cmd, 0, text, "")


def _failed(code: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, "", stderr)


@pytest.fixture
def small_workload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = json.loads(WORKLOAD_TEXT)
    data["asset_sets"] = {"tuning": 4, "final": 6}
    data["assets_per_album"] = 2
    path = tmp_path.resolve() / "workload.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(cli, "WORKLOAD_PATH", path)
    return path


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, small_workload: Path) -> Iterator[FakeMac]:
    library = _library(tmp_path.resolve())
    fake = FakeMac(library)
    monkeypatch.setattr(core, "detect_system_photo_library", lambda: library)
    monkeypatch.setattr(photos, "resolve_trusted_binary", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(photos, "POLL_INTERVAL_S", 0.0)
    yield fake


def _bench(fake: FakeMac, root: Path, *args: str) -> int:
    command, *rest = args
    return cli.main([command, "--work-dir", str(root.resolve() / "work"), *rest], runner=fake)


def _filled(fake: FakeMac, root: Path, asset_set: str = "tuning") -> None:
    assert _bench(fake, root, "fill", "--set", asset_set, CONFIRM) == 0
    fake.commands.clear()


# --- Library guard -----------------------------------------------------------------------


def test_guard_accepts_only_confirmed_bench_library(tmp_path: Path) -> None:
    library = _library(tmp_path)
    assert core.require_disposable_library(confirmed=True, detect=lambda: library) == library
    with pytest.raises(core.BenchError, match=CONFIRM):
        core.require_disposable_library(confirmed=False, detect=lambda: library)


@pytest.mark.parametrize(
    "name",
    ["Photos Library.photoslibrary", "cas-bench.photoslibrary", "My CAS-Bench.photoslibrary"],
)
def test_guard_refuses_other_library_names(tmp_path: Path, name: str) -> None:
    library = _library(tmp_path, name)
    with pytest.raises(core.BenchError, match="CAS-Bench"):
        core.require_disposable_library(confirmed=True, detect=lambda: library)


def test_guard_fails_closed_when_library_is_unknown_or_absent(tmp_path: Path) -> None:
    with pytest.raises(core.BenchError, match="could not be determined"):
        core.require_disposable_library(confirmed=True, detect=lambda: None)
    with pytest.raises(core.BenchError, match="does not exist"):
        core.require_disposable_library(
            confirmed=True, detect=lambda: tmp_path / "CAS-Bench.photoslibrary"
        )


def test_guard_refuses_bench_name_that_links_to_another_library(tmp_path: Path) -> None:
    real = _library(tmp_path, "Family.photoslibrary")
    link = tmp_path / "CAS-Bench.photoslibrary"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(core.BenchError, match="Family"):
        core.require_disposable_library(confirmed=True, detect=lambda: link)


@pytest.mark.parametrize("command", ["fill", "run", "check-errors"])
@pytest.mark.parametrize("problem", ["flag", "name"])
def test_write_commands_touch_nothing_when_guard_refuses(
    mac: FakeMac,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    problem: str,
) -> None:
    if problem == "name":
        other = _library(tmp_path, "Family.photoslibrary")
        monkeypatch.setattr(core, "detect_system_photo_library", lambda: other)
    args = {
        "fill": ["--set", "tuning"],
        "run": ["--set", "tuning", "--output", str(tmp_path / "r.json")],
        "check-errors": ["--output", str(tmp_path / "r.json")],
    }[command]
    assert _bench(mac, tmp_path, command, *args, *([] if problem == "flag" else [CONFIRM])) == 1
    assert mac.commands == []
    assert not (tmp_path / "work").exists()
    assert "error:" in capsys.readouterr().err


def test_swift_guard_refusal_stops_before_any_write(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mac.failures["check-library"] = _failed(4, "another library is open")
    assert _bench(mac, tmp_path, "fill", "--set", "tuning", CONFIRM) == 1
    assert mac.commands == ["swiftc", "check-library"]
    assert "another library is open" in capsys.readouterr().err


def test_library_switch_during_run_stops_the_next_jxa_batch(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    helper = photos.Helper(tmp_path.resolve() / "helper", tmp_path.resolve() / "work", mac)
    mac.failures["check-library"] = _failed(4, "switched")
    with pytest.raises(core.BenchError, match="switched"):
        photos.write_with_jxa(helper, "favorite", [core.Operation("A/L0/001")], ops_per_call=50)
    assert mac.jxa_batches == []


def test_swift_program_checks_library_before_every_change() -> None:
    source = (BENCH_DIR / "PhotoKitBench.swift").read_text(encoding="utf-8")
    assert source.count("performChangesAndWait") == 1
    body = source[source.index("func performGuarded") :]
    assert body.index("requireDisposableLibrary()") < body.index("performChangesAndWait")


# --- Workload, images and percentiles ----------------------------------------------------


def test_committed_workload_matches_the_story() -> None:
    workload = core.load_workload(BENCH_DIR / "workload.json")
    assert workload.asset_sets == {"tuning": 500, "final": 5000}
    assert workload.operations == ("create_album", "add_to_album", "favorite")
    assert [(v.name, v.engine, v.ops_per_call) for v in workload.variants] == [
        ("jxa", "jxa", 50),
        ("photokit-1", "photokit", 1),
        ("photokit-25", "photokit", 25),
        ("photokit-50", "photokit", 50),
    ]
    assert (workload.threshold_metric, workload.min_speedup) == ("p95_ms", 5.0)
    assert workload.album_prefix == "CAS-BENCH/"


def test_workload_hash_covers_the_exact_file_bytes(tmp_path: Path) -> None:
    path = tmp_path / "w.json"
    path.write_text(WORKLOAD_TEXT, encoding="utf-8")
    first = core.load_workload(path)
    assert first.sha256 == hashlib.sha256(WORKLOAD_TEXT.encode()).hexdigest()
    path.write_text(WORKLOAD_TEXT + "\n", encoding="utf-8")
    assert core.load_workload(path).sha256 != first.sha256


@pytest.mark.parametrize(
    "change",
    [
        {"operations": ["delete_everything"]},
        {"variants": [{"name": "x", "engine": "other", "ops_per_call": 1}]},
        {"variants": [{"name": "x", "engine": "jxa", "ops_per_call": 0}]},
        {"threshold": {"metric": "vibes", "min_speedup": 5}},
        {"asset_sets": {"tuning": 501, "final": 5000}},
        {"assets_per_album": 1},
        {"seed": None},
        {"album_prefix": "Family/"},
    ],
)
def test_invalid_workload_is_refused(tmp_path: Path, change: dict[str, Any]) -> None:
    path = tmp_path / "w.json"
    path.write_text(json.dumps({**json.loads(WORKLOAD_TEXT), **change}), encoding="utf-8")
    with pytest.raises(core.BenchError, match="workload"):
        core.load_workload(path)


def test_images_are_reproducible_unique_and_valid_png() -> None:
    images = [core.image_bytes(67, name, i) for name in ("tuning", "final") for i in range(20)]
    assert len(set(images)) == 40
    assert images[0] == core.image_bytes(67, "tuning", 0)
    assert images[0] != core.image_bytes(68, "tuning", 0)
    # A fixed digest shows the bytes do not depend on the Python or zlib version.
    assert hashlib.sha256(images[0]).hexdigest()[:16] == core_image_digest()
    data, chunks = images[0][8:], {}
    while data:
        size = struct.unpack(">I", data[:4])[0]
        kind, body = data[4:8], data[8 : 8 + size]
        assert struct.unpack(">I", data[8 + size : 12 + size])[0] == zlib.crc32(kind + body)
        chunks[kind] = body
        data = data[12 + size :]
    width, height = struct.unpack(">II", chunks[b"IHDR"][:8])
    assert len(zlib.decompress(chunks[b"IDAT"])) == height * (1 + 3 * width)


def core_image_digest() -> str:
    return "3a6939becacf44bc"


@pytest.mark.parametrize(
    ("values", "percent", "expected"),
    [
        ([7.0], 95, 7.0),
        ([4.0, 1.0, 3.0, 2.0], 50, 2.5),
        ([float(n) for n in range(1, 102)], 95, 96.0),
        ([0.0, 10.0], 95, 9.5),
        ([], 50, None),
    ],
)
def test_percentile(values: list[float], percent: float, expected: float | None) -> None:
    result = core.percentile(values, percent)
    assert result == (None if expected is None else pytest.approx(expected))


def test_plan_gives_every_asset_one_album_write_and_one_favorite() -> None:
    workload = core.load_workload(BENCH_DIR / "workload.json")
    assets = [f"{i}/L0/001" for i in range(500)]
    plan = {kind: core.plan_operations(kind, assets, workload, "P/") for kind in core.OPERATIONS}
    assert len(plan["create_album"]) == len({op.album_title for op in plan["create_album"]}) == 50
    assert len(plan["add_to_album"]) == 450
    placed = [op.asset_id for op in plan["create_album"] + plan["add_to_album"]]
    assert sorted(placed) == sorted(assets)
    assert [op.asset_id for op in plan["favorite"]] == assets
    assert {op.album_title for op in plan["favorite"]} == {""}


# --- Comparison --------------------------------------------------------------------------


def _operation(p95: float | None, **changes: Any) -> dict[str, Any]:
    return {
        "count": 10,
        "ok": 10,
        "errors": {},
        "p50_ms": p95,
        "p95_ms": p95,
        "visible_after_s": 0.1,
        **changes,
    }


def _result(name: str, p95: Mapping[str, float | None], **changes: Any) -> dict[str, Any]:
    variants = {
        variant: {"operations": {kind: _operation(value) for kind in core.OPERATIONS}}
        for variant, value in p95.items()
    }
    result: dict[str, Any] = {
        "schema_version": 1,
        "workload_sha256": core.load_workload(BENCH_DIR / "workload.json").sha256,
        "asset_set": name,
        "complete": True,
        "variants": variants,
    }
    return {**result, **changes}


TUNING = {"jxa": 100.0, "photokit-1": 50.0, "photokit-25": 10.0, "photokit-50": 11.0}


def _compare(tuning: dict[str, Any], final: dict[str, Any]) -> dict[str, Any]:
    return core.compare_results(tuning, final, core.load_workload(BENCH_DIR / "workload.json"))


@pytest.mark.parametrize(("photokit", "verdict"), [(20.0, "go"), (20.1, "no-go")])
def test_compare_judges_the_tuned_variant_on_the_final_set(photokit: float, verdict: str) -> None:
    # photokit-50 would win on the final set, but the choice was made on the tuning set.
    final = {"jxa": 100.0, "photokit-25": photokit, "photokit-50": 1.0}
    report = _compare(_result("tuning", TUNING), _result("final", final))
    assert report["chosen_variant"] == "photokit-25"
    assert report["verdict"] == verdict
    assert report["operations"]["favorite"]["speedup"] == pytest.approx(100 / photokit, abs=0.01)


def test_compare_needs_every_operation_to_reach_the_threshold() -> None:
    final = _result("final", {"jxa": 100.0, "photokit-25": 10.0})
    final["variants"]["photokit-25"]["operations"]["create_album"] = _operation(90.0)
    assert _compare(_result("tuning", TUNING), final)["verdict"] == "no-go"


@pytest.mark.parametrize(
    "changes",
    [{"errors": {"timeout": 1}, "ok": 9}, {"visible_after_s": None}, {"p95_ms": None}],
)
@pytest.mark.parametrize("variant", ["jxa", "photokit-25"])
def test_compare_is_inconclusive_when_writes_failed(changes: dict[str, Any], variant: str) -> None:
    final = _result("final", {"jxa": 100.0, "photokit-25": 10.0})
    final["variants"][variant]["operations"]["favorite"].update(changes)
    report = _compare(_result("tuning", TUNING), final)
    assert report["verdict"] == "inconclusive"
    assert variant in report["problems"][0]


def test_compare_does_not_choose_a_variant_with_errors() -> None:
    tuning = _result("tuning", TUNING)
    tuning["variants"]["photokit-25"]["operations"]["favorite"]["errors"] = {"x": 1}
    final = _result("final", {"jxa": 100.0, "photokit-50": 10.0})
    assert _compare(tuning, final)["chosen_variant"] == "photokit-50"
    for name in ("photokit-1", "photokit-50"):
        tuning["variants"][name]["operations"]["favorite"]["errors"] = {"x": 1}
    with pytest.raises(core.BenchError, match="no PhotoKit variant"):
        _compare(tuning, final)
    tuning["variants"]["jxa"]["operations"]["favorite"]["errors"] = {"x": 1}
    with pytest.raises(core.BenchError, match="Cannot choose"):
        _compare(tuning, final)


def test_compare_needs_the_chosen_variant_in_the_final_result() -> None:
    final = _result("final", {"jxa": 100.0, "photokit-50": 1.0})
    with pytest.raises(core.BenchError, match="no photokit-25 variant"):
        _compare(_result("tuning", TUNING), final)


@pytest.mark.parametrize(
    ("tuning", "final", "message"),
    [
        ({}, {"workload_sha256": "0"}, "different workload"),
        ({"workload_sha256": "0"}, {"workload_sha256": "0"}, "different workload"),
        ({"asset_set": "final"}, {}, "asset set"),
        ({}, {"complete": False}, "incomplete"),
        ({}, {"variants": {}}, "has no jxa"),
        ({}, {"schema_version": 2}, "not a result file"),
    ],
)
def test_compare_refuses_unsuitable_results(
    tuning: dict[str, Any], final: dict[str, Any], message: str
) -> None:
    with pytest.raises(core.BenchError, match=message):
        _compare(_result("tuning", TUNING, **tuning), _result("final", TUNING, **final))


def test_compare_command_reads_files_and_rejects_bad_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tuning, final = tmp_path / "t.json", tmp_path / "f.json"
    tuning.write_text(json.dumps(_result("tuning", TUNING)), encoding="utf-8")
    final.write_text(json.dumps(_result("final", TUNING)), encoding="utf-8")
    assert cli.main(["compare", str(tuning), str(final)]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "go"
    assert cli.main(["compare", str(tuning)]) == 0
    assert json.loads(capsys.readouterr().out) == {"chosen_variant": "photokit-25"}
    for bad in ("{", "[]"):
        final.write_text(bad, encoding="utf-8")
        assert cli.main(["compare", str(tuning), str(final)]) == 1


# --- Fill and run ------------------------------------------------------------------------


def test_fill_imports_a_set_once(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _filled(mac, tmp_path)
    manifest = json.loads((tmp_path / "work" / "assets-tuning.json").read_text(encoding="utf-8"))
    assert len(manifest["asset_ids"]) == 4
    assert not list((tmp_path / "work").glob("images-*"))
    assert _bench(mac, tmp_path, "fill", "--set", "tuning", CONFIRM) == 1
    assert "already filled" in capsys.readouterr().err
    assert "import" not in mac.commands


@pytest.mark.parametrize("failure", [_failed(-6), _failed(5, "disk full")])
def test_incomplete_fill_writes_no_manifest(
    mac: FakeMac,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure: subprocess.CompletedProcess[str],
) -> None:
    mac.failures["import"] = failure
    assert _bench(mac, tmp_path, "fill", "--set", "tuning", CONFIRM) == 1
    assert "0 of 4" in capsys.readouterr().err
    assert not (tmp_path / "work" / "assets-tuning.json").exists()


def _run(fake: FakeMac, root: Path, *extra: str, name: str = "result.json") -> tuple[int, Path]:
    output = root / name
    args = ("--set", "tuning", "--output", str(output), CONFIRM, *extra)
    return _bench(fake, root, "run", *args), output


def test_run_records_all_variants_from_the_same_state(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    code, output = _run(mac, tmp_path)
    assert code == 0
    result = json.loads(output.read_text(encoding="utf-8"))
    workload = core.load_workload(cli.WORKLOAD_PATH)
    assert result["workload_sha256"] == workload.sha256
    assert result["complete"] is True
    assert result["library_asset_count"] == 4
    assert list(result["variants"]) == ["jxa", "photokit-1", "photokit-25", "photokit-50"]
    for variant in result["variants"].values():
        assert list(variant["operations"]) == ["create_album", "add_to_album", "favorite"]
        assert [op["ok"] for op in variant["operations"].values()] == [2, 2, 4]
        for op in variant["operations"].values():
            assert op["errors"] == {}
            assert op["total_s"] >= 0
            assert op["visible_after_s"] is not None
    assert result["variants"]["jxa"]["operations"]["favorite"]["p95_ms"] == 60
    assert result["variants"]["photokit-1"]["operations"]["favorite"]["p95_ms"] == 60
    assert mac.commands.count("prepare") == 4
    titles = [row[0] for row in mac._sql("SELECT ZTITLE FROM ZGENERICALBUM")]
    assert len(titles) == len(set(titles)) == 8
    assert all(title.startswith("CAS-BENCH/") for title in titles)
    assert str(tmp_path) not in output.read_text(encoding="utf-8")
    assert not list((tmp_path / "work").glob(".payload-*"))


def test_run_can_select_variants_and_rejects_unknown_ones(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    code, output = _run(mac, tmp_path, "--variant", "photokit-25", "--variant", "jxa")
    assert code == 0
    assert list(json.loads(output.read_text(encoding="utf-8"))["variants"]) == [
        "jxa",
        "photokit-25",
    ]
    assert _run(mac, tmp_path, "--variant", "photokit-9", name="other.json")[0] == 1


def test_run_never_overwrites_a_result(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _filled(mac, tmp_path)
    (tmp_path / "result.json").write_text("keep", encoding="utf-8")
    assert _run(mac, tmp_path)[0] == 1
    assert mac.commands == []
    assert "already exists" in capsys.readouterr().err
    with pytest.raises(core.BenchError, match="already exists"):
        core.write_new_json(tmp_path / "result.json", {})
    assert (tmp_path / "result.json").read_text(encoding="utf-8") == "keep"


def test_run_requires_a_matching_fill(
    mac: FakeMac, tmp_path: Path, small_workload: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(mac, tmp_path)[0] == 1
    assert "fill --set tuning" in capsys.readouterr().err
    _filled(mac, tmp_path)
    data = json.loads(small_workload.read_text(encoding="utf-8"))
    small_workload.write_text(json.dumps({**data, "seed": 1}), encoding="utf-8")
    assert _run(mac, tmp_path)[0] == 1
    assert "another workload" in capsys.readouterr().err


def test_run_counts_crashes_and_timeouts_as_errors(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    mac.failures["jxa"] = subprocess.TimeoutExpired("osascript", 300)
    mac.failures["write"] = _failed(-6)
    code, output = _run(mac, tmp_path)
    assert code == 0
    variants = json.loads(output.read_text(encoding="utf-8"))["variants"]
    assert variants["jxa"]["operations"]["favorite"]["errors"] == {"timeout": 4}
    crashed = variants["photokit-25"]["operations"]["favorite"]
    assert crashed["errors"] == {"crash:SIGABRT": 4}
    assert (crashed["ok"], crashed["p95_ms"], crashed["visible_after_s"]) == (0, None, None)


def test_aborted_run_keeps_finished_variants_marked_incomplete(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _filled(mac, tmp_path)
    mac.failures["write"] = _failed(3, "no Photos access")
    code, output = _run(mac, tmp_path)
    assert code == 1
    assert "no Photos access" in capsys.readouterr().err
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["complete"] is False
    assert list(result["variants"]) == ["jxa"]


def test_jxa_automation_denial_stops_the_run(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    mac.failures["jxa"] = _failed(1, "not authorized (-1743)")
    code, output = _run(mac, tmp_path)
    assert code == 1
    assert not output.exists()


def test_photokit_rows_printed_before_a_crash_are_kept(tmp_path: Path) -> None:
    partial = json.dumps({"index": 0, "status": "ok", "ms": 2.5}) + '\n{"index": 1, "sta'

    def runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, -5, partial, "")

    helper = photos.Helper(tmp_path / "helper", tmp_path.resolve(), runner)
    ops = [core.Operation("A/L0/001"), core.Operation("B/L0/001")]
    batch = photos.write_with_photokit(helper, "favorite", ops, ops_per_call=1)
    assert [(row.ms, row.error) for row in batch.outcomes] == [(2.5, ""), (None, "crash:SIGTRAP")]


def test_photokit_output_of_a_timed_out_process_is_kept(tmp_path: Path) -> None:
    line = json.dumps({"index": 0, "status": "ok", "ms": 2.5}).encode() + b"\n"

    def runner(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 1, output=line)

    helper = photos.Helper(tmp_path / "helper", tmp_path.resolve(), runner)
    ops = [core.Operation("A/L0/001"), core.Operation("B/L0/001")]
    batch = photos.write_with_photokit(helper, "favorite", ops, ops_per_call=1)
    assert [row.error for row in batch.outcomes] == ["", "timeout"]


@pytest.mark.parametrize(
    ("stdout", "error"),
    [
        ("nonsense", "invalid_output"),
        ("[]", "no_result"),
        ('[{"uuid": "A", "status": "missing"}]', "missing"),
        ('[{"uuid": "A", "status": "error", "error": "Error: x (-1728)"}]', "jxa:-1728"),
        ('[{"uuid": "A", "status": "error", "error": "Error: odd"}]', "jxa:Error: odd"),
    ],
)
def test_jxa_errors_are_grouped_by_type(
    mac: FakeMac, tmp_path: Path, stdout: str, error: str
) -> None:
    mac.failures["jxa"] = subprocess.CompletedProcess([], 0, stdout, "")
    helper = photos.Helper(tmp_path / "helper", tmp_path.resolve(), mac)
    batch = photos.write_with_jxa(helper, "favorite", [core.Operation("A/L0/001")], ops_per_call=50)
    assert [row.error for row in batch.outcomes] == [error]


def test_wait_until_visible_retries_and_gives_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = _library(tmp_path)
    monkeypatch.setattr(photos, "POLL_INTERVAL_S", 0.0)
    answers: Iterator[bool | Exception] = iter(
        [False, CanaryFailedError("changed concurrently"), True]
    )

    def check(_conn: sqlite3.Connection) -> bool:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert photos.wait_until_visible(library, check) is not None
    monkeypatch.setattr(photos, "VISIBILITY_TIMEOUT_S", 0.0)
    assert photos.wait_until_visible(library, lambda _conn: False) is None


def test_failed_compile_is_reported(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mac.failures["swiftc"] = _failed(1, "syntax error")
    assert _bench(mac, tmp_path, "permission") == 1
    assert "syntax error" in capsys.readouterr().err


# --- Inspect -----------------------------------------------------------------------------


def _row(album_id: str, title: str, in_folder: bool = False) -> dict[str, Any]:
    return {"id": album_id, "title": title, "in_folder": in_folder}


def test_inspect_diff_reports_ids_missing_sides_and_duplicates() -> None:
    jxa = [_row("A/L0/040", "Same"), _row("B", "Bare"), _row("J1", "Retitled"), _row("X", "JXA")]
    photokit = [
        _row("A/L0/040", "Same"),
        _row("B/L0/040", "Bare"),
        _row("P1", "Retitled"),
        _row("D1", "Twice"),
        _row("D2", "Twice", in_folder=True),
    ]
    report = core.diff_albums(jxa, photokit)
    assert report["jxa"] == jxa and report["photokit"] == photokit
    assert [(p["jxa_id"], p["photokit_id"]) for p in report["different_ids"]] == [
        ("B", "B/L0/040"),
        ("J1", "P1"),
    ]
    assert [row["id"] for row in report["only_jxa"]] == ["X"]
    assert [row["id"] for row in report["only_photokit"]] == ["D1", "D2"]
    assert report["duplicate_titles"] == {"jxa": {}, "photokit": {"Twice": 2}}


def test_inspect_is_read_only_and_needs_no_bench_library(
    mac: FakeMac,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(core, "detect_system_photo_library", lambda: None)
    mac.albums["photokit"] = [_row("A", "One")]
    assert _bench(mac, tmp_path, "inspect") == 0
    assert mac.commands == ["swiftc", "jxa-albums", "albums"]
    assert json.loads(capsys.readouterr().out)["only_photokit"] == [_row("A", "One")]
    mac.failures["jxa-albums"] = _failed(1, "not authorized (-1743)")
    assert _bench(mac, tmp_path, "inspect") == 1


@pytest.mark.skipif(NODE is None, reason="needs node")
def test_jxa_album_script_finds_albums_in_nested_folders() -> None:
    assert NODE is not None
    stub = """
    function list(rows) {
      var f = function () { return rows; };
      f.id = function () { return rows.map(function (r) { return r.key; }); };
      var titles = rows.map(function (r) { return r.title; });
      Object.defineProperty(f, "name", {value: function () { return titles; }});
      return f;
    }
    var inner = {key: "IN", title: "Inner"}, top = {key: "TOP", title: "Top"};
    var deep = {key: "F2", title: "F2", albums: list([inner]), folders: list([])};
    var outer = {key: "F1", title: "F1", albums: list([]), folders: list([deep])};
    var photos = {albums: list([top, inner]), folders: list([outer, deep])};
    console.log(JSON.stringify(listAlbums(photos)));
    """
    proc = subprocess.run(
        [NODE, "-"], input=photos.JXA_ALBUMS_SCRIPT + stub, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [
        {"id": "IN", "title": "Inner", "in_folder": True, "in_app_list": True},
        {"id": "TOP", "title": "Top", "in_folder": False, "in_app_list": True},
    ]


# --- Error check -------------------------------------------------------------------------


def _check_errors(fake: FakeMac, root: Path) -> tuple[int, dict[str, Any]]:
    output = root / "errors.json"
    code = _bench(fake, root, "check-errors", "--output", str(output), CONFIRM)
    return code, json.loads(output.read_text(encoding="utf-8")) if output.exists() else {}


def test_error_check_reports_every_case_and_unhides_the_asset(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    code, report = _check_errors(mac, tmp_path)
    assert code == 0
    assert list(report["cases"]) == [
        "missing_asset",
        "hidden_asset",
        "smart_album",
        "duplicate_title",
        "shared_album",
    ]
    assert report["cases"]["missing_asset"]["jxa"]["error"] == "missing"
    assert report["cases"]["missing_asset"]["photokit"]["error"] == "asset_not_found"
    assert report["cases"]["hidden_asset"]["photokit_include_hidden"]["outcome"] == "ok"
    # The shipped script silently creates a new album when it cannot see the smart one.
    smart = report["cases"]["smart_album"]
    assert smart["target_album_id"] == "SMART/L0/040"
    assert smart["jxa"]["album_id"] != smart["target_album_id"]
    assert report["cases"]["shared_album"] == {"skipped": "no shared album in this library"}
    assert mac.hidden == [True, False]


def test_error_check_records_crashes_and_tries_a_shared_album(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    mac.shared = {"id": "SHARED/L0/040", "title": "Shared"}
    mac.failures["jxa"] = _failed(-11)
    code, report = _check_errors(mac, tmp_path)
    assert code == 0
    for case in report["cases"].values():
        assert case["jxa"] == {"outcome": "crash", "error": "crash:SIGSEGV", "album_id": ""}
        assert case["photokit"]["outcome"] in {"ok", "error"}


def test_error_check_unhides_the_asset_after_a_failure(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    mac.failures["special-albums"] = _failed(5, "fetch failed")
    code, report = _check_errors(mac, tmp_path)
    assert code == 1
    assert report["complete"] is False
    assert list(report["cases"]) == ["missing_asset", "hidden_asset"]
    assert mac.hidden == [True, False]


def test_error_check_records_a_photos_app_crash(mac: FakeMac, tmp_path: Path) -> None:
    _filled(mac, tmp_path)
    mac.pids = ["500", "", "501"]
    code, report = _check_errors(mac, tmp_path)
    assert code == 0
    assert report["cases"]["missing_asset"]["jxa"]["outcome"] == "crash"
    assert report["cases"]["missing_asset"]["jxa"]["error"] == "crash:Photos (missing)"
    assert report["cases"]["hidden_asset"]["jxa"]["outcome"] == "ok"


# --- Permission and LaunchAgent ----------------------------------------------------------


def test_permission_prints_state_and_prompts_only_on_request(
    mac: FakeMac, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return mac(cmd, **kwargs)

    work = ["--work-dir", str(tmp_path.resolve() / "work")]
    assert cli.main(["permission", *work], runner=runner) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_determined"}
    assert calls[-1][1:] == ["permission"]
    assert cli.main(["permission", *work, "--request"], runner=runner) == 0
    assert calls[-1][1:] == ["permission", "--request"]


def test_launch_agent_plist_runs_the_chosen_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve()
    args = ["launch-agent", "--output", str(root / "a.plist"), "--log-dir", str(root / "logs")]
    command = ["/usr/bin/env", "tool", "--flag", "value"]
    assert cli.main([*args, "--", *command]) == 0
    plist = plistlib.loads((root / "a.plist").read_bytes())
    assert plist["ProgramArguments"] == command
    assert plist["LimitLoadToSessionType"] == "Aqua"
    assert plist["WorkingDirectory"] == str(ROOT)
    assert plist["StandardOutPath"].startswith(str(root / "logs"))
    assert (root / "logs").is_dir()
    assert cli.main([*args, "--", *command]) == 1
    assert "already exists" in capsys.readouterr().err
    for bad in ([], ["relative"]):
        other = ["launch-agent", "--output", str(root / "b.plist"), "--log-dir", str(root)]
        assert cli.main([*other, "--", *bad]) == 1
    assert not (root / "b.plist").exists()


# --- Repository rules --------------------------------------------------------------------


def test_ci_compiles_the_swift_program_with_warnings_as_errors() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "swiftc -warnings-as-errors scripts/photokit_bench/PhotoKitBench.swift -o " in ci


def test_package_does_not_import_the_benchmark() -> None:
    for path in (ROOT / "src").rglob("*.py"):
        assert "photokit_bench" not in path.read_text(encoding="utf-8")


def test_operation_defaults_are_immutable() -> None:
    operation = core.Operation("A/L0/001")
    assert replace(operation, album_id="X").album_id == "X"
    assert operation.uuid == "A"
