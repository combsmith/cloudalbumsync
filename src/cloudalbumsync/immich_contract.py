"""The Immich endpoints, request fields and answer fields that `cas` depends on.

A field path joins names with `.`, and `[]` stands for every element of a list: `[].id` is the
`id` of each element of an answer that is a list itself. Request bodies list only the innermost
fields. The contract never uses Immich's schema names, because they change between releases.

An unknown server version is not covered: `cas` then uses the flat search and leaves out
`isOwned`, even on a new server.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TypeVar

Version = tuple[int, int, int]

STRUCTURED_SEARCH_VERSION: Version = (3, 2, 0)  # first release with the `filter` + `cursor` body
SHARED_ALBUM_LIST_VERSION: Version = (3, 0, 0)  # first whose album list includes shared albums
_ALBUM_ANSWER_VERSION: Version = (3, 0, 0)  # first without `ownerId` and `assets` in albums


@dataclass(frozen=True, slots=True)
class SentField:
    """A query parameter or body field that `cas` sends.

    `since` is the first version it applies to, `until` the first one it no longer applies to.
    """

    path: str
    reason: str
    since: Version | None = None
    until: Version | None = None


@dataclass(frozen=True, slots=True)
class AnswerField:
    """A field that `cas` reads, with the same version limits as `SentField`.

    `null_ok` and `missing_ok` are true only if the readers treat that as a normal answer. They
    are false if `cas` reports an error, but also if it goes on with less, such as a skipped
    asset or an unknown favorite; `reason` then says what is lost. `missing_ok` is about the
    field itself, inside a parent that is there. `values` are those `cas` compares with.
    """

    path: str
    reason: str
    null_ok: bool = False
    missing_ok: bool = False
    values: tuple[str, ...] = ()
    since: Version | None = None
    until: Version | None = None


@dataclass(frozen=True, slots=True)
class Endpoint:
    """One request; `permission` is what the API key needs, or None if any key may send it.

    With `no_content`, `cas` accepts only HTTP 204 as success.
    """

    method: str
    path: str
    permission: str | None
    query: tuple[SentField, ...] = ()
    body: tuple[SentField, ...] = ()
    answer: tuple[AnswerField, ...] = ()
    no_content: bool = False


_Field = TypeVar("_Field", SentField, AnswerField)


def fields_for(fields: Iterable[_Field], version: Version) -> tuple[_Field, ...]:
    """Return the entries that apply to a server of `version`."""
    return tuple(
        entry
        for entry in fields
        if (entry.since is None or version >= entry.since)
        and (entry.until is None or version < entry.until)
    )


def _asset_fields(asset: str, *, until: Version | None = None) -> tuple[AnswerField, ...]:
    """Return what the bridge reads of an asset, whether from a search or inside an album."""
    return (
        AnswerField(f"{asset}.id", "asset identity in albums, stacks and the ledger", until=until),
        AnswerField(
            f"{asset}.originalPath",
            "finds the Apple photo in export.db; an asset without it is ignored",
            until=until,
        ),
        AnswerField(
            f"{asset}.updatedAt",
            "watermark of the incremental search, and picks the newest file of a photo",
            until=until,
        ),
        AnswerField(
            f"{asset}.isEdited",
            "prefers the edited file; without it (2.0) only the file name tells",
            null_ok=True,
            missing_ok=True,
            until=until,
        ),
        AnswerField(
            f"{asset}.visibility",
            "tells where Immich shows an asset; without it the asset is not stacked",
            values=("timeline", "hidden", "archive", "locked"),
            until=until,
        ),
        AnswerField(
            f"{asset}.ownerId",
            "keeps files of different owners out of one stack, and finds the user's own albums",
            until=until,
        ),
        AnswerField(
            f"{asset}.tags",
            "keywords for Photos; without it the asset has none",
            null_ok=True,
            missing_ok=True,
            until=until,
        ),
        AnswerField(
            f"{asset}.tags[].value",
            "keyword with its parents; if null, missing or empty, the name is used",
            null_ok=True,
            missing_ok=True,
            until=until,
        ),
        AnswerField(
            f"{asset}.tags[].name",
            "keyword if there is no value; a tag with neither is ignored",
            null_ok=True,
            missing_ok=True,
            until=until,
        ),
    )


ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint(
        "GET",
        "/api/users/me",
        "user.read",
        answer=(
            AnswerField("id", "fingerprint of the account in the doctor report"),
            AnswerField("name", "account name in the doctor report", null_ok=True),
            AnswerField("email", "account email in the doctor report"),
        ),
    ),
    Endpoint(
        "GET",
        "/api/api-keys/me",
        None,
        answer=(
            AnswerField("permissions", "permissions of the scan key"),
            AnswerField(
                "permissions[]",
                "finds missing permissions, and any the scan key does not need",
                values=("all", "library.read", "library.update"),
            ),
        ),
    ),
    # The two library endpoints also need the key of an administrator.
    Endpoint(
        "GET",
        "/api/libraries",
        "library.read",
        answer=(
            AnswerField("[].id", "names the library to scan"),
            AnswerField("[].importPaths", "finds the library that holds external_root"),
            AnswerField("[].importPaths[]", "compared with external_root"),
        ),
    ),
    Endpoint("POST", "/api/libraries/{id}/scan", "library.update", no_content=True),
    Endpoint(
        "GET",
        "/api/people",
        "person.read",
        query=(
            SentField("page", "number of the page, from 1"),
            SentField("size", "people per page"),
            SentField("withHidden", "also returns people hidden in Immich"),
        ),
        answer=(
            AnswerField("people", "people of this page"),
            AnswerField("people[].id", "counts a person once if the pages shift"),
            AnswerField("people[].name", "compared with names in Photos", null_ok=True),
            AnswerField("hasNextPage", "tells whether to ask for another page"),
        ),
    ),
    Endpoint(
        "GET",
        "/api/albums",
        "album.read",
        query=(
            SentField(
                "isOwned",
                "leaves out albums shared with the user",
                since=SHARED_ALBUM_LIST_VERSION,
            ),
        ),
        answer=(
            AnswerField("[].id", "album identity; the bridge skips an album without it"),
            AnswerField("[].albumName", "album name in Photos; an album without it is skipped"),
            AnswerField(
                "[].assetCount",
                "detects changed albums; without it searched members stay unverified",
            ),
            AnswerField(
                "[].updatedAt", "detects changed albums; without it an album is read every time"
            ),
            AnswerField(
                "[].lastModifiedAssetTimestamp",
                "detects changed albums; an empty album has none",
                null_ok=True,
                missing_ok=True,
            ),
            AnswerField(
                "[].ownerId",
                "finds the user's own albums; read if the server version is unknown",
                until=_ALBUM_ANSWER_VERSION,
            ),
            AnswerField(
                "[].albumUsers",
                "its first entry is the owner; read if the server version is unknown",
                since=_ALBUM_ANSWER_VERSION,
            ),
            AnswerField(
                "[].albumUsers[].role",
                "confirms that the first entry is the owner",
                values=("owner",),
                since=_ALBUM_ANSWER_VERSION,
            ),
            AnswerField(
                "[].albumUsers[].user.id",
                "finds the user's own albums; read if the server version is unknown",
                since=_ALBUM_ANSWER_VERSION,
            ),
        ),
    ),
    Endpoint(
        "GET",
        "/api/albums/{id}",
        "album.read",
        # From 3.0 on the answer has no `assets`, which sends `cas` to the search instead.
        answer=(
            AnswerField(
                "assets",
                "members of the album; without it they are searched",
                null_ok=True,
                missing_ok=True,
                until=_ALBUM_ANSWER_VERSION,
            ),
            *_asset_fields("assets[]", until=_ALBUM_ANSWER_VERSION),
        ),
    ),
    Endpoint(
        "GET",
        "/api/server/version",
        None,
        answer=(
            AnswerField("major", "selects the request shapes; without it the version is unknown"),
            AnswerField("minor", "selects the request shapes; without it the version is unknown"),
            AnswerField("patch", "selects the request shapes; without it the version is unknown"),
        ),
    ),
    Endpoint(
        "POST",
        "/api/search/metadata",
        "asset.read",
        body=(
            SentField("size", "assets per page"),
            SentField("page", "number of the page, from 1", until=STRUCTURED_SEARCH_VERSION),
            SentField(
                "originalPath",
                "limits the search to external_root",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField("albumIds", "members of one album", until=STRUCTURED_SEARCH_VERSION),
            SentField(
                "updatedAfter",
                "assets changed at the watermark or later",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "isOffline", "counts offline assets for the canary", until=STRUCTURED_SEARCH_VERSION
            ),
            SentField("cursor", "token of the next page", since=STRUCTURED_SEARCH_VERSION),
            SentField(
                "withStacked",
                "leaves out stacked assets; older servers accept but ignore it",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.trashedAt.eq",
                "null leaves out trashed assets",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.originalPath.startsWith",
                "limits the search to external_root",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.albumIds.any", "members of one album", since=STRUCTURED_SEARCH_VERSION
            ),
            SentField(
                "filter.updatedAt.gte",
                "assets changed at the watermark or later",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.isOffline.eq",
                "counts offline assets for the canary",
                since=STRUCTURED_SEARCH_VERSION,
            ),
        ),
        answer=(
            AnswerField("assets", "holds the page; without it some searches read as empty"),
            AnswerField("assets.items", "assets of the page; without it some read as empty"),
            AnswerField(
                "assets.nextPage",
                "number of the next page, null on the last; without it a full page has a next one",
                null_ok=True,
                missing_ok=True,
                until=STRUCTURED_SEARCH_VERSION,
            ),
            AnswerField(
                "assets.nextCursor",
                "token of the next page, null on the last; a full page without it is an error",
                null_ok=True,
                since=STRUCTURED_SEARCH_VERSION,
            ),
            *_asset_fields("assets.items[]"),
            AnswerField(
                "assets.items[].isFavorite",
                "favorite flag for Photos; without it the favorite is left alone",
            ),
            AnswerField(
                "assets.items[].libraryId",
                "tells external assets from uploads in the setup check; uploads have none",
                null_ok=True,
                missing_ok=True,
            ),
            AnswerField(
                "assets.items[].isExternal",
                "second sign of an external asset in the setup check; 2.0 and later do not send it",
                null_ok=True,
                missing_ok=True,
            ),
        ),
    ),
)
