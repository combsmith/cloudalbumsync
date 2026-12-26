"""Keywords from XMP sidecars, and splitting of a `cat` reply for several of them (#134)."""

from __future__ import annotations

from pathlib import Path

import pytest

from cloudalbumsync.sidecar_xmp import MAX_SIDECAR_BYTES, parse_keywords, split_reply

FIXTURES = Path(__file__).parent / "fixtures" / "sidecars"
OSXPHOTOS = (FIXTURES / "osxphotos.xmp").read_bytes()
IMMICH = (FIXTURES / "immich.xmp").read_bytes()
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
DC = "http://purl.org/dc/elements/1.1/"
END_PACKET = b'<?xpacket end="w"?>'


def xmp(*keywords: str, before: str = "", inside: str = "") -> bytes:
    items = "".join(f"<rdf:li>{word}</rdf:li>" for word in keywords)
    return (
        f'{before}<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="{RDF}">'
        f'<rdf:Description xmlns:dc="{DC}"><dc:subject><rdf:Bag>{items}</rdf:Bag></dc:subject>'
        f"{inside}</rdf:Description></rdf:RDF></x:xmpmeta>"
    ).encode()


# --- one file ------------------------------------------------------------------------------------


def test_keywords_of_an_osxphotos_sidecar() -> None:
    assert parse_keywords(OSXPHOTOS) == ("Caf\u00e9", "rock & roll", "snow")


def test_keywords_of_a_sidecar_rewritten_by_immich() -> None:
    assert parse_keywords(IMMICH) == ("snow", "Alps")


def test_a_sidecar_without_keywords_is_readable() -> None:
    assert parse_keywords(xmp()) == ()
    assert parse_keywords(f'<r:RDF xmlns:r="{RDF}"/>'.encode()) == ()


def test_namespaces_count_and_prefixes_do_not() -> None:
    other_prefixes = (
        f'<m:xmpmeta xmlns:m="adobe:ns:meta/"><r:RDF xmlns:r="{RDF}"><r:Description xmlns:d="{DC}">'
        "<d:subject><r:Bag><r:li>snow</r:li></r:Bag></d:subject></r:Description></r:RDF></m:xmpmeta>"
    )
    assert parse_keywords(other_prefixes.encode()) == ("snow",)
    assert parse_keywords(xmp("snow").replace(DC.encode(), b"urn:other")) == ()


def test_keywords_of_a_document_described_inside_are_ignored() -> None:
    nested = (
        '<e:Part xmlns:e="urn:e"><rdf:Description><dc:subject><rdf:Bag><rdf:li>other</rdf:li>'
        "</rdf:Bag></dc:subject></rdf:Description></e:Part>"
    )
    assert parse_keywords(xmp("snow", inside=nested)) == ("snow",)


def test_empty_items_are_skipped_and_a_byte_order_mark_is_allowed() -> None:
    declaration = '\ufeff<?xml version="1.0" encoding="UTF-8"?>\n'
    assert parse_keywords(xmp("", "snow", before=declaration)) == ("snow",)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"not xml", id="text"),
        pytest.param(OSXPHOTOS[: len(OSXPHOTOS) // 2], id="cut-off"),
        pytest.param(xmp("Tom & Jerry"), id="unescaped"),
        pytest.param(b"<html/>", id="other-xml"),
        pytest.param(xmp("a").replace(b">a<", b">\xff<"), id="not-utf-8"),
        pytest.param(xmp("a").decode().encode("utf-16"), id="utf-16"),
        pytest.param(xmp("a", before="<!DOCTYPE x>"), id="doctype"),
        pytest.param(
            xmp("&b;", before='<!DOCTYPE x [<!ENTITY a "aa"><!ENTITY b "&a;&a;">]>'), id="entities"
        ),
        pytest.param(xmp("a", inside="<!-- <!ENTITY -->"), id="entity-text"),
    ],
)
def test_damaged_and_unsafe_files_are_refused(data: bytes) -> None:
    assert parse_keywords(data) is None


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_another_encoding_cannot_hide_an_entity(encoding: str) -> None:
    text = xmp("&a;", before='<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>').decode()
    assert parse_keywords(text.encode(encoding)) is None


def test_size_limit() -> None:
    room = MAX_SIDECAR_BYTES - len(xmp("a"))
    assert parse_keywords(xmp("a" + "a" * room)) == ("a" * (room + 1),)
    assert parse_keywords(xmp("a" + "a" * (room + 1))) is None


def test_deep_nesting_is_harmless() -> None:
    depth = MAX_SIDECAR_BYTES // 7
    assert parse_keywords(b"<a>" * depth + b"</a>" * depth) is None


def test_a_declared_encoding_cannot_hide_an_entity() -> None:
    hidden = '<!DOCTYPE x [<!ENTITY a "b">]>'.replace("<!", "+ADwAIQ-")
    declared = f'<?xml version="1.0" encoding="utf-7"?>{hidden}'
    assert parse_keywords(xmp("&a;", before=declared)) is None


# --- several files -------------------------------------------------------------------------------


def split(*files: bytes, reply: bytes | None = None) -> list[bytes] | None:
    return split_reply(b"".join(files) if reply is None else reply, [len(f) for f in files])


def test_a_reply_is_split_in_order() -> None:
    parts = split(OSXPHOTOS, IMMICH, xmp("a") + b"\n", xmp("b", before="\ufeff"), OSXPHOTOS)
    assert parts is not None
    assert [parse_keywords(part) for part in parts] == [
        ("Caf\u00e9", "rock & roll", "snow"),
        ("snow", "Alps"),
        ("a",),
        ("b",),
        ("Caf\u00e9", "rock & roll", "snow"),
    ]


def test_an_xml_declaration_in_the_middle_is_not_a_problem() -> None:
    declared = xmp("b", before='<?xml version="1.0"?>\n')
    parts = split(xmp("a") + END_PACKET, declared)
    assert parts is not None
    assert [parse_keywords(part) for part in parts] == [("a",), ("b",)]


def test_line_ends_changed_on_the_way_are_accepted() -> None:
    first = xmp("a", inside="<dc:title>1\r\n2\r\n</dc:title>") + b"\r\n"
    files = [first, xmp("b"), first]
    parts = split(*files, reply=b"".join(files).replace(b"\r\n", b"\n"))
    assert parts is not None
    assert [parse_keywords(part) for part in parts] == [("a",), ("b",), ("a",)]


def test_a_damaged_document_keeps_its_place() -> None:
    parts = split(xmp("a"), xmp("Tom & Jerry"), xmp("c"))
    assert parts is not None
    assert [parse_keywords(part) for part in parts] == [("a",), None, ("c",)]


@pytest.mark.parametrize(
    "files",
    [
        pytest.param([xmp("a"), OSXPHOTOS[:900], xmp("c")], id="cut-off"),
        pytest.param([xmp("a"), b"text", xmp("c")], id="other-content"),
        pytest.param([xmp("a"), xmp("b") + b"text"], id="text-at-the-end"),
        pytest.param([xmp("a") + xmp("x"), END_PACKET, xmp("c")], id="two-documents-then-none"),
        pytest.param([END_PACKET, xmp("a") + xmp("x"), xmp("c")], id="none-then-two-documents"),
        pytest.param([xmp("a") + xmp("x"), xmp("c")], id="one-document-too-many"),
        pytest.param([xmp("a", before="<!DOCTYPE x>"), xmp("c")], id="doctype"),
        pytest.param([b"<x:xmpmeta>" + xmp("a"), xmp("c")], id="two-openings"),
        pytest.param([xmp("a"), b"</x:xmpmeta>", xmp("c")], id="no-opening"),
    ],
)
def test_an_unclear_reply_is_refused(files: list[bytes]) -> None:
    assert split(*files) is None


@pytest.mark.parametrize("change", [b"", b"x" * 10])
def test_a_reply_of_another_length_is_refused(change: bytes) -> None:
    files = [xmp("a"), xmp("b")]
    joined = b"".join(files)
    reply = joined.replace(b">b<", b">b" + change + b"<") if change else joined[:-20]
    assert split(*files, reply=reply) is None
    assert split_reply(joined, [len(files[0]), len(files[1]) + 1]) is None


def test_a_missing_file_makes_the_reply_unclear() -> None:
    files = [xmp("a"), xmp("b"), xmp("c")]
    assert split(*files, reply=files[0] + files[2]) is None
