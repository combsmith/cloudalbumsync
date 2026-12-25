"""Pure helpers behind the `--probe-remote` archive sample: selection, batching, parsing."""

from __future__ import annotations

import shlex
from datetime import date, timedelta

import pytest

from cloudalbumsync.models import DriftExample, RemoteDriftResult, SyncedAssetRecord
from cloudalbumsync.remote_sample import (
    MAX_EXAMPLE_PATHS,
    MAX_REMOTE_COMMAND_BYTES,
    RECENT_ASSETS,
    ROTATING_ASSETS,
    STAT_TEMPLATES,
    StatReply,
    batch_paths,
    is_sendable_relpath,
    parse_hash_reply,
    parse_stat_reply,
    redact_drift,
    redact_relpath,
    select_assets,
    select_files,
    summarize_drift,
)

LIB_UUID = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
OTHER_LIB = "99999999-8888-4777-8666-555555555555"
MONDAY = date(2027, 3, 1)


def _asset(n: int, *, synced_at: float = 0.0, files: tuple[str, ...] = ()) -> SyncedAssetRecord:
    return SyncedAssetRecord(
        uuid=f"{n:08X}-0000-4000-8000-000000000000",
        apple_mod_ts=1.0,
        metadata_sig="sig",
        exported_relpaths=files or (f"2024/07/05/IMG_{n:05d}.heic",),
        synced_at=synced_at,
    )


def _uuids(assets: list[SyncedAssetRecord]) -> list[str]:
    return [a.uuid for a in assets]


# --- selection ----------------------------------------------------------------------------


def test_selection_is_deterministic_and_order_independent() -> None:
    assets = [_asset(n, synced_at=float(n)) for n in range(600)]
    first = select_assets(assets, LIB_UUID, MONDAY)
    assert len(first) == len(set(_uuids(first)))
    assert ROTATING_ASSETS <= len(first) <= ROTATING_ASSETS + RECENT_ASSETS
    assert first == select_assets(list(reversed(assets)), LIB_UUID, MONDAY)
    assert first == select_assets(assets, LIB_UUID, MONDAY + timedelta(days=6))
    assert _uuids(first) != _uuids(select_assets(assets, OTHER_LIB, MONDAY))


@pytest.mark.parametrize("size", [ROTATING_ASSETS + 1, 2 * ROTATING_ASSETS, 1000])
def test_next_week_selects_differently(size: int) -> None:
    assets = [_asset(n) for n in range(size)]
    this_week = set(_uuids(select_assets(assets, LIB_UUID, MONDAY, recent=0)))
    next_week = set(_uuids(select_assets(assets, LIB_UUID, MONDAY + timedelta(days=7), recent=0)))
    assert len(this_week) == len(next_week) == ROTATING_ASSETS
    assert this_week != next_week


def test_rotation_crosses_iso_year_boundary() -> None:
    # 2026 has an ISO week 53, so week numbers alone would not advance evenly.
    assets = [_asset(n) for n in range(50)]
    last, first = date(2026, 12, 28), date(2027, 1, 4)
    assert last.isocalendar().week == 53 and first.isocalendar().week == 1
    a = set(_uuids(select_assets(assets, LIB_UUID, last, rotating=10, recent=0)))
    b = set(_uuids(select_assets(assets, LIB_UUID, first, rotating=10, recent=0)))
    assert not a & b


def test_rotation_visits_whole_archive_before_repeating() -> None:
    assets = [_asset(n) for n in range(95)]
    seen: set[str] = set()
    for week in range(10):
        day = MONDAY + timedelta(weeks=week)
        seen.update(_uuids(select_assets(assets, LIB_UUID, day, rotating=10, recent=0)))
    assert len(seen) == 95


def test_archive_growth_barely_moves_the_window() -> None:
    assets = [_asset(n) for n in range(5000)]
    before = set(_uuids(select_assets(assets, LIB_UUID, MONDAY, recent=0)))
    after = set(_uuids(select_assets([*assets, _asset(9999)], LIB_UUID, MONDAY, recent=0)))
    assert len(before & after) >= ROTATING_ASSETS - 2


def test_small_library_is_fully_selected_once() -> None:
    assets = [_asset(n) for n in range(7)]
    assert sorted(_uuids(select_assets(assets, LIB_UUID, MONDAY))) == sorted(_uuids(assets))
    assert select_assets([], LIB_UUID, MONDAY) == []


def test_recent_assets_are_always_included() -> None:
    assets = [_asset(n, synced_at=float(n)) for n in range(500)]
    chosen = set(_uuids(select_assets(assets, LIB_UUID, MONDAY)))
    assert {_asset(n).uuid for n in range(500 - RECENT_ASSETS, 500)} <= chosen


def test_select_files_drops_spooled_and_duplicate_paths() -> None:
    assets = [
        _asset(1, files=("2024/01/01/a.heic", "2024/01/01/a.heic.xmp")),
        _asset(2, files=("2024/01/01/a.heic", "2024/01/01/b.mov")),
    ]
    files = select_files(assets, LIB_UUID, MONDAY, {"2024/01/01/b.mov"})
    assert sorted(files) == ["2024/01/01/a.heic", "2024/01/01/a.heic.xmp"]


# --- path screening and batching ----------------------------------------------------------


@pytest.mark.parametrize(
    "relpath",
    [
        "2024/07/05/Été (1)_ABCD1234.heic",
        "2024/07/05/E\u0301te\u0301.heic",
        '2024/07/05/it\'s "q" $HOME `x`.jpg',
        "-rf.jpg",
        "2024/07/05/line\u2028separator.jpg",
        "2024/07/05/raw\udcff.jpg",
    ],
)
def test_awkward_names_are_sendable(relpath: str) -> None:
    assert is_sendable_relpath(relpath)


@pytest.mark.parametrize(
    "relpath",
    [
        "",
        "/etc/passwd",
        "../x.jpg",
        "2024/../../x.jpg",
        "2024/./x.jpg",
        "2024//x.jpg",
        "a\nb.jpg",
        "a\tb.jpg",
        "a\x7f.jpg",
        "a\x85.jpg",
        "a\\b.jpg",
        "a\ud800.jpg",
        "x" * 5000,
    ],
)
def test_unsafe_names_are_never_sendable(relpath: str) -> None:
    assert not is_sendable_relpath(relpath)


def test_batches_stay_below_the_command_limit_and_keep_every_path() -> None:
    template = STAT_TEMPLATES["Linux"]
    paths = [f"/volume1/photos/2024/07/05/É'{n:05d}.heic" for n in range(3000)]
    batches = list(batch_paths(template, paths))
    assert len(batches) > 1
    assert [p for b in batches for p in b] == paths
    for batch in batches:
        command = " ".join(shlex.quote(a) for a in [*template, *batch])
        assert len(command.encode()) <= MAX_REMOTE_COMMAND_BYTES < 96 * 1024
    assert list(batch_paths(template, [])) == []


# --- recorded tool output -----------------------------------------------------------------

ROOT = "/volume1/photos/2024/07/05"
PRESENT = f"{ROOT}/Été.heic"
GONE_ACCENT = f"{ROOT}/gone É (1).heic"
GONE_QUOTE = f"{ROOT}/gone it's.jpg"
GONE_MIXED = f'{ROOT}/gone it\'s "q" $x É.jpg'
GONE_PLAIN = f"{ROOT}/plain.jpg"
NOT_DIR = f"{ROOT}/Été.heic/x"
DENIED = f"{ROOT}/private/x"
ASKED = {PRESENT, GONE_ACCENT, GONE_QUOTE, GONE_MIXED, GONE_PLAIN, NOT_DIR, DENIED}
STDOUT = f"3 {PRESENT}\n"

# GNU coreutils 9.7, LC_ALL=C: non-ASCII bytes are octal-escaped.
GNU_C = rf"""stat: cannot statx '{ROOT}/gone '$'\303\211'' (1).heic': No such file or directory
stat: cannot statx "{ROOT}/gone it's.jpg": No such file or directory
stat: cannot statx '{ROOT}/gone it'\''s "q" $x '$'\303\211''.jpg': No such file or directory
stat: cannot statx '{ROOT}/plain.jpg': No such file or directory
stat: cannot statx '{ROOT}/'$'\303\211''t'$'\303\251''.heic/x': Not a directory
stat: cannot statx '{ROOT}/private/x': Permission denied
"""
# GNU coreutils 9.7, LC_ALL=C.UTF-8.
GNU_UTF8 = rf"""stat: cannot statx '{ROOT}/gone É (1).heic': No such file or directory
stat: cannot statx "{ROOT}/gone it's.jpg": No such file or directory
stat: cannot statx '{ROOT}/gone it'\''s "q" $x É.jpg': No such file or directory
stat: cannot statx '{ROOT}/plain.jpg': No such file or directory
stat: cannot statx '{ROOT}/Été.heic/x': Not a directory
stat: cannot statx '{ROOT}/private/x': Permission denied
"""
# BusyBox 1.37.0: names are printed raw between single quotes.
BUSYBOX = f"""stat: can't stat '{ROOT}/gone É (1).heic': No such file or directory
stat: can't stat '{ROOT}/gone it's.jpg': No such file or directory
stat: can't stat '{ROOT}/gone it's "q" $x É.jpg': No such file or directory
stat: can't stat '{ROOT}/plain.jpg': No such file or directory
stat: can't stat '{ROOT}/Été.heic/x': Not a directory
stat: can't stat '{ROOT}/private/x': Permission denied
"""
# FreeBSD stat(1): unquoted `warn("%s: stat", file)`.
FREEBSD = f"""stat: {ROOT}/gone É (1).heic: stat: No such file or directory
stat: {ROOT}/gone it's.jpg: stat: No such file or directory
stat: {ROOT}/gone it's "q" $x É.jpg: stat: No such file or directory
stat: {ROOT}/plain.jpg: stat: No such file or directory
stat: {ROOT}/Été.heic/x: stat: Not a directory
stat: {ROOT}/private/x: stat: Permission denied
"""
# Older GNU releases: C-style escapes in the C locale, curly quotes in UTF-8.
GNU_OLD_C = rf"""stat: cannot stat '{ROOT}/gone \303\211 (1).heic': No such file or directory
stat: cannot stat '{ROOT}/gone it\'s.jpg': No such file or directory
stat: cannot stat '{ROOT}/gone it\'s "q" $x \303\211.jpg': No such file or directory
stat: cannot stat '{ROOT}/plain.jpg': No such file or directory
"""
GNU_OLD_UTF8 = GNU_OLD_C.replace("stat '", "stat \u2018").replace("': No", "\u2019: No")


@pytest.mark.parametrize(
    "stderr",
    [GNU_C, GNU_UTF8, BUSYBOX, FREEBSD, GNU_OLD_C, GNU_OLD_UTF8],
    ids=["gnu-c", "gnu-utf8", "busybox", "freebsd", "gnu-old-c", "gnu-old-utf8"],
)
def test_recorded_stat_output(stderr: str) -> None:
    reply = parse_stat_reply(STDOUT, stderr, ASKED)
    assert reply.sizes == {PRESENT: 3}
    # Permission denied and "Not a directory" are not proof that a file is gone.
    assert reply.missing == {GONE_ACCENT, GONE_QUOTE, GONE_MIXED, GONE_PLAIN}


@pytest.mark.parametrize(
    "stderr",
    [
        "sh: stat: not found\n",
        "sh: /usr/bin/stat: No such file or directory\n",
        "stat: Aufruf von statx für '/volume1/photos/2024/07/05/plain.jpg' nicht möglich\n",
        f"stat: cannot statx '{ROOT}/never-asked.jpg': No such file or directory\n",
        f"cat: '{GONE_PLAIN}': No such file or directory\n",
        "stat: cannot statx '': No such file or directory\n",
        "",
    ],
)
def test_unrecognised_errors_never_count_as_missing(stderr: str) -> None:
    assert parse_stat_reply("", stderr, ASKED) == StatReply({}, frozenset())


def test_stdout_must_match_a_requested_path_exactly() -> None:
    nfd = f"{ROOT}/E\u0301te\u0301.heic"
    out = f"9 {nfd}\nmotd banner\n-4 {GONE_PLAIN}\n12 {ROOT}/other.jpg\n"
    assert parse_stat_reply(out, "", ASKED).sizes == {}
    odd = f"{ROOT}/line\u2028separator.jpg"
    assert parse_stat_reply(f"5 {odd}\n", "", {odd}).sizes == {odd: 5}


# --- counts and redaction -----------------------------------------------------------------


def test_summarize_counts() -> None:
    files = ["ok.jpg", "short.jpg", "gone.jpg", "nobase.jpg", "nobase-gone.jpg", "denied.jpg"]
    drift = summarize_drift(
        files,
        StatReply(
            {"ok.jpg": 1, "short.jpg": 2, "nobase.jpg": 3},
            frozenset({"gone.jpg", "nobase-gone.jpg"}),
        ),
        {"ok.jpg": 1, "short.jpg": 20, "gone.jpg": 5, "denied.jpg": 7},
    )
    assert drift == RemoteDriftResult(
        state="drift",
        checked=5,
        missing=2,
        size_mismatch=1,
        no_baseline=2,
        not_verified=1,
        examples=(
            DriftExample("size_mismatch", "short.jpg"),
            DriftExample("missing", "gone.jpg"),
            DriftExample("missing", "nobase-gone.jpg"),
        ),
    )


def test_summarize_states() -> None:
    nothing = summarize_drift(["a", "b"], StatReply({}, frozenset()), {})
    assert (nothing.state, nothing.checked, nothing.not_verified) == ("unknown", 0, 2)
    clean = summarize_drift(["a", "b"], StatReply({"a": 1}, frozenset()), {})
    assert (clean.state, clean.no_baseline, clean.not_verified) == ("ok", 1, 1)
    assert not clean.found_drift


def test_examples_are_capped() -> None:
    files = [f"{n}.jpg" for n in range(MAX_EXAMPLE_PATHS + 10)]
    drift = summarize_drift(files, StatReply({}, frozenset(files)), {})
    assert drift.missing == len(files)
    assert len(drift.examples) == MAX_EXAMPLE_PATHS


@pytest.mark.parametrize(
    ("relpath", "expected"),
    [
        ("2024/07/05/Anna birthday_ABCD1234.heic", "2024/07/05/<FILE>.heic"),
        ("2024/7/5/IMG.heic.xmp", "2024/7/5/<FILE>.xmp"),
        ("2024/07/Anna/05/x.JPG", "2024/07/<FILE>.JPG"),
        ("Anna/2024/x.mov", "<FILE>.mov"),
        ("2024/07/05/2024/x.mov", "2024/07/05/<FILE>.mov"),
        ("2024/07/05/v1.Anna Smith", "2024/07/05/<FILE>"),
        ("noext", "<FILE>"),
    ],
)
def test_redact_relpath(relpath: str, expected: str) -> None:
    assert redact_relpath(relpath) == expected


def test_redact_drift_only_changes_examples() -> None:
    drift = RemoteDriftResult(
        state="drift", checked=1, missing=1, examples=(DriftExample("missing", "2024/07/05/a.jpg"),)
    )
    redacted = redact_drift(drift)
    assert redacted.examples == (DriftExample("missing", "2024/07/05/<FILE>.jpg"),)
    assert (redacted.state, redacted.checked, redacted.missing) == ("drift", 1, 1)


def test_parse_stat_reply_tolerates_crlf() -> None:
    err = "stat: cannot statx 'b.jpg': No such file or directory\r\n"
    reply = parse_stat_reply("12 a.jpg\r\n", err, {"a.jpg", "b.jpg"})
    assert reply.sizes == {"a.jpg": 12}
    assert reply.missing == frozenset({"b.jpg"})


def test_darwin_uses_bsd_stat_template() -> None:
    assert STAT_TEMPLATES["Darwin"] == STAT_TEMPLATES["FreeBSD"]
    assert "SunOS" not in STAT_TEMPLATES


def test_summarize_examples_are_sanitized() -> None:
    bad = "2026/01/01/a\udcff\u202eb.jpg"
    result = summarize_drift([bad], StatReply(sizes={}, missing=frozenset({bad})), {})
    shown = result.examples[0].relpath
    assert "\u202e" not in shown
    shown.encode("utf-8")


def test_recorded_hash_output() -> None:
    first, second = "a1" * 32, "b2" * 32
    odd = f"{ROOT}/two  spaces\u2028.xmp"
    asked = {PRESENT, odd}
    expected = {PRESENT: first, odd: second}
    # GNU and BusyBox `sha256sum`, GNU binary mode, then FreeBSD `sha256 -r`.
    for gap in ("  ", " *", " "):
        out = f"{first}{gap}{PRESENT}\n{second.upper()}{gap}{odd}\r\n"
        assert parse_hash_reply(out, asked) == expected


@pytest.mark.parametrize(
    "line",
    [
        f"{'a1' * 32}  {ROOT}/never-asked.xmp",
        f"{'a1' * 31}  {PRESENT}",
        f"{'g1' * 32}  {PRESENT}",
        f"SHA256 ({PRESENT}) = {'a1' * 32}",
        f"sha256sum: {PRESENT}: Permission denied",
        "",
    ],
)
def test_unrecognised_hash_output_is_ignored(line: str) -> None:
    assert parse_hash_reply(line + "\n", ASKED) == {}
