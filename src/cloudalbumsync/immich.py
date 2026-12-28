"""Immich REST API client, NFC export.db path index, and JSONL queue adapter."""

from __future__ import annotations

import json
import math
import re
import shutil
import sqlite3
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from ._safe_io import PinnedDir, bounded_iter_jsonl, is_count, is_timestamp, sqlite_ro_uri
from .exceptions import ImmichApiError, UnsafePathError
from .immich_contract import SHARED_ALBUM_LIST_VERSION, STRUCTURED_SEARCH_VERSION
from .models import ImmichConfig
from .sync_db import is_valid_uuid

_EMBEDDED_UUID8_RE = re.compile(r"_([0-9A-Fa-f]{8})(?:\.[^./]+)?$")
MAX_ALBUM_SEARCH_PAGES = 10_000
PEOPLE_PAGE_SIZE = 1000  # largest page `/api/people` accepts
MAX_PEOPLE_PAGES = 10_000
MAX_SCAN_ASSETS = 10_000_000  # bounds a scan whose server never stops handing out tokens
_SEARCH_PATH = "/api/search/metadata"
_RETRYABLE_STATUS = frozenset({429, *range(500, 600)})
_MAX_ATTEMPTS = 3
_BACKOFF_STEP_SECONDS = 0.5
_COPY_ATTEMPTS = 3
# Total sleep allowed per request. Kept short: the next scheduled `cas flush` retries anyway.
MAX_RETRY_WAIT_SECONDS = 10.0

IMMICH_CANARY_FILE = "immich_canary.json"
MAX_CANARY_BYTES = 64 * 1024
OFFLINE_PAGE_SIZE = 1000  # largest page `/api/search/metadata` accepts
OFFLINE_SHARE_THRESHOLD = 0.05  # warn when more than this share of assets is offline
MATCH_RATE_FLOOR = 0.9  # warn when fewer than this share of live assets match export.db
OFFLINE_SPIKE = "offline_spike"
PATH_MISMATCH = "path_mismatch"
NO_LIVE_ASSETS = "no_live_assets"
# Tuples, not sets: membership tests must not raise on unhashable values in a corrupt record.
_CANARY_STATES = ("ok", "warn", "unknown")
CANARY_WARNINGS = (OFFLINE_SPIKE, PATH_MISMATCH, NO_LIVE_ASSETS)


def normalize_nfc_relpath(raw_path: str) -> str:
    """Normalize a relative POSIX path to Unicode NFC so macOS NFD matches Linux/Immich."""
    cleaned = raw_path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return unicodedata.normalize("NFC", cleaned)


def strip_external_root(original_path: str, external_root: str) -> str | None:
    """Convert an Immich container `originalPath` to an NFC-normalized relative POSIX path."""
    root = PurePosixPath(unicodedata.normalize("NFC", external_root.rstrip("/") or "/"))
    asset = PurePosixPath(unicodedata.normalize("NFC", original_path))
    try:
        rel = asset.relative_to(root)
    except ValueError:
        return None
    if ".." in rel.parts:
        return None
    return normalize_nfc_relpath(rel.as_posix())


def _server_path_prefix(external_root: str) -> str | None:
    """Return the `originalPath` search prefix for `external_root`, or None to scan everything.

    The filter may return too much but must never miss an asset `strip_external_root` accepts:
    non-ASCII roots can be stored in another Unicode form, and `\\` is an escape in SQL LIKE.
    """
    root = str(PurePosixPath(external_root.rstrip("/") or "/"))
    if root == "/" or not root.isascii() or "\\" in root:
        return None
    return f"{root}/"


def _file_stamps(paths: tuple[Path, ...]) -> list[tuple[int, int, int] | None]:
    """Return what changes when a file is written or replaced; None for a missing file."""
    stats = [path.stat() if path.exists() else None for path in paths]
    return [st and (st.st_ino, st.st_size, st.st_mtime_ns) for st in stats]


class ExportDbPathIndex:
    """O(1) path -> Apple Photos UUID mapper built from `osxphotos` `export.db`."""

    def __init__(
        self, path_to_uuid: dict[str, str], prefix_to_uuids: dict[str, set[str]] | None = None
    ) -> None:
        self._by_relpath = {normalize_nfc_relpath(k): v.upper() for k, v in path_to_uuid.items()}
        self._by_prefix: dict[str, set[str]] = prefix_to_uuids or {}
        if not self._by_prefix:
            for uid in self._by_relpath.values():
                self._by_prefix.setdefault(uid[:8].upper(), set()).add(uid)

    @property
    def is_empty(self) -> bool:
        return not self._by_relpath

    @property
    def uuids(self) -> frozenset[str]:
        """Apple UUIDs (upper case) of every exported photo."""
        return frozenset(self._by_relpath.values())

    @classmethod
    def from_export_db(cls, export_db_path: Path, spool_dir: Path) -> ExportDbPathIndex:
        try:
            conn = sqlite3.connect(sqlite_ro_uri(export_db_path), uri=True, timeout=10.0)
            try:
                conn.execute("PRAGMA query_only = ON;")
                rows = conn.execute("SELECT uuid, filepath FROM export_data").fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise ImmichApiError(f"Cannot read export.db at {export_db_path}: {exc}") from exc
        spool_resolved = spool_dir.resolve()
        mapping: dict[str, str] = {}
        for raw_uuid, raw_path in rows:
            uid = str(raw_uuid).strip().upper()
            if not is_valid_uuid(uid):
                continue
            p = Path(str(raw_path))
            try:
                rel = (
                    p.resolve().relative_to(spool_resolved).as_posix()
                    if p.is_absolute()
                    else p.as_posix()
                )
            except ValueError:
                rel = p.as_posix().lstrip("/")
            mapping[normalize_nfc_relpath(rel)] = uid
        return cls(mapping)

    @classmethod
    def from_export_db_copy(cls, export_db_path: Path, spool_dir: Path) -> ExportDbPathIndex:
        """Like `from_export_db`, but leave the folder of `export.db` untouched.

        SQLite creates `-wal` and `-shm` files next to a WAL database even when it only reads it,
        so this reads a private temporary copy.
        """
        sources = (export_db_path, export_db_path.with_name(f"{export_db_path.name}-wal"))
        try:
            for _ in range(_COPY_ATTEMPTS):
                with tempfile.TemporaryDirectory(prefix="cas-export-db-") as tmp:
                    before = _file_stamps(sources)
                    for source in sources:
                        if source.exists():
                            shutil.copyfile(source, Path(tmp) / source.name)
                    if _file_stamps(sources) == before:
                        return cls.from_export_db(Path(tmp) / export_db_path.name, spool_dir)
        except OSError as exc:
            raise ImmichApiError(f"Cannot read export.db at {export_db_path}: {exc}") from exc
        except ImmichApiError as exc:  # name the real file, not the deleted copy
            raise ImmichApiError(
                f"Cannot read export.db at {export_db_path}: {exc.__cause__}"
            ) from exc
        raise ImmichApiError(
            f"export.db at {export_db_path} changed while it was read; try again after the export"
        )

    def resolve(self, original_path: str, external_root: str) -> str | None:
        rel = strip_external_root(original_path, external_root)
        if rel is None:
            return None
        uid = self._by_relpath.get(rel)
        if uid is not None:
            match = _EMBEDDED_UUID8_RE.search(rel)
            if match and not uid.startswith(match.group(1).upper()):
                return None
            return uid
        match = _EMBEDDED_UUID8_RE.search(rel)
        if match:
            candidates = self._by_prefix.get(match.group(1).upper(), set())
            if len(candidates) == 1:
                return next(iter(candidates))
        return None


def _parse_next_page(raw: object, *, current: int) -> int:
    """Parse an Immich `nextPage` cursor, rejecting values that would not advance paging."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        raise ImmichApiError("Immich returned a malformed search nextPage")
    try:
        nxt = int(raw)
    except ValueError as exc:
        raise ImmichApiError("Immich returned a malformed search nextPage") from exc
    if nxt <= current:
        raise ImmichApiError("Immich returned a non-advancing search nextPage")
    return nxt


def _parse_next_cursor(raw: object, *, current: str | None) -> str:
    """Validate an opaque Immich `nextCursor`, rejecting one that would repeat the same page."""
    if not isinstance(raw, str) or not raw:
        raise ImmichApiError("Immich returned a malformed search nextCursor")
    if raw == current:
        raise ImmichApiError("Immich returned a non-advancing search nextCursor")
    return raw


@dataclass(frozen=True)
class AssetPage:
    """One page of search results; `next_token` is opaque and None on the last page."""

    items: list[dict[str, Any]]
    next_token: str | None


@dataclass(frozen=True)
class ImmichUser:
    """The account an API key belongs to, exactly as the server sent it."""

    id: str
    name: str
    email: str


@dataclass(frozen=True)
class ImmichLibrary:
    """An external library, reduced to what is needed to find the right one."""

    id: str
    import_paths: tuple[str, ...]


@dataclass(frozen=True)
class ImmichPerson:
    """One person in Immich; `name` is empty for an unnamed one."""

    id: str
    name: str


def _parse_people_page(data: object) -> tuple[list[ImmichPerson], bool]:
    """Return the people of one page and whether another follows; never guess either."""
    page = data if isinstance(data, dict) else {}
    rows, has_next = page.get("people"), page.get("hasNextPage")
    if not isinstance(rows, list) or not isinstance(has_next, bool):
        raise ImmichApiError("Immich returned a malformed list of people")
    people: list[ImmichPerson] = []
    for row in rows:
        person = row if isinstance(row, dict) else {}
        # `name` may be null instead of empty, but a missing one is not an unnamed person.
        person_id, name = person.get("id"), person.get("name", False)
        if not isinstance(person_id, str) or not person_id or not isinstance(name, str | None):
            raise ImmichApiError("Immich returned a malformed person")
        people.append(ImmichPerson(id=person_id, name=name or ""))
    return people, has_next


@dataclass
class ImmichRequestStats:
    """Running totals of HTTP traffic; `seconds` excludes waits between retries."""

    requests: int = 0
    retries: int = 0
    seconds: float = 0.0


def _parse_retry_after(raw: str | None) -> float | None:
    """Return the seconds asked for by `Retry-After` (delta or HTTP date), or None if unusable."""
    value = (raw or "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.timestamp() - time.time()


def _parse_library(raw: object) -> ImmichLibrary:
    library = raw if isinstance(raw, dict) else {}
    library_id, paths = library.get("id"), library.get("importPaths")
    if (
        not isinstance(library_id, str)
        or not isinstance(paths, list)
        or not all(isinstance(path, str) for path in paths)
    ):
        raise ImmichApiError("Immich returned a malformed library for GET /api/libraries")
    return ImmichLibrary(library_id, tuple(paths))


def _decode_response(resp: httpx.Response, target: str, *, expect_empty: bool = False) -> Any:
    """Return the JSON body, or None for the HTTP 204 answer that `expect_empty` requires."""
    if resp.status_code >= 400:
        raise ImmichApiError(
            f"Immich returned HTTP {resp.status_code} for {target}", status_code=resp.status_code
        )
    if expect_empty:
        if resp.status_code != 204:
            raise ImmichApiError(
                f"Immich returned HTTP {resp.status_code} instead of 204 for {target}",
                status_code=resp.status_code,
            )
        return None
    try:
        return resp.json()
    except ValueError as exc:
        raise ImmichApiError(
            f"Immich returned invalid JSON for {target}", status_code=resp.status_code
        ) from exc


class ImmichClient:
    """Typed REST client for Immich external-library metadata reads and diagnostics."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.stats = ImmichRequestStats()
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ImmichClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        max_attempts: int = _MAX_ATTEMPTS,
        expect_empty: bool = False,
    ) -> Any:
        """Send one logical request, retrying transient failures within a fixed total wait."""
        target = f"{method} {path}"
        waited = 0.0
        attempt = 1
        while True:
            retry_after = 0.0
            status_code: int | None = None
            try:
                resp = self._send(method, path, json_body)
            except httpx.HTTPError as exc:
                if attempt >= max_attempts:
                    raise ImmichApiError(f"Immich request {target} failed: {exc}") from exc
                reason = str(exc)
            else:
                if attempt >= max_attempts or resp.status_code not in _RETRYABLE_STATUS:
                    return _decode_response(resp, target, expect_empty=expect_empty)
                retry_after = _parse_retry_after(resp.headers.get("Retry-After")) or 0.0
                status_code = resp.status_code
                reason = f"HTTP {status_code}"
            delay = max(attempt * _BACKOFF_STEP_SECONDS, retry_after)
            if waited + delay > MAX_RETRY_WAIT_SECONDS:
                raise ImmichApiError(
                    f"Immich request {target} not retried after {reason}: the wait would exceed "
                    f"the {MAX_RETRY_WAIT_SECONDS:g}s limit",
                    status_code=status_code,
                )
            time.sleep(delay)
            waited += delay
            attempt += 1
            self.stats.retries += 1

    def _send(self, method: str, path: str, json_body: dict[str, Any] | None) -> httpx.Response:
        self.stats.requests += 1
        started = time.perf_counter()
        try:
            return self._client.request(method, path, json=json_body)
        finally:
            self.stats.seconds += time.perf_counter() - started

    def get_current_user(self) -> ImmichUser:
        """Return the account that owns the API key; the key needs the `user.read` permission."""
        path = "/api/users/me"
        data = self._request_json("GET", path)
        user = data if isinstance(data, dict) else {}
        # `name` may be null instead of empty, but a missing one is not an Immich account.
        user_id, name, email = user.get("id"), user.get("name", False), user.get("email")
        if not (
            isinstance(user_id, str) and isinstance(name, str | None) and isinstance(email, str)
        ):
            raise ImmichApiError(f"Immich returned a malformed user for GET {path}")
        if not user_id or not email:
            raise ImmichApiError(f"Immich returned an incomplete user for GET {path}")
        return ImmichUser(id=user_id, name=name or "", email=email)

    def get_api_key_permissions(self) -> frozenset[str]:
        """Return the permissions of the API key itself, which every key may ask for.

        `all` stands for every permission. The key's name and id in the answer are dropped.
        """
        path = "/api/api-keys/me"
        data = self._request_json("GET", path)
        permissions = data.get("permissions") if isinstance(data, dict) else None
        if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
            raise ImmichApiError(f"Immich returned a malformed API key for GET {path}")
        return frozenset(permissions)

    def list_libraries(self) -> list[ImmichLibrary]:
        """Return all external libraries.

        Needs the key of an administrator with the `library.read` permission.
        """
        data = self._request_json("GET", "/api/libraries")
        if not isinstance(data, list):
            raise ImmichApiError("Immich returned a malformed library list for GET /api/libraries")
        return [_parse_library(item) for item in data]

    def request_library_scan(self, library_id: str) -> None:
        """Queue a scan of one library; the key also needs the `library.update` permission.

        Never retried: Immich does not merge scan jobs, so a retry could queue a second scan.
        """
        # `is_valid_uuid` ignores surrounding whitespace, which must not reach the URL.
        if library_id != library_id.strip() or not is_valid_uuid(library_id):
            raise ImmichApiError("Immich returned a library id that is not a UUID")
        path = f"/api/libraries/{library_id}/scan"
        self._request_json("POST", path, max_attempts=1, expect_empty=True)

    def list_people(self) -> list[ImmichPerson]:
        """Return the people of the key's account, hidden ones too; needs `person.read`.

        Immich leaves out unnamed people with few faces. A person that moves to a later page
        while the list is read is returned once.
        """
        people: dict[str, ImmichPerson] = {}
        for page in range(1, MAX_PEOPLE_PAGES + 1):
            path = f"/api/people?page={page}&size={PEOPLE_PAGE_SIZE}&withHidden=true"
            try:
                data = self._request_json("GET", path)
            except ImmichApiError as exc:
                if exc.status_code != 403:
                    raise
                raise ImmichApiError(
                    "The Immich API key may not read people. Give it the person.read permission "
                    "in Immich, then try again.",
                    status_code=exc.status_code,
                ) from exc
            found, has_next = _parse_people_page(data)
            known = len(people)
            people.update((person.id, person) for person in found)
            if not has_next:
                return list(people.values())
            if len(people) == known:
                raise ImmichApiError("Immich returned a page with no new people before the last")
        raise ImmichApiError(f"Immich list of people exceeded {MAX_PEOPLE_PAGES} pages")

    def list_albums(self) -> list[dict[str, Any]]:
        data = self._request_json("GET", "/api/albums")
        return list(data) if isinstance(data, list) else []

    def list_owned_albums(self) -> list[dict[str, Any]]:
        """Return the user's own albums; with an unknown server version, possibly shared ones too.

        Since 3.0 the list also has albums shared with the user unless `isOwned` is sent. Earlier
        releases return only owned albums and do not know the parameter.
        """
        version = self.server_version
        query = (
            "?isOwned=true" if version is not None and version >= SHARED_ALBUM_LIST_VERSION else ""
        )
        data = self._request_json("GET", f"/api/albums{query}")
        if not isinstance(data, list) or not all(isinstance(album, dict) for album in data):
            raise ImmichApiError("Immich returned a malformed album list for GET /api/albums")
        return [dict(album) for album in data]

    def get_album(self, album_id: str) -> dict[str, Any]:
        data = self._request_json("GET", f"/api/albums/{album_id}")
        return dict(data) if isinstance(data, dict) else {}

    def get_server_version(self) -> tuple[int, ...]:
        """Return major, minor and patch of the server; it needs no valid API key."""
        path = "/api/server/version"
        data = self._request_json("GET", path)
        answer = data if isinstance(data, dict) else {}
        parts = [answer.get(key) for key in ("major", "minor", "patch")]
        version = tuple(part for part in parts if isinstance(part, int) and is_count(part))
        if len(version) != len(parts):
            raise ImmichApiError(f"Immich returned a malformed version for GET {path}")
        return version

    @cached_property
    def server_version(self) -> tuple[int, ...] | None:
        """Server version, asked once per client; None after a failed or unusable answer."""
        try:
            return self.get_server_version()
        except ImmichApiError:
            return None

    @property
    def _structured_search(self) -> bool:
        """Whether the server takes the structured search body.

        An unknown version means the flat body, which every release accepts.
        """
        version = self.server_version
        return version is not None and version >= STRUCTURED_SEARCH_VERSION

    @property
    def supports_unstacked_filter(self) -> bool:
        """Whether `withStacked: false` really leaves out stacked assets.

        The flat search of older servers (2.0.0 and before 3.2.0) accepts the field but never
        applies it, so only the structured search is trusted. An unknown version is not.
        """
        return self._structured_search

    def _search_body(
        self,
        *,
        size: int,
        token: str | None,
        path_prefix: str | None = None,
        album_id: str | None = None,
        updated_since: str | None = None,
        unstacked_only: bool = False,
    ) -> dict[str, Any]:
        """Build a search body in the server's shape; Immich rejects a mix of the two."""
        if unstacked_only and not self.supports_unstacked_filter:
            raise ImmichApiError(
                "This Immich server does not support filtering out stacked assets "
                f"(needs {'.'.join(map(str, STRUCTURED_SEARCH_VERSION))} or newer)"
            )
        # A top-level field in both shapes. Leaving it out returns stacked assets too.
        stacks = {"withStacked": False} if unstacked_only else {}
        if not self._structured_search:
            flat: dict[str, Any] = {"page": int(token or 1), "size": size, **stacks}
            if path_prefix is not None:
                flat["originalPath"] = path_prefix
            if album_id is not None:
                flat["albumIds"] = [album_id]
            if updated_since is not None:
                flat["updatedAfter"] = updated_since  # inclusive, despite the name
            return flat
        # Flat searches leave out trashed assets by default; structured ones have to ask for it.
        tree: dict[str, Any] = {"trashedAt": {"eq": None}}
        if path_prefix is not None:
            tree["originalPath"] = {"startsWith": path_prefix}
        if album_id is not None:
            tree["albumIds"] = {"any": [album_id]}
        if updated_since is not None:
            tree["updatedAt"] = {"gte": updated_since}
        body: dict[str, Any] = {"filter": tree, "size": size, **stacks}
        if token is not None:
            body["cursor"] = token
        return body

    @property
    def _token_key(self) -> str:
        return "nextCursor" if self._structured_search else "nextPage"

    def _next_token(self, assets: dict[str, Any], token: str | None) -> str | None:
        raw = assets.get(self._token_key)
        if raw is None:
            return None
        if self._structured_search:
            return _parse_next_cursor(raw, current=token)
        return str(_parse_next_page(raw, current=int(token or 1)))

    def search_external_assets(
        self,
        *,
        external_root: str = "/",
        token: str | None = None,
        size: int = 100,
        updated_since: str | None = None,
        unstacked_only: bool = False,
        strict: bool = False,
    ) -> AssetPage:
        """Return one page of the timeline, filtered by the server to roughly `external_root`.

        The filter can return assets outside the root, so callers must still check each path.
        Pass `next_token` of the previous page as `token` to get the following one.
        `updated_since` limits the search to assets whose `updatedAt` is that time or later.
        `unstacked_only` limits it to assets that are in no Immich stack.
        A malformed answer reads as an empty last page, or raises if `strict` is set.
        """
        body = self._search_body(
            size=size,
            token=token,
            path_prefix=_server_path_prefix(external_root),
            updated_since=updated_since,
            unstacked_only=unstacked_only,
        )
        data = self._request_json("POST", _SEARCH_PATH, json_body=body)
        assets = data.get("assets") if isinstance(data, dict) else None
        if not isinstance(assets, dict) or not isinstance(assets.get("items"), list):
            if strict:
                raise ImmichApiError(f"Immich returned malformed search for POST {_SEARCH_PATH}")
            return AssetPage([], None)
        if not all(isinstance(item, dict) for item in assets["items"]):
            if strict:
                raise ImmichApiError(f"Immich returned malformed search for POST {_SEARCH_PATH}")
            return AssetPage([], None)
        items = [dict(item) for item in assets["items"]]
        return AssetPage(items, self._page_next_token(assets, len(items), size, token))

    def _page_next_token(
        self, assets: dict[str, Any], item_count: int, size: int, token: str | None
    ) -> str | None:
        if self._token_key in assets:
            return self._next_token(assets, token)
        if item_count < size:
            return None
        if self._structured_search:
            raise ImmichApiError("Immich returned a full search page without nextCursor")
        return str(int(token or 1) + 1)

    def search_offline_assets(
        self, *, external_root: str = "/", size: int = OFFLINE_PAGE_SIZE
    ) -> list[dict[str, Any]]:
        """Return one page of offline assets, including trashed ones, in a single request.

        The server filters them to roughly `external_root`, so that another library cannot fill
        the page. As in `search_external_assets`, callers must still check each path.
        Never retried, and a malformed answer raises instead of reading as "nothing offline".
        """
        path = _SEARCH_PATH
        prefix = _server_path_prefix(external_root)
        body: dict[str, Any]
        if self._structured_search:
            # Not from `_search_body`: its `trashedAt` condition would hide nearly every offline
            # asset, because Immich moves them to the trash.
            tree: dict[str, Any] = {"isOffline": {"eq": True}}
            if prefix is not None:
                tree["originalPath"] = {"startsWith": prefix}
            body = {"filter": tree, "size": size}
        else:
            body = {"isOffline": True, "page": 1, "size": size}
            if prefix is not None:
                body["originalPath"] = prefix
        data = self._request_json("POST", path, json_body=body, max_attempts=1)
        assets = data.get("assets") if isinstance(data, dict) else None
        items = assets.get("items") if isinstance(assets, dict) else None
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ImmichApiError(f"Immich returned malformed offline search for POST {path}")
        return [dict(item) for item in items]

    def search_album_assets(self, album_id: str, *, size: int = 100) -> list[dict[str, Any]]:
        """Return every asset in `album_id` via search `albumIds`, following the next token.

        Immich 3.0 removed `assets` from `GET /api/albums/{id}`; the search endpoint is the
        supported membership source on 3.x/4.x and accepts `albumIds` on 2.x as well.
        Raises `ImmichApiError` when more than `MAX_ALBUM_SEARCH_PAGES` pages are needed.
        """
        path = _SEARCH_PATH
        items: list[dict[str, Any]] = []
        token: str | None = None
        for _ in range(MAX_ALBUM_SEARCH_PAGES):
            body = self._search_body(size=size, token=token, album_id=album_id)
            data = self._request_json("POST", path, json_body=body)
            assets = data.get("assets") if isinstance(data, dict) else None
            if not isinstance(assets, dict) or not isinstance(assets.get("items"), list):
                raise ImmichApiError(f"Immich returned malformed album search for POST {path}")
            page_items = assets["items"]
            for item in page_items:
                item_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id:
                    raise ImmichApiError(f"Immich returned unusable album asset for POST {path}")
                items.append(dict(item))
            token = self._page_next_token(assets, len(page_items), size, token)
            if token is None:
                return items
        raise ImmichApiError(f"Immich album search exceeded {MAX_ALBUM_SEARCH_PAGES} pages")

    def probe_sample_match_rate(
        self, index: ExportDbPathIndex, external_root: str, *, size: int = 50
    ) -> float:
        """Return fraction of sampled Immich assets matching `export.db`.

        The sample is not filtered by path, so a wrong `external_root` lowers the rate.
        """
        items = self.search_external_assets(size=size).items
        if not items:
            return 1.0
        matched = sum(
            1 for item in items if index.resolve(str(item.get("originalPath", "")), external_root)
        )
        return matched / len(items)


def iter_external_assets(
    client: ImmichClient,
    immich: ImmichConfig,
    *,
    updated_since: str | None = None,
    unstacked_only: bool = False,
) -> Iterator[dict[str, Any]]:
    """Page through the external-library assets: all, those updated since a time, or unstacked.

    A malformed page raises instead of ending the scan early: callers plan from the whole scan, so
    assets on unread pages would look like they are in no album, or not in Immich at all.
    """
    token: str | None = None
    limits: dict[str, Any] = {}
    if updated_since is not None:
        limits["updated_since"] = updated_since
    if unstacked_only:
        limits["unstacked_only"] = True
    max_pages = math.ceil(MAX_SCAN_ASSETS / immich.page_size)
    for _ in range(max_pages):
        page = client.search_external_assets(
            external_root=immich.external_root,
            token=token,
            size=immich.page_size,
            strict=True,
            **limits,
        )
        yield from page.items
        token = page.next_token
        if token is None:
            return
    raise ImmichApiError(f"Immich asset search exceeded {max_pages} pages")


def fetch_album_assets(
    client: ImmichClient, album: dict[str, Any], *, use_search: bool, page_size: int
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Return (assets, membership is verified, whether to use search from now on)."""
    album_id = str(album.get("id", ""))
    assets: Any = None
    if not use_search:
        detail = client.get_album(album_id)
        use_search = "assets" not in detail
        assets = detail.get("assets")
    if isinstance(assets, list):
        return assets, True, use_search
    assets = client.search_album_assets(album_id, size=page_size)
    asset_count, has_valid_count = _asset_count(album)
    found = len({asset["id"] for asset in assets})
    return assets, has_valid_count and found >= asset_count, use_search


def _asset_count(album: dict[str, Any]) -> tuple[int, bool]:
    """Return (count, is_valid); is_valid means assetCount was present and an integer."""
    count = album.get("assetCount")
    if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
        return count, True
    return 0, False


@dataclass(frozen=True)
class ImmichCanary:
    """Mount canary recorded by a bridge tick; holds counts only, never asset paths or IDs.

    Immich marks assets offline when it scans the library (daily by default), so a failed mount
    shows up on the first bridge tick after that scan, not the moment the mount fails.
    """

    state: str
    offline_count: int | None
    offline_truncated: bool
    live_count: int
    matched_count: int
    checked_at: float
    full_sweep_at: float  # when live_count and matched_count were counted
    warnings: tuple[str, ...] = ()

    @property
    def match_rate(self) -> float | None:
        """Matched share of live assets; None (never 1.0) when there are no live assets."""
        return self.matched_count / self.live_count if self.live_count else None


def _canary_warnings(
    offline: tuple[int, bool] | None, live_count: int, matched_count: int, synced_count: int
) -> tuple[str, ...]:
    warnings: list[str] = []
    if offline is not None:
        offline_count, truncated = offline
        total = offline_count + live_count
        # A full page is only a lower bound on the offline count, so it always counts as a spike.
        # Zero matches on a full page means the offline assets belong to another library,
        # which the server's path filter cannot always leave out (see `_server_path_prefix`).
        if offline_count > 0 and (
            truncated or (total and offline_count / total > OFFLINE_SHARE_THRESHOLD)
        ):
            warnings.append(OFFLINE_SPIKE)
    if live_count == 0:
        if synced_count > 0:
            warnings.append(NO_LIVE_ASSETS)
    elif matched_count / live_count < MATCH_RATE_FLOOR:
        warnings.append(PATH_MISMATCH)
    return tuple(warnings)


def record_immich_canary(
    state_dir: Path,
    *,
    offline: tuple[int, bool] | None,
    live_count: int,
    matched_count: int,
    synced_count: int,
    full_sweep: bool = True,
) -> ImmichCanary | None:
    """Evaluate the canary and atomically write it (mode 0600) to `state_dir`.

    `offline` is `(count under external_root, page was full)`, or None when the request failed.
    A tick that did not page every asset must pass `full_sweep=False`: the live and matched
    counts and time of the last full sweep are kept, and nothing is written if there was none.
    """
    now = full_sweep_at = time.time()
    if not full_sweep:
        baseline = load_immich_canary(state_dir)
        if baseline is None:
            return None
        live_count, matched_count = baseline.live_count, baseline.matched_count
        full_sweep_at = baseline.full_sweep_at
    warnings = _canary_warnings(offline, live_count, matched_count, synced_count)
    # A full page with no match under the root cannot be judged: unknown, not a spike.
    unknown = offline is None or (offline[0] == 0 and offline[1])
    state = "warn" if warnings else ("unknown" if unknown else "ok")
    record = ImmichCanary(
        state=state,
        offline_count=None if offline is None else offline[0],
        offline_truncated=offline is not None and offline[1],
        live_count=live_count,
        matched_count=matched_count,
        checked_at=now,
        full_sweep_at=full_sweep_at,
        warnings=warnings,
    )
    with PinnedDir(state_dir, create=True) as pinned:
        pinned.write_atomic(
            IMMICH_CANARY_FILE, json.dumps(asdict(record), indent=2, sort_keys=True), mode=0o600
        )
    return record


def load_immich_canary(state_dir: Path) -> ImmichCanary | None:
    """Read the recorded canary, or None when it is missing, unreadable, or malformed."""
    try:
        with PinnedDir(state_dir) as pinned, pinned.open_text(IMMICH_CANARY_FILE) as handle:
            text = handle.read(MAX_CANARY_BYTES + 1)
        if len(text.encode("utf-8")) > MAX_CANARY_BYTES:
            return None
        raw = json.loads(text)
    except (OSError, ValueError, RecursionError, UnsafePathError):
        return None
    if not isinstance(raw, dict):
        return None
    offline, checked_at, warnings = (
        raw.get(key) for key in ("offline_count", "checked_at", "warnings")
    )
    # Records without this field predate it and were all written by full sweeps.
    raw = {"full_sweep_at": checked_at, **raw}
    if (
        raw.get("state") not in _CANARY_STATES
        or not (offline is None or is_count(offline))
        or not is_count(raw.get("live_count"))
        or not is_count(raw.get("matched_count"))
        or raw["matched_count"] > raw["live_count"]
        or not is_timestamp(checked_at)
        or not is_timestamp(raw["full_sweep_at"])
        or not isinstance(warnings, list)
        or not all(code in CANARY_WARNINGS for code in warnings)
    ):
        return None
    return ImmichCanary(
        state=raw["state"],
        offline_count=offline,
        offline_truncated=raw.get("offline_truncated") is True,
        live_count=raw["live_count"],
        matched_count=raw["matched_count"],
        checked_at=float(raw["checked_at"]),
        full_sweep_at=float(raw["full_sweep_at"]),
        warnings=tuple(warnings),
    )


def read_jsonl_queue(queue_path: Path) -> list[dict[str, Any]]:
    """Read bounded JSONL metadata queue operations produced by an external pipeline."""
    if not queue_path.exists():
        return []
    with (
        PinnedDir(queue_path.parent.resolve()) as pinned,
        pinned.open_text(queue_path.name) as stream,
    ):
        return list(bounded_iter_jsonl(stream, source=queue_path.name))
