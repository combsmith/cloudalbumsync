from __future__ import annotations

import unicodedata

import pytest

from cloudalbumsync.album_paths import (
    AlbumPath,
    normalize_album_name,
    parent_paths,
    split_album_path,
)

NFC_ALPS = unicodedata.normalize("NFC", "Immich/Caf\u00e9s/2026-Z\u00fcrich")
NFD_ALPS = unicodedata.normalize("NFD", NFC_ALPS)


@pytest.mark.parametrize(
    ("name", "folders", "title"),
    [
        ("Immich/Travel/2026-Alps", ("Immich", "Travel"), "2026-Alps"),
        ("Immich/Trips", ("Immich",), "Trips"),
        ("Holiday", (), "Holiday"),
        ("", (), ""),
        ("Immich//Trips", (), "Immich//Trips"),
        ("/Immich/Trips", (), "/Immich/Trips"),
        ("Immich/Trips/", (), "Immich/Trips/"),
        ("/", (), "/"),
        (" Immich / Trips ", (" Immich ",), " Trips "),
    ],
)
def test_split_album_path(name: str, folders: tuple[str, ...], title: str) -> None:
    result = split_album_path(name)
    assert result == AlbumPath(folders=folders, title=title)
    assert result.is_foldered is bool(folders)


@pytest.mark.parametrize("spelling", [NFC_ALPS, NFD_ALPS])
def test_split_album_path_nfc_and_nfd_agree(spelling: str) -> None:
    result = split_album_path(spelling)
    assert result.folders == ("Immich", unicodedata.normalize("NFC", "Caf\u00e9s"))
    assert result.title == unicodedata.normalize("NFC", "2026-Z\u00fcrich")
    assert result.full_path == NFC_ALPS


def test_normalize_album_name_is_nfc() -> None:
    assert NFC_ALPS != NFD_ALPS
    assert normalize_album_name(NFD_ALPS) == NFC_ALPS
    assert normalize_album_name(NFC_ALPS) == NFC_ALPS


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Immich/Travel/2026-Alps", ("Immich", "Immich/Travel")),
        ("Immich/Trips", ("Immich",)),
        ("Holiday", ()),
        ("Immich//Trips", ()),
    ],
)
def test_parent_paths(name: str, expected: tuple[str, ...]) -> None:
    assert parent_paths(name) == expected
