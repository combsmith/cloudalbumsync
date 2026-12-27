"""Shapes of the Immich API for the synthetic server: one per corpus file, and a derived next major.

A shape decides which request fields a server accepts and which answer fields it sends. The data
and the search rules stay in `SyntheticImmichServer`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from cloudalbumsync.immich_contract import Version
from scripts.immich_api_fixture import (
    FIXTURE_DIR,
    ApiEndpoint,
    ApiExcerpt,
    ApiField,
    field_steps,
)
from tests.immich_api_corpus import load_fixture, parse_version

Fields = dict[str, ApiField]


@dataclass(frozen=True)
class ImmichShape:
    """The API of one release, or with `derived` a guess at the next major version (ADR-0009).

    A derived shape returns null instead of an empty string wherever null is allowed.
    """

    api: ApiExcerpt
    label: str
    derived: bool = False

    @property
    def version(self) -> Version:
        return parse_version(self.api["version"])

    def endpoint(self, request: httpx.Request) -> ApiEndpoint | None:
        for name, endpoint in self.api["endpoints"].items():
            method, _, template = name.partition(" ")
            if method == request.method and _fits(request.url.path, template):
                return endpoint
        return None

    def rejects(self, request: httpx.Request) -> str | None:
        """Return the first thing in the request that the API does not have, or None."""
        endpoint = self.endpoint(request)
        if endpoint is None:
            return "endpoint"
        unknown = [name for name in request.url.params if name not in endpoint["query"]]
        if request.content:
            unknown += _unknown_fields(json.loads(request.content), endpoint["body"])
        return unknown[0] if unknown else None

    def reduce(self, request: httpx.Request, data: object) -> Any:
        """Return the answer with only the fields of the API."""
        endpoint = self.endpoint(request)
        assert endpoint is not None  # `rejects` comes first
        return _reduce(data, "", endpoint["answer"], empty_is_null=self.derived)


def _fits(path: str, template: str) -> bool:
    steps, wanted = path.split("/"), template.split("/")
    return len(steps) == len(wanted) and all(
        name in ("{id}", step) for step, name in zip(steps, wanted, strict=True)
    )


def _unknown_fields(value: object, fields: Fields, path: str = "") -> Iterator[str]:
    """Yield the outermost body fields that the API lacks, or that are null and must not be."""
    for name, item in value.items() if isinstance(value, dict) else ():
        child = f"{path}.{name}" if path else name
        if child not in fields or (item is None and not fields[child]["null"]):
            yield child
        else:
            yield from _unknown_fields(item, fields, child)


def _reduce(value: object, path: str, fields: Fields, *, empty_is_null: bool) -> Any:
    """Leave out unknown fields. The server's data must have all others that are required."""
    if isinstance(value, list):
        return [_reduce(v, f"{path}[]", fields, empty_is_null=empty_is_null) for v in value]
    if isinstance(value, dict):
        paths = {f"{path}.{name}" if path else name: name for name in value}
        for field, about in fields.items():
            is_child = not field.endswith("[]") and field.rpartition(".")[0] == path
            assert not (is_child and about["required"]) or field in paths, f"{field} is missing"
        return {
            name: _reduce(value[name], child, fields, empty_is_null=empty_is_null)
            for child, name in paths.items()
            if child in fields
        }
    may_be_null = fields[path]["null"]
    assert value is not None or may_be_null, f"{path} is null"
    return None if value == "" and may_be_null and empty_is_null else value


def _without_deprecated(fields: Fields) -> Fields:
    """Leave out deprecated fields and everything inside them."""
    return {
        path: field
        for path, field in fields.items()
        if not any(step in fields and fields[step]["deprecated"] for step in field_steps(path))
    }


def derive_next_major(newest: ImmichShape) -> ImmichShape:
    """Apply what Immich announced for its next major version to the newest release."""
    api = newest.api
    endpoints: dict[str, ApiEndpoint] = {
        name: {
            **endpoint,
            "query": _without_deprecated(endpoint["query"]),
            "body": _without_deprecated(endpoint["body"]),
            "answer": _without_deprecated(endpoint["answer"]),
        }
        for name, endpoint in api["endpoints"].items()
    }
    # Without a digest it could never be read as a corpus file.
    derived: ApiExcerpt = {
        "digest": "",
        "endpoints": endpoints,
        "format_version": api["format_version"],
        "version": f"{newest.version[0] + 1}.0.0",
    }
    return ImmichShape(derived, f"next-major-derived-from-{newest.label}", derived=True)


def load_shapes(folder: Path = FIXTURE_DIR) -> list[ImmichShape]:
    """Return a shape for each corpus file, oldest first, and then the derived next major."""
    excerpts = [load_fixture(path) for path in folder.glob("*.json")]
    shapes = sorted(
        (ImmichShape(api, api["version"]) for api in excerpts), key=lambda shape: shape.version
    )
    return [*shapes, derive_next_major(shapes[-1])]
