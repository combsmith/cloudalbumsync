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
from typing import Literal, TypeVar

Version = tuple[int, int, int]
FieldType = Literal["array", "boolean", "integer", "object", "string"]

# The tested range (ADR-0009): the oldest and newest release in `tests/fixtures/immich_api/`.
OLDEST_TESTED_VERSION: Version = (3, 0, 0)
NEWEST_TESTED_VERSION: Version = (4, 0, 1)

STRUCTURED_SEARCH_VERSION: Version = (3, 2, 0)  # first release with the `filter` + `cursor` body
SHARED_ALBUM_LIST_VERSION: Version = (3, 0, 0)  # first whose album list includes shared albums
_ALBUM_ANSWER_VERSION: Version = (3, 0, 0)  # first without `ownerId` and `assets` in albums


@dataclass(frozen=True, slots=True)
class SentField:
    """A query parameter or body field that `cas` sends.

    `since` is the first version it applies to, `until` the first one it no longer applies to.
    `sends_null` is true if `cas` sends null as its value.
    """

    path: str
    reason: str
    type: FieldType = "string"
    sends_null: bool = False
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
    type: FieldType = "string"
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


@dataclass(frozen=True, slots=True)
class SpecException:
    """A difference between the contract and the published API that is known to be harmless.

    `allows` is the one difference accepted for this answer field: it is not in the API
    (`missing`), the API does not promise it (`optional`), or it is `deprecated`.
    """

    method: str
    path: str
    field: str
    allows: Literal["missing", "optional", "deprecated"]
    reason: str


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
            type="boolean",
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
            type="array",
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
            AnswerField("permissions", "permissions of the scan key", type="array"),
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
            AnswerField(
                "[].importPaths", "finds the library that holds external_root", type="array"
            ),
            AnswerField("[].importPaths[]", "compared with external_root"),
        ),
    ),
    Endpoint("POST", "/api/libraries/{id}/scan", "library.update", no_content=True),
    Endpoint(
        "GET",
        "/api/people",
        "person.read",
        query=(
            SentField("page", "number of the page, from 1", type="integer"),
            SentField("size", "people per page", type="integer"),
            SentField("withHidden", "also returns people hidden in Immich", type="boolean"),
        ),
        answer=(
            AnswerField("people", "people of this page", type="array"),
            AnswerField("people[].id", "counts a person once if the pages shift"),
            AnswerField("people[].name", "compared with names in Photos", null_ok=True),
            AnswerField("hasNextPage", "tells whether to ask for another page", type="boolean"),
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
                type="boolean",
                since=SHARED_ALBUM_LIST_VERSION,
            ),
        ),
        answer=(
            AnswerField("[].id", "album identity; the bridge skips an album without it"),
            AnswerField("[].albumName", "album name in Photos; an album without it is skipped"),
            AnswerField(
                "[].assetCount",
                "detects changed albums; without it searched members stay unverified",
                type="integer",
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
                "finds the user's own albums; read only if the server version is unknown",
            ),
            AnswerField(
                "[].albumUsers",
                "its first entry is the owner; read only if the server version is unknown",
                type="array",
            ),
            AnswerField(
                "[].albumUsers[].role",
                "confirms the first entry is the owner; read only if the server version is unknown",
                values=("owner",),
            ),
            AnswerField(
                "[].albumUsers[].user.id",
                "finds the user's own albums; read only if the server version is unknown",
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
                type="array",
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
            AnswerField(
                "major",
                "selects the request shapes; without it the version is unknown",
                type="integer",
            ),
            AnswerField(
                "minor",
                "selects the request shapes; without it the version is unknown",
                type="integer",
            ),
            AnswerField(
                "patch",
                "selects the request shapes; without it the version is unknown",
                type="integer",
            ),
        ),
    ),
    Endpoint(
        "POST",
        "/api/search/metadata",
        "asset.read",
        body=(
            SentField("size", "assets per page", type="integer"),
            SentField(
                "page",
                "number of the page, from 1",
                type="integer",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "originalPath",
                "limits the search to external_root",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "albumIds", "members of one album", type="array", until=STRUCTURED_SEARCH_VERSION
            ),
            SentField(
                "updatedAfter",
                "assets changed at the watermark or later",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "isOffline",
                "counts offline assets for the canary",
                type="boolean",
                until=STRUCTURED_SEARCH_VERSION,
            ),
            SentField("cursor", "token of the next page", since=STRUCTURED_SEARCH_VERSION),
            SentField(
                "withStacked",
                "leaves out stacked assets; older servers accept but ignore it",
                type="boolean",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.trashedAt.eq",
                "null leaves out trashed assets",
                sends_null=True,
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.originalPath.startsWith",
                "limits the search to external_root",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.albumIds.any",
                "members of one album",
                type="array",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.updatedAt.gte",
                "assets changed at the watermark or later",
                since=STRUCTURED_SEARCH_VERSION,
            ),
            SentField(
                "filter.isOffline.eq",
                "counts offline assets for the canary",
                type="boolean",
                since=STRUCTURED_SEARCH_VERSION,
            ),
        ),
        answer=(
            AnswerField(
                "assets", "holds the page; without it some searches read as empty", type="object"
            ),
            AnswerField(
                "assets.items", "assets of the page; without it some read as empty", type="array"
            ),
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
                type="boolean",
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
                type="boolean",
                null_ok=True,
                missing_ok=True,
            ),
        ),
    ),
)

# Keep this list short. Each entry hides one kind of change of one field from the corpus test.
SPEC_EXCEPTIONS: tuple[SpecException, ...] = (
    SpecException(
        "GET",
        "/api/people",
        "hasNextPage",
        "optional",
        "Immich always sends it, although no published API lists it as required",
    ),
    SpecException(
        "GET",
        "/api/albums",
        "[].ownerId",
        "missing",
        "gone since 3.0, and read only if the server version is unknown",
    ),
    SpecException(
        "POST",
        "/api/search/metadata",
        "assets.items[].libraryId",
        "deprecated",
        "marked deprecated since v1 with no replacement; only the setup check reads it",
    ),
)
