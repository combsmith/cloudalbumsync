"""Pure helpers that read keywords from XMP sidecars for `cas restore --verify`.

Sidecars on the NAS are untrusted input: other software can rewrite them. Nothing here performs I/O
or raises for bad content; a file or reply that cannot be used gives None.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from itertools import accumulate

# A sidecar from osxphotos has a few KiB, and one with many faces rarely more than 100 KiB.
MAX_SIDECAR_BYTES = 1024 * 1024

_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_KEYWORDS_PATH = f"{_RDF}Description/{{http://purl.org/dc/elements/1.1/}}subject/{_RDF}Bag/{_RDF}li"
_OPENING = b"<x:xmpmeta"
_CLOSING_RE = re.compile(rb"</x:xmpmeta\s*>")
# What may stand around a document: white space, byte order marks and processing instructions.
_FILLER_RE = re.compile(rb"(?:\s++|\xef\xbb\xbf|<\?(?:[^?]|\?(?!>))*+\?>)*+")


def parse_keywords(data: bytes) -> tuple[str, ...] | None:
    """Return the `dc:subject` keywords of one sidecar, or None if it is damaged or refused."""
    if len(data) > MAX_SIDECAR_BYTES:
        return None
    try:
        # Parsing text, not bytes, makes the parser ignore a declared encoding.
        text = data.decode("utf-8").removeprefix("\ufeff")
        # ElementTree expands internal entities. The parser still recognizes UTF-16 by its NUL
        # bytes, which would hide a declaration from this check; no UTF-8 XML file has any.
        if any(refused in text for refused in ("\0", "<!DOCTYPE", "<!ENTITY")):
            return None
        root = ET.fromstring(text)
    except (UnicodeDecodeError, ET.ParseError):
        return None
    rdf = root if root.tag == f"{_RDF}RDF" else root.find(f"{_RDF}RDF")
    if rdf is None:
        return None
    return tuple(item.text for item in rdf.findall(_KEYWORDS_PATH) if item.text)


def split_reply(reply: bytes, sizes: Sequence[int]) -> list[bytes] | None:
    """Split the output of `cat` for several sidecars into one document per file, in order.

    `sizes` holds the size of each file as reported by the NAS. Returns None unless every document
    lies within its own file, because `cat` prints no names and a wrong split would give keywords
    to the wrong photo. A document in the result can still be damaged.
    """
    ends = [match.end() for match in _CLOSING_RE.finditer(reply)]
    # Reading the reply as text turns CRLF into LF, so it can be shorter than the files.
    dropped = sum(sizes) - len(reply)
    if len(ends) != len(sizes) or not 0 <= dropped <= reply.count(b"\n"):
        return None
    documents: list[bytes] = []
    previous_end = file_start = 0
    for end, file_end in zip(ends, accumulate(sizes), strict=True):
        filler = _FILLER_RE.match(reply, previous_end)
        start = filler.end() if filler else previous_end
        if (
            not reply.startswith(_OPENING, start)
            or reply.find(_OPENING, start + 1, end) != -1
            or start < file_start - dropped
            or end > file_end
        ):
            return None
        documents.append(reply[start:end])
        previous_end, file_start = end, file_end
    return documents if _FILLER_RE.fullmatch(reply, previous_end) else None
