"""Command line of the benchmark; see README.md for the steps on a separate macOS account."""

from __future__ import annotations

import argparse
import json
import platform
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from cloudalbumsync._safe_io import PinnedDir
from cloudalbumsync.canary import verify_photos_library_schema
from cloudalbumsync.exceptions import CloudAlbumSyncError
from cloudalbumsync.launchd import build_plist_dict

from . import core, photos
from .core import BenchError, Json, Operation, Variant, Workload

WORKLOAD_PATH = Path(__file__).with_name("workload.json")
REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_LABEL = "com.combsmith.cloudalbumsync.bench"


def _work_dir(args: argparse.Namespace) -> Path:
    path = Path(args.work_dir).expanduser().resolve()
    PinnedDir(path, create=True).close()
    return path


def _open_bench_library(args: argparse.Namespace) -> tuple[Path, photos.Helper]:
    """Check the library in Python and in Swift; every command that writes starts here."""
    library = core.require_disposable_library(confirmed=args.confirmed)
    helper = photos.compile_helper(_work_dir(args), args.runner)
    helper.check_library()
    return library, helper


# --- fill ----------------------------------------------------------------------------------


def _manifest_path(work_dir: Path, asset_set: str) -> Path:
    return work_dir / f"assets-{asset_set}.json"


def _import_images(helper: photos.Helper, workload: Workload, asset_set: str) -> list[str]:
    count = workload.asset_sets[asset_set]
    with tempfile.TemporaryDirectory(prefix="images-", dir=helper.work_dir) as tmp:
        files = [Path(tmp) / f"{asset_set}-{index:04d}.png" for index in range(count)]
        for index, path in enumerate(files):
            path.write_bytes(core.image_bytes(workload.seed, asset_set, index))
        result = helper.change("import", {"files": [str(path) for path in files]})
    imported = {
        int(row["index"]): str(row["asset_id"])
        for row in photos.json_lines(result.stdout)
        if row["status"] == "ok"
    }
    if result.failure or len(imported) != count:
        raise BenchError(
            f"Imported {len(imported)} of {count} images ({result.failure or 'import errors'}): "
            f"{result.stderr.strip()[:300]} Start again with a new, empty library."
        )
    return [imported[index] for index in range(count)]


def _cmd_fill(args: argparse.Namespace) -> None:
    workload = core.load_workload(WORKLOAD_PATH)
    _library, helper = _open_bench_library(args)
    manifest = _manifest_path(helper.work_dir, args.asset_set)
    if manifest.exists():
        raise BenchError(f"The {args.asset_set} set is already filled ({manifest.name}).")
    asset_ids = _import_images(helper, workload, args.asset_set)
    core.write_new_json(manifest, {"workload_sha256": workload.sha256, "asset_ids": asset_ids})
    print(f"Imported {len(asset_ids)} images into the {args.asset_set} set.")


def _load_assets(work_dir: Path, asset_set: str, workload: Workload) -> list[str]:
    path = _manifest_path(work_dir, asset_set)
    if not path.exists():
        raise BenchError(f"No {asset_set} set in this work directory; run fill --set {asset_set}.")
    manifest = core.read_json(path)
    if manifest.get("workload_sha256") != workload.sha256:
        raise BenchError(f"The {asset_set} set was filled for another workload file.")
    return [str(asset_id) for asset_id in manifest["asset_ids"]]


# --- run -----------------------------------------------------------------------------------


def _visibility_check(
    kind: str, done: list[Operation], prefix: str
) -> Callable[[sqlite3.Connection], bool]:
    if kind == "favorite":
        uuids = {op.uuid for op in done}
        return lambda conn: uuids <= photos.favorite_uuids(conn)
    members = {(op.album_title, op.uuid) for op in done}
    return lambda conn: members <= photos.album_members(conn, prefix)


class Bench:
    """One run: the library, the program that writes to it, and the assets to use."""

    def __init__(
        self, library: Path, helper: photos.Helper, workload: Workload, asset_ids: list[str]
    ) -> None:
        self.library = library
        self.helper = helper
        self.workload = workload
        self.asset_ids = asset_ids

    def reset(self, prefix: str) -> None:
        """Clear the favorites and wait for it, so that every variant starts from one state."""
        self.helper.require_change("prepare", {"asset_ids": self.asset_ids, "album_prefix": prefix})
        uuids = {Operation(asset_id).uuid for asset_id in self.asset_ids}
        lag = photos.wait_until_visible(
            self.library, lambda conn: uuids.isdisjoint(photos.favorite_uuids(conn))
        )
        if lag is None:
            raise BenchError("Cleared favorites did not become visible in Photos.sqlite.")

    def run_operation(self, kind: str, variant: Variant, prefix: str) -> Json:
        ops = core.plan_operations(kind, self.asset_ids, self.workload, prefix)
        write = photos.write_with_jxa if variant.engine == "jxa" else photos.write_with_photokit
        batch = write(self.helper, kind, ops, ops_per_call=variant.ops_per_call)
        done = [op for op, row in zip(ops, batch.outcomes, strict=True) if row.ms is not None]
        lag = None
        if done:
            is_visible = _visibility_check(kind, done, prefix)
            lag = photos.wait_until_visible(self.library, is_visible)
        return {**core.summarize(batch.outcomes, batch.process_s), "visible_after_s": lag}

    def run_variant(self, variant: Variant, run_id: str) -> Json:
        prefix = f"{self.workload.album_prefix}{run_id}/{variant.name}/"
        self.reset(prefix)
        operations = {
            kind: self.run_operation(kind, variant, prefix) for kind in self.workload.operations
        }
        return {
            "engine": variant.engine,
            "ops_per_call": variant.ops_per_call,
            "total_s": round(sum(row["total_s"] for row in operations.values()), 3),
            "operations": operations,
        }


def _select_variants(workload: Workload, names: list[str] | None) -> list[Variant]:
    unknown = set(names or ()) - {variant.name for variant in workload.variants}
    if unknown:
        raise BenchError(f"Unknown variant: {', '.join(sorted(unknown))}")
    return [v for v in workload.variants if not names or v.name in names]


def _cmd_run(args: argparse.Namespace) -> None:
    workload = core.load_workload(WORKLOAD_PATH)
    variants = _select_variants(workload, args.variants)
    core.require_absent(args.output)
    library, helper = _open_bench_library(args)
    asset_ids = _load_assets(helper.work_dir, args.asset_set, workload)
    # Fails before any write when Photos.sqlite cannot be read.
    schema = verify_photos_library_schema(library)
    bench = Bench(library, helper, workload, asset_ids)
    run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    result: Json = {
        "schema_version": core.RESULT_SCHEMA,
        "workload_sha256": workload.sha256,
        "asset_set": args.asset_set,
        "run_id": run_id,
        "macos": platform.mac_ver()[0],
        "machine": platform.machine(),
        "library_asset_count": schema["asset_count"],
        "complete": False,
        "variants": {},
    }
    try:
        for variant in variants:
            print(f"Running {variant.name} ...", file=sys.stderr)
            result["variants"][variant.name] = bench.run_variant(variant, run_id)
        result["complete"] = True
    finally:
        # Finished variants are worth keeping when a later one stops the run.
        if result["variants"]:
            core.write_new_json(args.output, result)


# --- inspect, compare ------------------------------------------------------------------------


def _print_or_write(data: Json, output: Path | None) -> None:
    if output is None:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        core.write_new_json(output, data)


def _cmd_inspect(args: argparse.Namespace) -> None:
    if args.output is not None:
        core.require_absent(args.output)
    helper = photos.compile_helper(_work_dir(args), args.runner)
    jxa = photos.list_jxa_albums(args.runner)
    _print_or_write(core.diff_albums(jxa, helper.query("albums")), args.output)


def _cmd_compare(args: argparse.Namespace) -> None:
    workload = core.load_workload(WORKLOAD_PATH)
    tuning = core.read_json(args.tuning)
    if args.final is None:
        report: Json = {"chosen_variant": core.choose_variant(tuning, workload)}
    else:
        report = core.compare_results(tuning, core.read_json(args.final), workload)
    _print_or_write(report, None)


# --- check-errors ----------------------------------------------------------------------------


def _describe(batch: photos.WriteBatch) -> Json:
    row = batch.outcomes[0]
    outcome = "ok" if not row.error else "crash" if row.error.startswith("crash:") else "error"
    return {"outcome": outcome, "error": row.error, "album_id": row.album_id}


def _try_jxa(helper: photos.Helper, kind: str, op: Operation) -> Json:
    """Try one operation through JXA; a crash there usually ends Photos and not `osascript`."""
    photos.start_photos(helper.runner)
    before = photos.photos_pid(helper.runner)
    row = _describe(photos.write_with_jxa(helper, kind, [op], ops_per_call=1))
    if before and photos.photos_pid(helper.runner) != before:
        return {**row, "outcome": "crash", "error": f"crash:Photos ({row['error']})"}
    return row


def _try_case(helper: photos.Helper, kind: str, op: Operation) -> Json:
    """Try one operation through both engines, each in its own process."""
    return {
        "jxa": _try_jxa(helper, kind, op),
        "photokit": _describe(photos.write_with_photokit(helper, kind, [op], ops_per_call=1)),
    }


def _try_hidden_asset(helper: photos.Helper, asset_id: str) -> Json:
    helper.require_change("set-hidden", {"asset_id": asset_id, "hidden": True})
    try:
        op = Operation(asset_id)
        case = _try_case(helper, "favorite", op)
        included = photos.write_with_photokit(
            helper, "favorite", [op], ops_per_call=1, include_hidden=True
        )
        return {**case, "photokit_include_hidden": _describe(included)}
    finally:
        helper.require_change("set-hidden", {"asset_id": asset_id, "hidden": False})


def _try_special_album(helper: photos.Helper, asset_id: str, kind: str, album: Json | None) -> Json:
    if album is None:
        return {"skipped": f"no {kind} album in this library"}
    op = Operation(asset_id, str(album["title"]), str(album["id"]))
    return {"target_album_id": op.album_id, **_try_case(helper, "add_to_album", op)}


def _try_duplicate_title(helper: photos.Helper, asset_ids: list[str], prefix: str) -> Json:
    title = f"{prefix}duplicate"
    ops = [Operation(asset_id, title) for asset_id in asset_ids[:2]]
    created = photos.write_with_photokit(helper, "create_album", ops, ops_per_call=2)
    if any(row.error for row in created.outcomes):
        raise BenchError(f"Could not create two albums with one title: {created.outcomes[0].error}")
    return _try_case(helper, "add_to_album", Operation(asset_ids[2], title))


def _cmd_check_errors(args: argparse.Namespace) -> None:
    workload = core.load_workload(WORKLOAD_PATH)
    core.require_absent(args.output)
    _library, helper = _open_bench_library(args)
    asset_ids = _load_assets(helper.work_dir, "tuning", workload)
    run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    prefix = f"{workload.album_prefix}{run_id}/errors/"
    cases: Json = {}
    report: Json = {"macos": platform.mac_ver()[0], "complete": False, "cases": cases}
    try:
        cases["missing_asset"] = _try_case(helper, "favorite", Operation(photos.MISSING_ASSET_ID))
        cases["hidden_asset"] = _try_hidden_asset(helper, asset_ids[0])
        special = helper.query("special-albums")
        cases["smart_album"] = _try_special_album(helper, asset_ids[1], "smart", special["smart"])
        cases["duplicate_title"] = _try_duplicate_title(helper, asset_ids, prefix)
        cases["shared_album"] = _try_special_album(
            helper, asset_ids[1], "shared", special["shared"]
        )
        report["complete"] = True
    finally:
        # A recorded crash must survive a later step that stops the check.
        if cases:
            core.write_new_json(args.output, report)


# --- permission, launch-agent ------------------------------------------------------------------


def _cmd_permission(args: argparse.Namespace) -> None:
    helper = photos.compile_helper(_work_dir(args), args.runner)
    print(json.dumps(helper.query("permission", flags=("--request",) if args.request else ())))


def _cmd_launch_agent(args: argparse.Namespace) -> None:
    command = args.program[1:] if args.program[:1] == ["--"] else args.program
    if not command or not Path(command[0]).is_absolute():
        raise BenchError("Give the command after `--`, starting with an absolute program path.")
    core.require_absent(args.output)
    log_dir = args.log_dir.expanduser().resolve()
    log_dir.mkdir(parents=True, exist_ok=True)
    plist = build_plist_dict(AGENT_LABEL, command, log_dir=log_dir)
    # `python -m scripts.photokit_bench` only works from the repository root.
    plist["WorkingDirectory"] = str(REPO_ROOT)
    core.write_new_file(args.output, plistlib.dumps(plist))
    print(f"Wrote {args.output.name} with label {AGENT_LABEL}; it was not loaded.")


# --- Parser ------------------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m scripts.photokit_bench", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(
        name: str, handler: Callable[[argparse.Namespace], None], text: str
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(handler=handler)
        return sub

    def add_photos(
        name: str, handler: Callable[[argparse.Namespace], None], text: str, *, writes: bool
    ) -> argparse.ArgumentParser:
        sub = add(name, handler, text)
        sub.add_argument("--work-dir", required=True, help="Directory for the program and sets.")
        if writes:
            sub.add_argument(
                core.CONFIRM_FLAG,
                dest="confirmed",
                action="store_true",
                help="Confirm that the System Photo Library may be changed and thrown away.",
            )
        return sub

    fill = add_photos("fill", _cmd_fill, "Import one set of generated images.", writes=True)
    run = add_photos("run", _cmd_run, "Run the workload and write a result file.", writes=True)
    for sub in (fill, run):
        sub.add_argument("--set", dest="asset_set", choices=("tuning", "final"), required=True)
    run.add_argument("--variant", dest="variants", action="append", help="Repeat to select some.")
    run.add_argument("--output", type=Path, required=True)
    errors = add_photos(
        "check-errors", _cmd_check_errors, "Try writes that should fail.", writes=True
    )
    errors.add_argument("--output", type=Path, required=True)
    inspect = add_photos(
        "inspect", _cmd_inspect, "Compare the albums both sides see; read-only.", writes=False
    )
    inspect.add_argument("--output", type=Path)
    permission = add_photos(
        "permission", _cmd_permission, "Print the Photos permission state.", writes=False
    )
    permission.add_argument("--request", action="store_true", help="Ask for access if undecided.")
    compare = add("compare", _cmd_compare, "Judge the final result against the threshold.")
    compare.add_argument("tuning", type=Path)
    compare.add_argument(
        "final", type=Path, nargs="?", help="Leave out to only print the variant to use."
    )
    agent = add("launch-agent", _cmd_launch_agent, "Write a LaunchAgent plist for a command.")
    agent.add_argument("--output", type=Path, required=True)
    agent.add_argument("--log-dir", type=Path, required=True)
    agent.add_argument("program", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None, *, runner: photos.Runner = subprocess.run) -> int:
    args = _build_parser().parse_args(argv)
    args.runner = runner
    try:
        args.handler(args)
    except (CloudAlbumSyncError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0
