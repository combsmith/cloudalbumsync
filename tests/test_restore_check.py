"""Comparison of an archive with the live library, and `cas restore --verify` (#132)."""

from __future__ import annotations

import json
import socket
import subprocess
import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cloudalbumsync.album_paths import AlbumPath
from cloudalbumsync.archive_manifest import (
    ArchiveManifest,
    AssetMetadata,
    ManifestAsset,
    encode_manifest,
)
from cloudalbumsync.cli import main
from cloudalbumsync.models import PhotoSnapshotItem
from cloudalbumsync.remote_sample import is_sidecar
from cloudalbumsync.restore_check import (
    MAX_TEXT_ITEMS,
    NOT_CHECKED,
    FieldResult,
    FileCheck,
    MissingItem,
    RestoreReport,
    SidecarCounts,
    check_archive_only,
    compare_archive,
    count_sidecars,
    render_report,
)
from cloudalbumsync.sandbox import SANDBOX_MANIFEST, sandbox_restore_report

LIBRARY = "AAAAAAAA-0000-4000-8000-000000000000"
FIELDS = ("files", "keywords", "favorites", "albums")
ALPS = ("Immich", "Travel", "2026-Alps")
NFC = "Caf\u00e9"
NFD = unicodedata.normalize("NFD", NFC)


def uid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def archived(
    number: int = 1,
    *,
    relpaths: tuple[str, ...] | None = None,
    albums: tuple[tuple[str, ...], ...] = (),
    keywords: tuple[str, ...] = (),
    favorite: bool = False,
    known: bool = True,
    in_library: bool = True,
) -> ManifestAsset:
    metadata = AssetMetadata(
        albums=tuple(AlbumPath(path[:-1], path[-1]) for path in albums),
        keywords=keywords,
        favorite=favorite,
    )
    return ManifestAsset(
        uuid=uid(number),
        relpaths=(f"{number}.heic", f"{number}.heic.xmp") if relpaths is None else relpaths,
        apple_mod_ts=0.0,
        metadata_sig="sig",
        metadata=metadata if known else None,
        in_library=in_library,
    )


def photo(number: int = 1, **changes: Any) -> PhotoSnapshotItem:
    values: dict[str, Any] = {"album_paths": (), **changes}
    return PhotoSnapshotItem(uid(number), f"IMG_{number}.HEIC", "2026-12-23", **values)


def compare(
    assets: Collection[ManifestAsset],
    photos: Collection[PhotoSnapshotItem],
    *,
    missing: Collection[str] = (),
    unanswered: Collection[str] = (),
    sidecars: Mapping[str, Collection[str]] | None = None,
) -> RestoreReport:
    """Compare with every file present and every sidecar read as empty, unless told otherwise."""
    listed = {rel for asset in assets for rel in asset.relpaths}
    present = listed - set(missing) - set(unanswered)
    read = {rel: () for rel in present if is_sidecar(rel)} if sidecars is None else sidecars
    return compare_archive(
        ArchiveManifest(LIBRARY, 0.0, tuple(assets)),
        FileCheck(present=frozenset(present), missing=frozenset(missing)),
        read,
        {item.uuid: item for item in photos},
    )


def counts(result: FieldResult) -> tuple[int, int, int, int]:
    return result.expected, result.recovered, len(result.missing), result.not_verified


def names(result: FieldResult) -> list[tuple[str, ...]]:
    return [item.names for item in result.missing]


# --- files ---------------------------------------------------------------------------------------


def test_a_photo_is_recovered_only_with_all_its_files() -> None:
    report = compare(
        [archived(1), archived(2), archived(3), archived(4)],
        [photo(1), photo(2), photo(3), photo(4)],
        missing=["2.heic.xmp", "4.heic"],
        unanswered=["3.heic", "4.heic.xmp"],
    )
    # One absent file settles the photo, even if another got no answer.
    assert counts(report.files) == (4, 1, 2, 1)
    assert report.files.missing[0] == MissingItem(uid(2), "IMG_2.HEIC", ("2.heic.xmp",))
    assert names(report.files) == [("2.heic.xmp",), ("4.heic",)]
    assert report.files.percent == 25


def test_a_photo_without_recorded_files_is_missing() -> None:
    report = compare([archived(relpaths=())], [photo()])
    assert counts(report.files) == (1, 0, 1, 0)
    assert names(report.files) == [()]


def test_a_file_reported_both_ways_is_missing() -> None:
    both = FileCheck(present=frozenset({"1.heic"}), missing=frozenset({"1.heic"}))
    manifest = ArchiveManifest(LIBRARY, 0.0, (archived(relpaths=("1.heic",)),))
    report = compare_archive(manifest, both, {}, {uid(1): photo()})
    assert counts(report.files) == (1, 0, 1, 0)


# --- keywords ------------------------------------------------------------------------------------


def test_a_keyword_comes_from_a_sidecar_or_the_manifest() -> None:
    report = compare(
        [archived(keywords=("dog",))],
        [photo(keywords=("dog", "lake", "snow"))],
        sidecars={"1.heic.xmp": ("snow", "extra")},
    )
    assert counts(report.keywords) == (3, 2, 1, 0)
    assert names(report.keywords) == [("lake",)]


def test_keywords_found_only_in_the_manifest_are_counted_separately() -> None:
    report = compare(
        [archived(keywords=("dog", "snow"))],
        [photo(keywords=("dog", "lake", "snow"))],
        sidecars={"1.heic.xmp": ("snow", "lake")},
    )
    # "dog" is only in the manifest; the total and percentage are unchanged.
    assert counts(report.keywords) == (3, 3, 0, 0)
    assert report.keywords.manifest_only == 1
    assert report.keywords.to_dict()["manifest_only"] == 1
    assert "of the recovered, 1 found only in the manifest" in render_report(report)
    assert report.files.manifest_only is None
    assert "manifest_only" not in report.files.to_dict()


def test_every_sidecar_of_a_photo_is_used() -> None:
    asset = archived(relpaths=("1.heic", "1.heic.xmp", "1.mov.XMP"))
    sidecars = {"1.heic.xmp": ("dog",), "1.mov.XMP": ("snow",)}
    report = compare([asset], [photo(keywords=("dog", "snow"))], sidecars=sidecars)
    assert counts(report.keywords) == (2, 2, 0, 0)


@pytest.mark.parametrize(
    ("missing", "unanswered", "expected"),
    [
        ([], [], (2, 1, 0, 1)),  # the sidecar exists but could not be read
        ([], ["1.heic.xmp"], (2, 1, 0, 1)),
        (["1.heic.xmp"], [], (2, 1, 1, 0)),  # known to be absent, so nothing is left to check
    ],
)
def test_an_unread_sidecar_leaves_only_unfound_keywords_unverified(
    missing: list[str], unanswered: list[str], expected: tuple[int, int, int, int]
) -> None:
    report = compare(
        [archived(keywords=("dog",))],
        [photo(keywords=("dog", "snow"))],
        missing=missing,
        unanswered=unanswered,
        sidecars={},
    )
    assert counts(report.keywords) == expected


def test_a_photo_without_sidecar_needs_the_manifest_for_keywords() -> None:
    asset = archived(relpaths=("1.heic",), keywords=("dog",))
    report = compare([asset], [photo(keywords=("dog", "snow"))])
    assert counts(report.keywords) == (2, 1, 1, 0)


def test_unknown_metadata_still_allows_keywords_from_the_sidecar() -> None:
    report = compare(
        [archived(known=False)],
        [photo(keywords=("dog", "snow"))],
        sidecars={"1.heic.xmp": ("dog",)},
    )
    assert counts(report.keywords) == (2, 1, 1, 0)


@pytest.mark.parametrize(("live", "stored"), [(NFC, NFD), (NFD, NFC)])
@pytest.mark.parametrize("source", ["manifest", "sidecar"])
def test_keywords_match_across_unicode_spellings(live: str, stored: str, source: str) -> None:
    asset = archived(keywords=(stored,) if source == "manifest" else ())
    sidecars = {"1.heic.xmp": (stored,) if source == "sidecar" else ()}
    report = compare([asset], [photo(keywords=(live,))], sidecars=sidecars)
    assert counts(report.keywords) == (1, 1, 0, 0)


def test_two_spellings_of_one_keyword_or_album_are_one_item() -> None:
    live = photo(keywords=(NFC, NFD), album_paths=((NFC,), (NFD,)))
    report = compare([archived()], [live])
    assert counts(report.keywords) == (1, 0, 1, 0)
    assert counts(report.albums) == (1, 0, 1, 0)


@pytest.mark.parametrize(("unreadable", "manifest_only"), [(["1.heic.xmp"], 1), ([], 0)])
def test_a_damaged_sidecar_leaves_keywords_only_in_the_manifest(
    unreadable: list[str], manifest_only: int
) -> None:
    manifest = ArchiveManifest(LIBRARY, 0.0, (archived(keywords=("dog",)),))
    files = FileCheck(present=frozenset({"1.heic", "1.heic.xmp"}), missing=frozenset())
    live = {uid(1): photo(keywords=("dog", "snow"))}
    report = compare_archive(manifest, files, {}, live, unreadable=unreadable)
    assert counts(report.keywords) == (2, 1, 0, 1)
    assert report.keywords.manifest_only == manifest_only


def test_every_listed_sidecar_is_counted_once() -> None:
    assets = (
        archived(1),
        archived(2, in_library=False),
        archived(3),
        archived(4, relpaths=("4.heic", "4.heic.xmp", "4.mov.XMP")),
        archived(5, relpaths=("5.heic",)),
        archived(6, relpaths=()),  # has no files at all, which the file check reports
    )
    files = FileCheck(present=frozenset({"1.heic.xmp"}), missing=frozenset({"2.heic.xmp"}))
    sidecars = {"1.heic.xmp": (), "4.mov.XMP": ("dog",)}
    result = count_sidecars(ArchiveManifest(LIBRARY, 0.0, assets), files, sidecars, {"3.heic.xmp"})
    assert result == SidecarCounts(read=2, unreadable=2, not_verified=1, photos_without=1)

    report = replace(compare([archived()], [photo()]), sidecars=result)
    assert report.complete  # the counts explain the keyword result and do not change it
    text = render_report(report)
    assert "Sidecars (.xmp): 2 read, 2 unreadable" in text and "1 not verified" in text
    assert "Archived without a sidecar: 1 photo(s)" in text
    assert "gave no clear answer" in text
    clean = render_report(replace(report, sidecars=SidecarCounts(1, 0, 0, 0)))
    assert "without a sidecar" not in clean and "gave no clear answer" not in clean


# --- favorites -----------------------------------------------------------------------------------


def test_favorites_count_only_live_favorites() -> None:
    report = compare(
        [
            archived(1, favorite=True),
            archived(2),
            archived(3, known=False),
            archived(4, favorite=True),  # an extra favorite in the archive
        ],
        [photo(1, favorite=True), photo(2, favorite=True), photo(3, favorite=True), photo(4)],
    )
    assert counts(report.favorites) == (3, 1, 2, 0)
    assert [item.uuid for item in report.favorites.missing] == [uid(2), uid(3)]
    assert names(report.favorites) == [(), ()]


# --- albums --------------------------------------------------------------------------------------


def test_albums_are_compared_per_photo_with_folders_and_title() -> None:
    report = compare(
        [
            archived(1, albums=(ALPS, ("Pets",))),
            archived(2, albums=(("2026-Alps",), ("Immich", "2026-Alps"))),
        ],
        [photo(1, album_paths=(ALPS,)), photo(2, album_paths=(ALPS,))],
    )
    assert counts(report.albums) == (2, 1, 1, 0)
    assert report.albums.missing == (MissingItem(uid(2), "IMG_2.HEIC", ALPS),)


def test_a_slash_in_a_title_is_not_a_folder() -> None:
    report = compare(
        [archived(albums=(("Trips/Alps",),))], [photo(album_paths=(("Trips", "Alps"),))]
    )
    assert counts(report.albums) == (1, 0, 1, 0)


@pytest.mark.parametrize(("live", "stored"), [(NFC, NFD), (NFD, NFC)])
def test_albums_match_across_unicode_spellings(live: str, stored: str) -> None:
    report = compare([archived(albums=((stored, stored),))], [photo(album_paths=((live, live),))])
    assert counts(report.albums) == (1, 1, 0, 0)


def test_unknown_metadata_makes_live_albums_missing() -> None:
    report = compare([archived(known=False)], [photo(album_paths=(ALPS,))])
    assert counts(report.albums) == (1, 0, 1, 0)


def test_live_albums_without_folder_details_are_not_verified() -> None:
    asset = archived(albums=(("Pets",),))
    report = compare([asset], [photo(albums=("Pets", "Alps"), album_paths=None)])
    assert counts(report.albums) == (2, 0, 0, 2)


def test_unknown_metadata_wins_over_unknown_folder_details() -> None:
    report = compare([archived(known=False)], [photo(albums=("Pets",), album_paths=None)])
    assert names(report.albums) == [("Pets",)]


# --- whole report --------------------------------------------------------------------------------


def test_photos_that_are_not_archived_are_only_counted() -> None:
    new = photo(2, keywords=("dog",), favorite=True, album_paths=(ALPS,))
    report = compare([archived(1)], [photo(1), new])
    assert report.not_archived == 1
    assert counts(report.files) == (1, 1, 0, 0)
    for field in ("keywords", "favorites", "albums"):
        assert counts(getattr(report, field)) == (0, 0, 0, 0)


def test_photos_only_in_the_archive_change_nothing() -> None:
    gone = archived(2, keywords=("dog",), favorite=True, albums=(ALPS,), in_library=False)
    report = compare([archived(1), gone], [photo(1)], missing=["2.heic"])
    assert report == compare([archived(1)], [photo(1)])


def test_uuid_case_does_not_matter() -> None:
    lower = "abcdefab-0000-4000-8000-000000000001"
    asset = ManifestAsset(lower, ("a.heic",), 0.0, "sig", None)
    live = PhotoSnapshotItem(lower.upper(), "a.heic", "2026-12-23")
    assert compare([asset], [live]).not_archived == 0


@pytest.mark.parametrize("assets", [[], [archived()]])
def test_an_empty_library_has_no_percentages(assets: list[ManifestAsset]) -> None:
    report = compare(assets, [])
    assert [getattr(report, field).percent for field in FIELDS] == [None] * 4
    assert report.not_archived == 0


def test_an_empty_manifest_leaves_every_photo_unarchived() -> None:
    report = compare([], [photo(1), photo(2)])
    assert report.not_archived == 2
    assert report.files.percent is None


@pytest.mark.parametrize(
    ("recovered", "missing", "not_verified", "percent"),
    [
        (0, 0, 0, None),
        (0, 1, 0, 0),
        (2, 1, 0, 66),
        (99_999, 1, 0, 99),
        (99_999, 0, 1, 99),
        (10**17 - 1, 1, 0, 99),  # a float would round this up to 100
        (3, 0, 0, 100),
    ],
)
def test_percentages_are_rounded_down(
    recovered: int, missing: int, not_verified: int, percent: int | None
) -> None:
    items = (MissingItem(uid(1), "a", ()),) * missing
    assert FieldResult(recovered, items, not_verified).percent == percent


def test_result_order_does_not_depend_on_input_order() -> None:
    assets = [archived(n) for n in (1, 2, 3)]
    photos = [photo(n, keywords=("a", "b"), album_paths=(("x",), ("y",))) for n in (1, 2, 3)]
    swapped = [photo(n, keywords=("b", "a"), album_paths=(("y",), ("x",))) for n in (3, 1, 2)]
    assert compare(assets, photos) == compare(assets[::-1], swapped)


# --- output --------------------------------------------------------------------------------------

HOSTILE = "a\x1b[31mb\u202ec\udcffd\ne"


def hostile_report() -> RestoreReport:
    live = PhotoSnapshotItem(
        uid(1), HOSTILE, "", keywords=(HOSTILE,), favorite=True, album_paths=((HOSTILE, HOSTILE),)
    )
    return compare([archived(relpaths=(HOSTILE,))], [live], missing=[HOSTILE])


def test_names_are_cleaned_in_text_and_json() -> None:
    report = hostile_report()
    text = render_report(report)
    payload = json.dumps(report.to_dict(), ensure_ascii=False)
    for output in (text, payload):
        output.encode("utf-8")  # a lone surrogate would raise
        assert "abc?d e" in output
        assert "\x1b" not in output and "\u202e" not in output
    assert "abc?d e > abc?d e" in text


def test_person_names_do_not_change_or_appear_in_the_report() -> None:
    def report(persons: tuple[str, ...] | None) -> RestoreReport:
        assets = [archived(1), archived(2, keywords=("dog",))]
        named = [
            replace(a, metadata=replace(a.metadata, persons=persons)) for a in assets if a.metadata
        ]
        photos = [photo(n, keywords=("dog",), persons=persons) for n in (1, 2, 3)]
        return compare(named, photos)

    with_names = report(("Avery Example",))
    assert with_names == report(None)
    assert "Avery Example" not in render_report(with_names) + json.dumps(with_names.to_dict())


def test_text_lists_five_items_and_json_lists_all() -> None:
    total = MAX_TEXT_ITEMS + 2
    keywords = tuple(f"word-{n}" for n in range(total))
    report = compare([archived()], [photo(keywords=keywords)])
    text = render_report(report)
    assert MAX_TEXT_ITEMS == 5
    assert [word in text for word in keywords] == [True] * 5 + [False] * 2
    assert "2 more" in text
    missing = report.to_dict()["fields"]["keywords"]["missing_items"]
    assert [item["names"] for item in missing] == [[word] for word in keywords]


def test_text_has_no_remainder_line_for_exactly_five_items() -> None:
    keywords = tuple(f"word-{n}" for n in range(MAX_TEXT_ITEMS))
    assert "more" not in render_report(compare([archived()], [photo(keywords=keywords)]))


def test_text_shows_counts_and_fields_without_items() -> None:
    text = render_report(compare([archived()], [photo(), photo(2)]))
    assert "files: 100% (1 of 1 recovered, 0 missing, 0 not verified)" in text
    assert "favorites: nothing to recover" in text
    assert "Not archived yet: 1 " in text
    assert "sandbox" not in text.lower()


def test_text_explains_a_photo_without_recorded_files() -> None:
    assert "no files recorded" in render_report(compare([archived(relpaths=())], [photo()]))


# --- sandbox and command -------------------------------------------------------------------------


def test_sandbox_data_is_valid_and_has_a_gap_in_every_field() -> None:
    encode_manifest(SANDBOX_MANIFEST)  # raises if the reader would refuse it
    report = sandbox_restore_report()
    assert report.sandbox
    assert report.not_archived > 0
    for field in FIELDS:
        result = getattr(report, field)
        assert result.missing and result.recovered, field
    assert report.files.not_verified and report.keywords.not_verified
    assert report.keywords.manifest_only
    assert report.sidecars is not None and all(report.sidecars.to_dict().values())


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home directory, with config loading, subprocesses and sockets made to fail."""
    monkeypatch.setenv("HOME", str(tmp_path))

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the sandbox must not use config, subprocesses or the network")

    monkeypatch.setattr("cloudalbumsync.cli.load_config", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(socket, "socket", refuse)
    return tmp_path


def test_sandbox_command_prints_the_same_marked_report(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outputs = []
    for now in (1.0, 2_000_000_000.0):
        with patch("time.time", return_value=now):
            assert main(["restore", "--verify", "--sandbox"]) == 0
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]
    assert "SANDBOX" in outputs[0].splitlines()[0]
    for field in FIELDS:
        assert f"{field}: " in outputs[0]
    assert list(isolated.iterdir()) == []


def test_sandbox_command_prints_json(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["restore", "--verify", "--sandbox", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["sandbox"] is True
    assert payload == sandbox_restore_report().to_dict()
    assert set(payload["fields"]) == set(FIELDS)
    for field in payload["fields"].values():
        assert field["expected"] == field["recovered"] + field["missing"] + field["not_verified"]
        assert field["missing"] == len(field["missing_items"]) > 0
        assert field["percent"] < 100


@pytest.mark.parametrize("argv", [["restore"], ["restore", "--sandbox"]])
def test_restore_without_verify_is_a_usage_error(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(argv)
    assert stopped.value.code == 2
    assert "--verify" in capsys.readouterr().err


# --- fields for a real archive -------------------------------------------------------------------


def test_keywords_are_not_checked_without_sidecar_data() -> None:
    manifest = ArchiveManifest(LIBRARY, 0.0, (archived(),))
    files = FileCheck(present=frozenset({"1.heic", "1.heic.xmp"}), missing=frozenset())
    report = compare_archive(manifest, files, None, {uid(1): photo(keywords=("dog",))})
    assert report.keywords == NOT_CHECKED
    assert report.complete
    assert report.to_dict()["fields"]["keywords"]["checked"] is False
    assert "keywords: not checked" in render_report(report)


def test_report_is_complete_only_without_gaps() -> None:
    assert compare([archived()], [photo(), photo(2)]).complete
    assert not compare([archived()], [photo()], missing=["1.heic"]).complete
    assert not compare([archived()], [photo()], unanswered=["1.heic"]).complete
    assert not compare([archived()], [photo(favorite=True)]).complete


def test_text_says_when_the_manifest_changed_and_that_an_old_date_is_normal() -> None:
    text = render_report(compare([archived()], [photo()]))
    assert "last changed: 1970-01-01 00:00 UTC" in text
    assert "old date is normal" in text
    assert "since the last sync" in text and "cas sync" in text


def test_files_of_photos_that_left_the_library_are_shown_separately() -> None:
    assets = (archived(), *(archived(n, in_library=False) for n in (2, 3, 4)))
    files = FileCheck(
        present=frozenset({"1.heic", "1.heic.xmp", "4.heic", "4.heic.xmp"}),
        missing=frozenset({"2.heic"}),
    )
    result = check_archive_only(ArchiveManifest(LIBRARY, 0.0, assets), files, [uid(1)])
    assert counts(result) == (3, 1, 1, 1)
    assert result.missing == (MissingItem(uid(2), "2.heic", ("2.heic",)),)

    report = compare([archived()], [photo()])
    assert report.archive_only is None
    assert "No longer in the library" not in render_report(report)
    report = replace(report, archive_only=result)
    assert report.complete
    assert report.to_dict()["archive_only"]["missing"] == 1
    text = render_report(report)
    assert "No longer in the library: 3 photo(s), 1 with missing files, 1 not verified" in text
    assert "missing: 2.heic" in text
    assert "gave no clear answer" in text


def test_text_has_no_line_for_photos_that_left_the_library_without_any() -> None:
    empty = replace(compare([archived()], [photo()]), archive_only=FieldResult(0, (), 0))
    assert "No longer in the library" not in render_report(empty)
