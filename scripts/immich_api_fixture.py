#!/usr/bin/env python3
"""Reduce a published Immich API description to a test fixture.

The source is a local copy of `open-api/immich-openapi-specs.json` at a release tag. The script
makes no network request. It keeps only the endpoints and fields in `immich_contract.py`, with
their types and flags. The source is treated as untrusted: only plain names, known types and
version numbers reach the fixture, and a construct the script does not understand stops it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast

from cloudalbumsync.immich_contract import ENDPOINTS, Endpoint

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "immich_api"
FORMAT_VERSION = 1
_API_PREFIX = "/api"  # in `servers` of the description, not in its paths
_JSON = "application/json"
_VERSION_RE = re.compile(r"(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){2}")
_OPENAPI_RE = re.compile(r"3\.([01])\.[0-9]{1,2}")
_PERMISSION_RE = re.compile(r"[A-Za-z]{1,40}(?:\.[A-Za-z]{1,40}){0,3}")
_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{1,40}(?:\.[A-Za-z0-9_-]{1,40}){0,3}")
_REF_RE = re.compile(r"#/components/schemas/([A-Za-z0-9_.-]{1,200})")
_STEP_RE = re.compile(r"\[\]|[^.\[\]]+")

_TYPES = {"array", "boolean", "integer", "number", "object", "string"}
_STATES = {"Alpha", "Beta", "Deprecated", "Internal", "Stable"}
_WRAPPERS = {"$ref", "allOf", "anyOf", "oneOf"}
_SHAPE_KEYS = {"type", "enum", "items", "properties", "required"}
_FLAG_KEYS = {"deprecated", "nullable", "x-immich-state"}
# Text, and limits on values, which the contract does not cover.
_IGNORED_SCHEMA_KEYS = {
    "additionalProperties",
    "default",
    "description",
    "example",
    "examples",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "format",
    "maxItems",
    "maxLength",
    "maximum",
    "minItems",
    "minLength",
    "minimum",
    "pattern",
    "title",
    "uniqueItems",
    "x-immich-history",
}
_SCHEMA_KEYS = _WRAPPERS | _SHAPE_KEYS | _FLAG_KEYS | _IGNORED_SCHEMA_KEYS
_OPERATION_KEYS = {
    "deprecated",
    "description",
    "operationId",
    "parameters",
    "requestBody",
    "responses",
    "security",
    "summary",
    "tags",
    "x-immich-admin-only",
    "x-immich-history",
    "x-immich-permission",
    "x-immich-state",
}
_PARAMETER_KEYS = {
    "deprecated",
    "description",
    "example",
    "in",
    "name",
    "required",
    "schema",
    "x-immich-history",
    "x-immich-state",
}


class ApiField(TypedDict):
    """One parameter or field; `values` is there only if the API lists the allowed values."""

    deprecated: bool
    null: bool
    required: bool
    type: str
    values: NotRequired[list[str]]


class ApiEndpoint(TypedDict):
    """One endpoint; the keys of the three parts are field paths as in the contract."""

    answer: dict[str, ApiField]
    body: dict[str, ApiField]
    deprecated: bool
    no_content: bool
    permission: str | None
    query: dict[str, ApiField]


class ApiExcerpt(TypedDict):
    """The content of a fixture; the keys of `endpoints` are like `GET /api/albums`."""

    digest: str
    endpoints: dict[str, ApiEndpoint]
    format_version: int
    version: str


class FixtureError(ValueError):
    """The source cannot become a fixture."""


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise FixtureError(message)


def _shown(value: object) -> str:
    return ascii(value)[:80]


def _object(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise FixtureError(f"{what} must be a JSON object")
    return value


def _list(value: object, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise FixtureError(f"{what} must be a JSON list")
    return value


def _match(pattern: re.Pattern[str], value: object, what: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise FixtureError(f"{what} is not allowed: {_shown(value)}")
    return value


def _known_keys(data: dict[str, Any], known: set[str], what: str) -> None:
    unknown = ", ".join(_shown(key) for key in sorted(data.keys() - known))
    _require(not unknown, f"{what} has unknown keys: {unknown}")


def _flag(data: dict[str, Any], key: str) -> bool:
    value = data.get(key, False)
    if not isinstance(value, bool):
        raise FixtureError(f"{key} must be true or false")
    return value


def _is_deprecated(data: dict[str, Any]) -> bool:
    """Read both marks: Immich gives some deprecated fields only the second one."""
    state = data.get("x-immich-state", "Stable")
    _require(state in _STATES, f"x-immich-state is not known: {_shown(state)}")
    return _flag(data, "deprecated") or bool(state == "Deprecated")


def field_steps(path: str) -> list[str]:
    """Return the paths of all parents and the field: `a[].b` gives `a`, `a[]` and `a[].b`."""
    return [path[: match.end()] for match in _STEP_RE.finditer(path)]


@dataclass(frozen=True)
class _Node:
    """A schema without references and wrappers."""

    type: str
    null: bool
    deprecated: bool
    values: list[str] | None = None
    items: object = None
    properties: dict[str, Any] = field(default_factory=dict)
    required: frozenset[str] = frozenset()

    def describe(self, *, required: bool) -> ApiField:
        described = ApiField(
            deprecated=self.deprecated, null=self.null, required=required, type=self.type
        )
        if self.values is not None:
            described["values"] = self.values
        return described


@dataclass(frozen=True)
class _Schemas:
    """Resolves the schemas of one description.

    OpenAPI 3.0 declares null with `nullable`. OpenAPI 3.1 uses the type `null`, in a list of
    types or as one of two alternatives. Each way is refused in the other version.
    """

    named: dict[str, Any]
    is_3_1: bool

    def resolve(self, schema: object, what: str, seen: frozenset[str] = frozenset()) -> _Node:
        data = _object(schema, f"schema of {what}")
        _known_keys(data, _SCHEMA_KEYS, f"schema of {what}")
        _require(not (self.is_3_1 and "nullable" in data), f"{what} uses nullable, unknown in 3.1")
        null, deprecated = _flag(data, "nullable"), _is_deprecated(data)
        wrappers = sorted(data.keys() & _WRAPPERS)
        if not wrappers:
            node = self._plain(data, what)
        else:
            _require(
                len(wrappers) == 1 and not data.keys() & _SHAPE_KEYS,
                f"{what} combines {', '.join(wrappers)} with other content",
            )
            node, null_branch = self._unwrap(wrappers[0], data[wrappers[0]], what, seen)
            null = null or null_branch
        return replace(node, null=node.null or null, deprecated=node.deprecated or deprecated)

    def _unwrap(
        self, wrapper: str, content: object, what: str, seen: frozenset[str]
    ) -> tuple[_Node, bool]:
        """Return the only real schema in a wrapper, and whether null is the alternative."""
        if wrapper == "$ref":
            name = _match(_REF_RE, content, f"$ref of {what}").rpartition("/")[2]
            _require(name not in seen, f"schema {name} refers to itself")
            _require(name in self.named, f"schema {name} does not exist")
            return self.resolve(self.named[name], what, seen | {name}), False
        choices = _list(content, f"{wrapper} of {what}")
        real = [choice for choice in choices if choice != {"type": "null"}]
        has_null = len(real) < len(choices)
        understood = not has_null if wrapper == "allOf" else has_null and self.is_3_1
        _require(
            len(real) == 1 and len(choices) <= 2 and understood,
            f"{wrapper} of {what} is not a single schema with or without null",
        )
        return self.resolve(real[0], what, seen), has_null

    def _plain(self, data: dict[str, Any], what: str) -> _Node:
        kind, null = self._type(data.get("type"), what)
        required = _list(data.get("required", []), f"required of {what}")
        _require(all(isinstance(name, str) for name in required), f"required of {what} is unusable")
        _require(kind != "array" or "items" in data, f"array {what} has no items")
        return _Node(
            type=kind,
            null=null,
            deprecated=False,
            values=self._values(data["enum"], what) if "enum" in data else None,
            items=data.get("items"),
            properties=_object(data.get("properties", {}), f"properties of {what}"),
            required=frozenset(required),
        )

    def _type(self, declared: object, what: str) -> tuple[str, bool]:
        names = declared if self.is_3_1 and isinstance(declared, list) else [declared]
        real = [name for name in names if name != "null"]
        ok = len(real) == 1 and len(names) <= 2 and isinstance(real[0], str) and real[0] in _TYPES
        _require(ok, f"type of {what} is not known: {_shown(declared)}")
        return str(real[0]), len(real) < len(names)

    def _values(self, declared: object, what: str) -> list[str]:
        # Null in the list repeats what the type says, so it is no value of its own.
        listed = [value for value in _list(declared, f"enum of {what}") if value is not None]
        _require(bool(listed), f"enum of {what} has no values")
        return sorted({_match(_VALUE_RE, value, f"enum value of {what}") for value in listed})


def _child(schemas: _Schemas, parent: _Node, step: str, what: str) -> tuple[_Node, bool] | None:
    """Return the element or property that `step` ends with, and whether it is always there."""
    if step.endswith("[]"):
        return (schemas.resolve(parent.items, what), True) if parent.type == "array" else None
    name = step.rpartition(".")[2]
    if name not in parent.properties:
        return None
    return schemas.resolve(parent.properties[name], what), name in parent.required


def _collect(
    schemas: _Schemas, schema: object, paths: Iterable[str], what: str
) -> tuple[dict[str, ApiField], dict[str, _Node]]:
    """Describe the fields at `paths` and their parents. Fields the API lacks are left out."""
    root = schemas.resolve(schema, what)
    _require(not root.null, f"{what} may be null as a whole")
    nodes, fields = {"": root}, dict[str, ApiField]()
    for path in paths:
        parent = root
        for step in field_steps(path):
            if step not in nodes:
                found = _child(schemas, parent, step, f"{what} {step}")
                if found is None:
                    break
                nodes[step], required = found
                fields[step] = nodes[step].describe(required=required)
            parent = nodes[step]
    return fields, nodes


def _json_schema(holder: dict[str, Any], what: str) -> object:
    content = _object(holder.get("content"), f"content of {what}")
    _require(content.keys() == {_JSON}, f"{what} must be JSON and nothing else")
    return _object(content[_JSON], what).get("schema")


def _query(schemas: _Schemas, operation: dict[str, Any], entry: Endpoint) -> dict[str, ApiField]:
    wanted = {sent.path for sent in entry.query}
    fields: dict[str, ApiField] = {}
    for item in _list(operation.get("parameters", []), "parameters"):
        parameter = _object(item, "a parameter")
        _known_keys(parameter, _PARAMETER_KEYS, "a parameter")
        place, name = parameter.get("in"), parameter.get("name")
        required = _flag(parameter, "required")
        if place == "path":
            continue  # part of the address, which the contract lists as a whole
        if place != "query" or name not in wanted:
            _require(
                not required, f"required {place} parameter {_shown(name)} is not in the contract"
            )
            continue
        _require(name not in fields, f"parameter {name} is listed twice")
        node = schemas.resolve(parameter.get("schema"), f"parameter {name}")
        node = replace(node, deprecated=node.deprecated or _is_deprecated(parameter))
        fields[name] = node.describe(required=required)
    return fields


def _body(schemas: _Schemas, operation: dict[str, Any], entry: Endpoint) -> dict[str, ApiField]:
    if "requestBody" not in operation:
        return {}
    request = _object(operation["requestBody"], "the request body")
    if not entry.body:
        _require(not _flag(request, "required"), "a required request body is not in the contract")
        return {}
    paths = [sent.path for sent in entry.body]
    fields, nodes = _collect(schemas, _json_schema(request, "the request body"), paths, "body")
    known = {step for path in paths for step in field_steps(path)}
    parents = {"", *(step for path in paths for step in field_steps(path)[:-1])}
    for parent in sorted(parents & nodes.keys()):
        for name in sorted(nodes[parent].required):
            path = f"{parent}.{name}" if parent else name
            _require(path in known, f"required body field {_shown(path)} is not in the contract")
    return fields


def _answer(
    schemas: _Schemas, operation: dict[str, Any], entry: Endpoint
) -> tuple[dict[str, ApiField], bool]:
    """Return the fields of the answer, and whether success is HTTP 204 without content."""
    responses = _object(operation.get("responses"), "responses")
    codes = [code for code in responses if code.startswith("2")]
    _require(len(codes) == 1, "there must be exactly one successful response")
    if codes == ["204"]:
        return {}, True
    if not entry.answer:
        return {}, False
    schema = _json_schema(_object(responses[codes[0]], "the answer"), "the answer")
    return _collect(schemas, schema, [read.path for read in entry.answer], "answer")[0], False


def _endpoint(schemas: _Schemas, item: dict[str, Any], entry: Endpoint) -> ApiEndpoint | None:
    _require(
        not item.keys() & {"$ref", "parameters", "servers"},
        "$ref, parameters or servers for a whole path are not understood",
    )
    if entry.method.lower() not in item:
        return None
    operation = _object(item[entry.method.lower()], "an operation")
    _known_keys(operation, _OPERATION_KEYS, "the operation")
    permission = operation.get("x-immich-permission")
    if permission is not None:
        _match(_PERMISSION_RE, permission, "permission")
    answer, no_content = _answer(schemas, operation, entry)
    return {
        "answer": answer,
        "body": _body(schemas, operation, entry),
        "deprecated": _is_deprecated(operation),
        "no_content": no_content,
        "permission": permission,
        "query": _query(schemas, operation, entry),
    }


def _release_version(data: dict[str, Any]) -> str:
    version = _object(data.get("info"), "info").get("version")
    if isinstance(version, str) and "-" in version:
        raise FixtureError(f"pre-release versions are not added: {_shown(version)}")
    return _match(_VERSION_RE, version, "version")


def build_excerpt(data: object) -> ApiExcerpt:
    """Reduce a whole API description to what the contract names."""
    spec = _object(data, "an API description")
    version = _release_version(spec)
    openapi = _OPENAPI_RE.fullmatch(str(spec.get("openapi")))
    if openapi is None:
        raise FixtureError("only OpenAPI 3.0 and 3.1 are understood")
    _require(spec.get("servers") == [{"url": _API_PREFIX}], f"servers must be only {_API_PREFIX}")
    components = _object(spec.get("components"), "components")
    schemas = _Schemas(_object(components.get("schemas"), "schemas"), openapi[1] == "1")
    paths = _object(spec.get("paths"), "paths")
    endpoints: dict[str, ApiEndpoint] = {}
    for entry in ENDPOINTS:
        name, path = f"{entry.method} {entry.path}", entry.path.removeprefix(_API_PREFIX)
        if path not in paths:
            continue
        try:
            endpoint = _endpoint(schemas, _object(paths[path], "a path"), entry)
        except FixtureError as exc:
            raise FixtureError(f"{name}: {exc}") from exc
        if endpoint is not None:
            endpoints[name] = endpoint
    _require(bool(endpoints), "there is no endpoint of the contract in this description")
    excerpt: ApiExcerpt = {
        "digest": "",
        "endpoints": endpoints,
        "format_version": FORMAT_VERSION,
        "version": version,
    }
    excerpt["digest"] = content_digest(excerpt)
    return excerpt


def _compact_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def content_digest(excerpt: ApiExcerpt) -> str:
    """Return the SHA-256 of everything but the digest itself."""
    covered = {key: value for key, value in excerpt.items() if key != "digest"}
    return hashlib.sha256(_compact_json(covered).encode("ascii")).hexdigest()


def _json_lines(value: Mapping[str, Any], text: Callable[[Any], str]) -> str:
    members = [f"{_compact_json(key)}:{text(value[key])}" for key in sorted(value)]
    return "{\n" + ",\n".join(members) + "\n}" if members else "{}"


def serialize_excerpt(excerpt: ApiExcerpt) -> str:
    """Return sorted ASCII JSON with one field per line, so that a diff names the field."""

    def lines(depth: int) -> Callable[[Any], str]:
        def text(value: Any) -> str:
            nested = isinstance(value, dict) and depth > 0
            return _json_lines(value, lines(depth - 1)) if nested else _compact_json(value)

        return text

    return lines(4)(excerpt)  # excerpt, endpoints, endpoint, and its query, body and answer


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = dict(pairs)
    _require(len(members) == len(pairs), "duplicate key in the JSON text")
    return members


def _parse_json(text: str) -> object:
    try:
        return json.loads(text, object_pairs_hook=_unique_members)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise FixtureError("the file is not valid JSON") from exc


def parse_fixture(text: str) -> ApiExcerpt:
    """Read a fixture, and refuse it if its digest or format version does not match."""
    data = _object(_parse_json(text), "a fixture")
    _known_keys(data, set(ApiExcerpt.__annotations__), "the fixture")
    _require(data.get("format_version") == FORMAT_VERSION, "format_version is not known")
    excerpt = cast(ApiExcerpt, data)
    _require(
        data.get("digest") == content_digest(excerpt),
        "digest does not match; the fixture was edited by hand",
    )
    return excerpt


def write_fixture(excerpt: ApiExcerpt, output_dir: Path, *, force: bool = False) -> Path:
    """Write the fixture, named after the release."""
    path = output_dir / f"{excerpt['version']}.json"
    try:
        with path.open("w" if force else "x", encoding="utf-8", newline="\n") as handle:
            handle.write(serialize_excerpt(excerpt) + "\n")
    except FileExistsError as exc:
        raise FixtureError(f"{path.name} already exists; use --force to replace it") from exc
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create an Immich API test fixture.")
    parser.add_argument("source", type=Path, help="Local immich-openapi-specs.json of a release.")
    parser.add_argument("--output-dir", type=Path, default=FIXTURE_DIR, help="Fixture folder.")
    parser.add_argument("--force", action="store_true", help="Replace an existing fixture.")
    args = parser.parse_args(argv)
    try:
        excerpt = build_excerpt(_parse_json(args.source.read_text(encoding="utf-8")))
        path = write_fixture(excerpt, args.output_dir, force=args.force)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote {path}. Add its tag and commit to the README in that folder.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
