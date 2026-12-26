"""Library guard, workload, images, statistics and result comparison; never talks to Photos."""

from __future__ import annotations

import hashlib
import json
import random
import struct
import zlib
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cloudalbumsync.album_paths import normalize_album_name
from cloudalbumsync.canary import detect_system_photo_library
from cloudalbumsync.exceptions import CloudAlbumSyncError

LIBRARY_PREFIX = "CAS-Bench"
CONFIRM_FLAG = "--confirm-disposable-library"
OPERATIONS = ("create_album", "add_to_album", "favorite")
ENGINES = ("jxa", "photokit")
METRICS = ("p50_ms", "p95_ms")
RESULT_SCHEMA = 1
IMAGE_SIDE = 64

# Rows and result files are JSON objects, so their values are typed as `Any`.
Json = dict[str, Any]


class BenchError(CloudAlbumSyncError):
    """The benchmark cannot start, continue or be judged."""


# --- Library guard -------------------------------------------------------------------------


def require_disposable_library(
    *, confirmed: bool, detect: Callable[[], Path | None] | None = None
) -> Path:
    """Return the System Photo Library, or raise unless it is confirmed to be disposable."""
    if not confirmed:
        raise BenchError(f"This command changes the photo library; pass {CONFIRM_FLAG}.")
    library = (detect or detect_system_photo_library)()
    if library is None:
        raise BenchError("The System Photo Library could not be determined; refusing to run.")
    if not library.is_dir():
        raise BenchError(f"The System Photo Library does not exist: {library.name}")
    # A bench-named link to a real library must not pass, so the resolved name counts too.
    for name in (library.name, library.resolve().name):
        if not name.startswith(LIBRARY_PREFIX):
            raise BenchError(
                f"The System Photo Library is {name!r}; its name must start with "
                f"{LIBRARY_PREFIX!r}. Refusing to run."
            )
    return library


# --- Workload ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Variant:
    name: str
    engine: str
    ops_per_call: int


@dataclass(frozen=True, slots=True)
class Workload:
    sha256: str
    seed: int
    asset_sets: Mapping[str, int]
    album_prefix: str
    assets_per_album: int
    operations: tuple[str, ...]
    variants: tuple[Variant, ...]
    threshold_metric: str
    min_speedup: float


@dataclass(frozen=True, slots=True)
class Operation:
    """One write: `album_title` is empty for favorites; `album_id` overrides the title lookup."""

    asset_id: str
    album_title: str = ""
    album_id: str = ""

    @property
    def uuid(self) -> str:
        return self.asset_id.split("/", 1)[0]


def _parse_workload(raw: bytes) -> Workload:
    data = json.loads(raw)
    return Workload(
        sha256=hashlib.sha256(raw).hexdigest(),
        seed=int(data["seed"]),
        asset_sets={name: int(data["asset_sets"][name]) for name in ("tuning", "final")},
        album_prefix=str(data["album_prefix"]),
        assets_per_album=int(data["assets_per_album"]),
        operations=tuple(data["operations"]),
        variants=tuple(
            Variant(str(v["name"]), str(v["engine"]), int(v["ops_per_call"]))
            for v in data["variants"]
        ),
        threshold_metric=str(data["threshold"]["metric"]),
        min_speedup=float(data["threshold"]["min_speedup"]),
    )


def _workload_problem(workload: Workload) -> str:
    sizes = workload.asset_sets.values()
    per_album = workload.assets_per_album
    checks = {
        "operations": sorted(workload.operations) == sorted(OPERATIONS)
        # Assets can only be added to albums that an earlier step created.
        and workload.operations.index("create_album") < workload.operations.index("add_to_album"),
        "variants": all(v.engine in ENGINES and v.ops_per_call > 0 for v in workload.variants),
        "threshold": workload.threshold_metric in METRICS and workload.min_speedup > 0,
        "assets_per_album": per_album > 1 and all(n > 0 and n % per_album == 0 for n in sizes),
        "album_prefix": workload.album_prefix.startswith("CAS-BENCH/"),
    }
    return ", ".join(name for name, valid in checks.items() if not valid)


def load_workload(path: Path) -> Workload:
    """Read and check the workload; its hash covers the exact bytes of the file."""
    try:
        workload = _parse_workload(path.read_bytes())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BenchError(f"Cannot read workload {path.name}: {type(exc).__name__}: {exc}") from exc
    problem = _workload_problem(workload)
    if problem:
        raise BenchError(f"Invalid workload {path.name}: {problem}")
    return workload


def plan_operations(
    kind: str, asset_ids: Sequence[str], workload: Workload, prefix: str
) -> list[Operation]:
    """List the operations of one kind in order.

    The shipped script can only create an album while adding a photo to it, so `create_album`
    includes the first photo of the album for every variant.
    """
    if kind == "favorite":
        return [Operation(asset_id) for asset_id in asset_ids]
    size = workload.assets_per_album
    return [
        Operation(asset_id, f"{prefix}{index // size:04d}")
        for index, asset_id in enumerate(asset_ids)
        if (index % size == 0) == (kind == "create_album")
    ]


# --- Images --------------------------------------------------------------------------------


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def image_bytes(seed: int, asset_set: str, index: int) -> bytes:
    """Return a PNG of random pixels that depends only on the arguments."""
    pixels = random.Random(f"{seed}:{asset_set}:{index}")
    rows = b"".join(b"\0" + pixels.randbytes(3 * IMAGE_SIDE) for _ in range(IMAGE_SIDE))
    # One stored (uncompressed) block, because compressed bytes differ between zlib versions.
    length = struct.pack("<HH", len(rows), len(rows) ^ 0xFFFF)
    data = b"\x78\x01\x01" + length + rows + struct.pack(">I", zlib.adler32(rows))
    header = struct.pack(">IIBBBBB", IMAGE_SIDE, IMAGE_SIDE, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", data)
        + _png_chunk(b"IEND", b"")
    )


# --- Statistics and result files --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome:
    """Result of one operation: `ms` is None when it failed, and `error` is empty when not."""

    ms: float | None
    error: str = ""
    album_id: str = ""


def percentile(values: Sequence[float], percent: float) -> float | None:
    """Percentile with linear interpolation between the closest ranks; None without values."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * percent / 100
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(outcomes: Sequence[Outcome], total_s: float) -> Json:
    """Summarize one kind of operation; percentiles cover successful operations only."""
    times = [row.ms for row in outcomes if row.ms is not None]
    errors = Counter(row.error for row in outcomes if row.error)
    return {
        "count": len(outcomes),
        "ok": len(times),
        "errors": dict(sorted(errors.items())),
        "p50_ms": percentile(times, 50),
        "p95_ms": percentile(times, 95),
        "total_s": round(total_s, 3),
    }


def require_absent(path: Path) -> None:
    if path.exists() or path.is_symlink():
        raise BenchError(f"{path.name} already exists; results are never overwritten.")


def write_new_file(path: Path, content: bytes) -> None:
    """Create a file; an existing one is never replaced, even if it appeared just now."""
    try:
        with path.open("xb") as handle:
            handle.write(content)
    except FileExistsError as exc:
        raise BenchError(f"{path.name} already exists; results are never overwritten.") from exc


def write_new_json(path: Path, data: Json) -> None:
    write_new_file(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def read_json(path: Path) -> Json:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise BenchError(f"Cannot read {path.name}: {type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise BenchError(f"{path.name} is not a JSON object")
    return data


# --- Comparison ------------------------------------------------------------------------------


def _require_comparable(result: Json, asset_set: str, workload: Workload) -> None:
    if result.get("schema_version") != RESULT_SCHEMA:
        raise BenchError(f"The {asset_set} file is not a result file of this tool version.")
    if result.get("workload_sha256") != workload.sha256:
        raise BenchError(f"The {asset_set} result was measured with a different workload file.")
    if result.get("asset_set") != asset_set:
        raise BenchError(f"Expected a result for the {asset_set} asset set.")
    if result.get("complete") is not True:
        raise BenchError(f"The {asset_set} result is incomplete.")
    if "jxa" not in result.get("variants", {}):
        raise BenchError(f"The {asset_set} result has no jxa variant.")


def _variant_problems(name: str, variant: Json, workload: Workload) -> list[str]:
    problems = []
    for kind in workload.operations:
        row = variant["operations"][kind]
        if row["errors"]:
            problems.append(f"{name} {kind}: errors {row['errors']}")
        elif row["visible_after_s"] is None:
            problems.append(f"{name} {kind}: writes did not become visible in Photos.sqlite")
        elif not row[workload.threshold_metric]:
            problems.append(f"{name} {kind}: no {workload.threshold_metric}")
    return problems


def _speedup(variants: Json, name: str, kind: str, metric: str) -> float:
    jxa = float(variants["jxa"]["operations"][kind][metric])
    return jxa / float(variants[name]["operations"][kind][metric])


def choose_variant(result: Json, workload: Workload) -> str:
    """Pick the clean PhotoKit variant whose weakest operation gains the most over JXA."""
    _require_comparable(result, "tuning", workload)
    variants = result["variants"]
    jxa_problems = _variant_problems("jxa", variants["jxa"], workload)
    if jxa_problems:
        raise BenchError(f"Cannot choose from the tuning result: {jxa_problems[0]}")
    metric = workload.threshold_metric
    scores = {
        name: min(_speedup(variants, name, kind, metric) for kind in workload.operations)
        for name, variant in variants.items()
        if name != "jxa" and not _variant_problems(name, variant, workload)
    }
    if not scores:
        raise BenchError("The tuning result has no PhotoKit variant without errors.")
    chosen: str = max(scores, key=lambda name: scores[name])
    return chosen


def _judge_operation(variants: Json, name: str, kind: str, workload: Workload) -> Json:
    metric = workload.threshold_metric
    speedup = _speedup(variants, name, kind, metric)
    return {
        "metric": metric,
        "jxa": variants["jxa"]["operations"][kind][metric],
        "photokit": variants[name]["operations"][kind][metric],
        "speedup": round(speedup, 2),
        "reaches_threshold": speedup >= workload.min_speedup,
    }


def compare_results(tuning: Json, final: Json, workload: Workload) -> Json:
    """Choose the transaction size on the tuning set, then judge it on the final set."""
    if tuning.get("workload_sha256") != final.get("workload_sha256"):
        raise BenchError("The two results were measured with different workload files.")
    chosen = choose_variant(tuning, workload)
    _require_comparable(final, "final", workload)
    variants = final["variants"]
    if chosen not in variants:
        raise BenchError(f"The final result has no {chosen} variant, which the tuning set chose.")
    report: Json = {
        "workload_sha256": workload.sha256,
        "chosen_variant": chosen,
        "min_speedup": workload.min_speedup,
        "problems": [
            problem
            for name in ("jxa", chosen)
            for problem in _variant_problems(name, variants[name], workload)
        ],
        "operations": {},
    }
    if report["problems"]:
        return {**report, "verdict": "inconclusive"}
    report["operations"] = {
        kind: _judge_operation(variants, chosen, kind, workload) for kind in workload.operations
    }
    passed = all(row["reaches_threshold"] for row in report["operations"].values())
    return {**report, "verdict": "go" if passed else "no-go"}


# --- Album listing -----------------------------------------------------------------------------


def _album_uuid(row: Json) -> str:
    return str(row["id"]).split("/", 1)[0].upper()


def _album_place(row: Json) -> tuple[str, bool]:
    return normalize_album_name(str(row["title"])), bool(row["in_folder"])


def _pair_by(
    key: Callable[[Json], object], left: list[Json], right: list[Json]
) -> list[tuple[Json, Json]]:
    """Remove and return the rows whose key occurs exactly once on each side."""
    left_counts, right_counts = Counter(map(key, left)), Counter(map(key, right))
    by_key = {key(row): row for row in right}
    pairs = [
        (row, by_key[key(row)])
        for row in left
        if left_counts[key(row)] == 1 and right_counts[key(row)] == 1
    ]
    for row, other in pairs:
        left.remove(row)
        right.remove(other)
    return pairs


def _duplicate_titles(rows: list[Json]) -> dict[str, int]:
    counts = Counter(normalize_album_name(str(row["title"])) for row in rows)
    return {title: count for title, count in sorted(counts.items()) if count > 1}


def diff_albums(jxa: list[Json], photokit: list[Json]) -> Json:
    """Match albums by id, then by the UUID in the id, then by a title that is unique."""
    left, right = list(jxa), list(photokit)
    _pair_by(lambda row: row["id"], left, right)
    different = _pair_by(_album_uuid, left, right) + _pair_by(_album_place, left, right)
    return {
        "jxa": jxa,
        "photokit": photokit,
        "different_ids": [
            {"title": row["title"], "jxa_id": row["id"], "photokit_id": other["id"]}
            for row, other in different
        ],
        "only_jxa": left,
        "only_photokit": right,
        "duplicate_titles": {
            "jxa": _duplicate_titles(jxa),
            "photokit": _duplicate_titles(photokit),
        },
    }
