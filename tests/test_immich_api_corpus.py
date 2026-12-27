"""The contract against the published API of each Immich release in the corpus.

Every file in `tests/fixtures/immich_api/` is picked up on its own, so a new release needs a new
file and no change here. If a file fails, fix the client or the contract, never the file.
"""

from __future__ import annotations

import copy
import json
import re
import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from cloudalbumsync.immich_contract import (
    ENDPOINTS,
    NEWEST_TESTED_VERSION,
    OLDEST_TESTED_VERSION,
    AnswerField,
    fields_for,
)
from scripts.immich_api_fixture import (
    FIXTURE_DIR,
    ApiExcerpt,
    ApiField,
    content_digest,
    field_steps,
    main,
    serialize_excerpt,
)
from tests.immich_api_corpus import (
    DEPRECATED,
    EXCEPTED,
    FIXTURE_PATHS,
    MISSING,
    NOT_SENT,
    NULL_REJECTED,
    NULLABLE,
    OPTIONAL,
    Problem,
    check_contract,
    load_fixture,
    parse_version,
    value_missing,
)

SEED_VERSIONS = {"3.0.0", "3.2.0", "3.4.3", "4.0.1"}
SEARCH = "POST /api/search/metadata"
every_fixture = pytest.mark.parametrize("path", FIXTURE_PATHS, ids=lambda path: path.stem)


def _answer_fields(api: ApiExcerpt) -> Iterator[tuple[str, str, AnswerField | None]]:
    """Yield the endpoint, path and entry of all answer fields read on this release.

    A parent that the contract does not list itself has no entry. Fields that an exception
    declares missing are left out.
    """
    for endpoint in ENDPOINTS:
        name = f"{endpoint.method} {endpoint.path}"
        listed = {e.path: e for e in fields_for(endpoint.answer, parse_version(api["version"]))}
        for step in dict.fromkeys(step for path in listed for step in field_steps(path)):
            if (name, step, MISSING) not in EXCEPTED:
                yield name, step, listed.get(step)


def _sent_fields(api: ApiExcerpt) -> Iterator[tuple[str, str, str]]:
    """Yield the endpoint, part and path of all request fields sent to this release."""
    for endpoint in ENDPOINTS:
        for part, entries in (("query", endpoint.query), ("body", endpoint.body)):
            paths = [entry.path for entry in fields_for(entries, parse_version(api["version"]))]
            for step in dict.fromkeys(step for path in paths for step in field_steps(path)):
                yield f"{endpoint.method} {endpoint.path}", part, step


def _fields(api: ApiExcerpt, endpoint: str, part: str) -> dict[str, ApiField]:
    fields: dict[str, ApiField] = api["endpoints"][endpoint][part]  # type: ignore[literal-required]
    return fields


def _assert_reported(
    path: Path, endpoint: str, part: str, field: str, what: str, change: Callable[[Any], None]
) -> None:
    """Apply `change` to the fields of one part and expect exactly one problem."""
    api = copy.deepcopy(load_fixture(path))
    change(_fields(api, endpoint, part))
    assert check_contract(api) == [Problem(api["version"], endpoint, field, what)]


def _remove(field: str) -> Callable[[dict[str, ApiField]], None]:
    def change(fields: dict[str, ApiField]) -> None:
        for path in [path for path in fields if field in field_steps(path)]:
            del fields[path]

    return change


def _set(field: str, key: str, value: object) -> Callable[[dict[str, Any]], None]:
    def change(fields: dict[str, Any]) -> None:
        assert fields[field][key] != value, f"{field} already has this {key}"
        fields[field][key] = value

    return change


def test_corpus_covers_the_first_four_releases() -> None:
    assert {path.stem for path in FIXTURE_PATHS} >= SEED_VERSIONS


@every_fixture
def test_contract_holds(path: Path) -> None:
    problems = check_contract(load_fixture(path))
    assert not problems, "\n".join(map(str, problems))


def test_every_exception_is_needed_by_a_release() -> None:
    found = {
        (problem.endpoint, problem.field, problem.what)
        for path in FIXTURE_PATHS
        for problem in check_contract(load_fixture(path), exceptions=False)
    }
    assert found == EXCEPTED


@every_fixture
def test_removed_endpoint_is_reported(path: Path) -> None:
    for name in load_fixture(path)["endpoints"]:
        api = load_fixture(path)
        del api["endpoints"][name]
        assert check_contract(api) == [Problem(api["version"], name, "", MISSING)]


@every_fixture
def test_removed_answer_field_is_reported(path: Path) -> None:
    for name, field, entry in _answer_fields(load_fixture(path)):
        if entry is None or not entry.missing_ok:
            _assert_reported(path, name, "answer", field, MISSING, _remove(field))


@every_fixture
def test_removed_request_field_is_reported(path: Path) -> None:
    for name, part, field in _sent_fields(load_fixture(path)):
        _assert_reported(path, name, part, field, MISSING, _remove(field))


@every_fixture
def test_answer_field_that_becomes_optional_is_reported(path: Path) -> None:
    for name, field, entry in _answer_fields(load_fixture(path)):
        tolerated = (entry is not None and entry.missing_ok) or (name, field, OPTIONAL) in EXCEPTED
        if not tolerated:
            _assert_reported(path, name, "answer", field, OPTIONAL, _set(field, "required", False))


@every_fixture
def test_answer_field_that_becomes_nullable_is_reported(path: Path) -> None:
    for name, field, entry in _answer_fields(load_fixture(path)):
        if entry is None or not entry.null_ok:
            _assert_reported(path, name, "answer", field, NULLABLE, _set(field, "null", True))


@every_fixture
def test_removed_compared_value_is_reported(path: Path) -> None:
    for name, field, entry in _answer_fields(load_fixture(path)):
        for value in entry.values if entry else ():

            def change(fields: dict[str, Any], field: str = field, value: str = value) -> None:
                fields[field]["values"].remove(value)

            _assert_reported(path, name, "answer", field, value_missing(value), change)


@every_fixture
def test_deprecated_field_is_reported(path: Path) -> None:
    api = load_fixture(path)
    used = [(name, "answer", field) for name, field, _ in _answer_fields(api)]
    for name, part, field in [*used, *_sent_fields(api)]:
        if field in _fields(api, name, part) and (name, field, DEPRECATED) not in EXCEPTED:
            _assert_reported(path, name, part, field, DEPRECATED, _set(field, "deprecated", True))


@every_fixture
def test_changed_type_is_reported(path: Path) -> None:
    api = load_fixture(path)
    entries = [(name, "answer", field) for name, field, entry in _answer_fields(api) if entry]
    entries += [
        (f"{endpoint.method} {endpoint.path}", part, entry.path)
        for endpoint in ENDPOINTS
        for part, sent in (("query", endpoint.query), ("body", endpoint.body))
        for entry in fields_for(sent, parse_version(api["version"]))
    ]
    for name, part, field in entries:
        if field in _fields(api, name, part):
            what = f"has the type number instead of {_fields(api, name, part)[field]['type']}"
            _assert_reported(path, name, part, field, what, _set(field, "type", "number"))


@every_fixture
def test_changed_endpoint_is_reported(path: Path) -> None:
    for name, endpoint in load_fixture(path)["endpoints"].items():
        for change, what in (
            (
                {"permission": "x.y"},
                f"needs the permission x.y instead of {endpoint['permission']}",
            ),
            ({"deprecated": True}, DEPRECATED),
            (
                {"no_content": not endpoint["no_content"]},
                "does not answer with HTTP 204"
                if endpoint["no_content"]
                else "answers with HTTP 204",
            ),
        ):
            api = load_fixture(path)
            api["endpoints"][name].update(change)  # type: ignore[typeddict-item]
            assert check_contract(api) == [Problem(api["version"], name, "", what)]


def test_null_and_required_request_fields_are_reported() -> None:
    newest = FIXTURE_PATHS[-1]
    field = "filter.trashedAt.eq"
    _assert_reported(newest, SEARCH, "body", field, NULL_REJECTED, _set(field, "null", False))
    _assert_reported(newest, SEARCH, "body", "page", NOT_SENT, _set("page", "required", True))


def test_message_names_the_release_and_the_field() -> None:
    api = load_fixture(FIXTURE_DIR / "4.0.1.json")
    del api["endpoints"][SEARCH]["answer"]["assets.items[].ownerId"]
    [problem] = check_contract(api)
    assert str(problem) == f"Immich 4.0.1: {SEARCH} assets.items[].ownerId is missing"


def test_flat_search_fields_are_deprecated_from_3_2() -> None:
    for path in FIXTURE_PATHS:
        flat = _fields(load_fixture(path), SEARCH, "body")["page"]
        assert flat["deprecated"] == (parse_version(path.stem) >= (3, 2, 0))


@every_fixture
def test_file_is_unedited_script_output(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    api = json.loads(text)
    assert api["digest"] == content_digest(api)
    assert path.stem == api["version"]
    assert text == serialize_excerpt(api) + "\n"


@every_fixture
def test_file_holds_only_fields_of_the_contract(path: Path) -> None:
    contract = {f"{entry.method} {entry.path}": entry for entry in ENDPOINTS}
    for name, api in load_fixture(path)["endpoints"].items():
        entry = contract[name]
        for part, listed in (
            (api["query"], entry.query),
            (api["body"], entry.body),
            (api["answer"], entry.answer),
        ):
            assert part.keys() <= {step for field in listed for step in field_steps(field.path)}


def test_folder_holds_only_corpus_files_and_a_readme() -> None:
    entries = list(FIXTURE_DIR.iterdir())
    assert all(entry.is_file() and not entry.is_symlink() for entry in entries)
    others = {e.name for e in entries if not re.fullmatch(r"[0-9]+(\.[0-9]+){2}\.json", e.name)}
    assert others == {"README.md"}


def test_tested_range_is_the_oldest_and_newest_file() -> None:
    versions = [parse_version(path.stem) for path in FIXTURE_PATHS]
    assert (min(versions), max(versions)) == (OLDEST_TESTED_VERSION, NEWEST_TESTED_VERSION)


def test_readme_records_the_source_of_every_file() -> None:
    readme = (FIXTURE_DIR / "README.md").read_text(encoding="utf-8")
    for path in FIXTURE_PATHS:
        row = rf"^\| `{re.escape(path.name)}` \| `v{re.escape(path.stem)}` \| `[0-9a-f]{{40}}` \|$"
        assert re.search(row, readme, re.MULTILINE), path.name
    assert "no text from Immich" in readme


def _ref(name: str) -> dict[str, Any]:
    return {"$ref": f"#/components/schemas/{name}"}


def _operation(answer: dict[str, Any], **extra: Any) -> dict[str, Any]:
    content = {"application/json": {"schema": answer}}
    return {
        "description": "Prose that must not be copied",
        "responses": {"200": {"content": content, "description": ""}},
        **extra,
    }


def _spec(nullable_name: dict[str, Any] | None = None, openapi: str = "3.0.0") -> dict[str, Any]:
    """Return a small made-up spec with two endpoints of the contract and one other."""
    user = {
        "type": "object",
        "description": "Prose that must not be copied",
        "properties": {
            "id": {"type": "string", "format": "uuid"},
            "name": nullable_name or {"type": "string", "nullable": True, "example": "Prose"},
            "email": {"type": "string", "deprecated": True},
            "unused": {"not": {}},
        },
        "required": ["id", "name"],
    }
    people = {
        "type": "object",
        "properties": {"people": {"type": "array", "items": _ref("Person")}},
        "required": ["people"],
    }
    person = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "name": {"type": "string"}},
    }
    page = {"in": "query", "name": "page", "required": False, "schema": {"type": "integer"}}
    other = {"in": "query", "name": "unused", "schema": {"type": "string"}}
    return {
        "openapi": openapi,
        "info": {"title": "Prose", "version": "9.8.7"},
        "servers": [{"url": "/api"}],
        "paths": {
            "/users/me": {"get": _operation(_ref("User"), **{"x-immich-permission": "user.read"})},
            "/people": {"get": _operation(_ref("People"), parameters=[page, other])},
            "/unused": {"get": {"responses": "not looked at"}},
        },
        "components": {"schemas": {"User": user, "People": people, "Person": person}},
    }


def _field(kind: str, **changes: Any) -> dict[str, Any]:
    return {"deprecated": False, "null": False, "required": True, "type": kind, **changes}


Change = Callable[[dict[str, Any]], object]


def _user(spec: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = spec["components"]["schemas"]["User"]
    return found


def _name(schema: dict[str, Any]) -> Change:
    return lambda spec: _user(spec)["properties"].update(name=schema)


def _get(path: str, **changes: Any) -> Change:
    return lambda spec: spec["paths"][path]["get"].update(changes)


class TestGenerator:
    """`scripts/immich_api_fixture.py`, which writes the files, on small made-up specs."""

    @staticmethod
    def _run(folder: Path, spec: object, *extra: str) -> int:
        source = folder / "spec.json"
        source.write_text(spec if isinstance(spec, str) else json.dumps(spec), encoding="utf-8")
        out = folder / "out"
        out.mkdir(exist_ok=True)
        return main([str(source), "--output-dir", str(out), *extra])

    def _generate(self, folder: Path, spec: object) -> dict[str, Any]:
        assert self._run(folder, spec, "--force") == 0
        text = (folder / "out" / "9.8.7.json").read_text(encoding="utf-8")
        assert "Prose" not in text
        assert "unused" not in text
        endpoints: dict[str, Any] = json.loads(text)["endpoints"]
        return endpoints

    def test_only_contract_fields_are_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def no_network(*_: object, **__: object) -> None:
            raise AssertionError("the script must not use the network")

        monkeypatch.setattr(socket, "socket", no_network)
        assert self._generate(tmp_path, _spec()) == {
            "GET /api/people": {
                "answer": {
                    "people": _field("array"),
                    "people[]": _field("object"),
                    "people[].id": _field("string", required=False),
                    "people[].name": _field("string", required=False),
                },
                "body": {},
                "deprecated": False,
                "no_content": False,
                "permission": None,
                "query": {"page": _field("integer", required=False)},
            },
            "GET /api/users/me": {
                "answer": {
                    "email": _field("string", required=False, deprecated=True),
                    "id": _field("string"),
                    "name": _field("string", null=True),
                },
                "body": {},
                "deprecated": False,
                "no_content": False,
                "permission": "user.read",
                "query": {},
            },
        }

    @pytest.mark.parametrize(
        ("openapi", "schema", "null"),
        [
            ("3.0.0", {"type": "string"}, False),
            ("3.0.3", {"type": "string", "nullable": True}, True),
            ("3.0.0", {"allOf": [_ref("Text")], "nullable": True}, True),
            ("3.0.0", {"$ref": "#/components/schemas/Text", "nullable": True}, True),
            ("3.1.0", {"type": "string"}, False),
            ("3.1.0", {"type": ["string", "null"]}, True),
            ("3.1.1", {"type": ["null", "string"]}, True),
            ("3.1.0", {"anyOf": [_ref("Text"), {"type": "null"}]}, True),
            ("3.1.0", {"oneOf": [{"type": "null"}, _ref("Text")]}, True),
            ("3.1.0", _ref("NullableText"), True),
        ],
    )
    def test_both_ways_to_declare_null(
        self, tmp_path: Path, openapi: str, schema: dict[str, Any], null: bool
    ) -> None:
        spec = _spec(schema, openapi)
        spec["components"]["schemas"]["Text"] = {"type": "string"}
        spec["components"]["schemas"]["NullableText"] = {"type": ["string", "null"]}
        answer = self._generate(tmp_path, spec)["GET /api/users/me"]["answer"]
        assert answer["name"] == _field("string", null=null)

    def test_values_and_deprecation_marks(self, tmp_path: Path) -> None:
        color = {"type": ["string", "null"], "enum": ["red", "blue", None]}
        spec = _spec({**_ref("Color"), "x-immich-state": "Deprecated"}, "3.1.0")
        spec["components"]["schemas"]["Color"] = color
        spec["paths"]["/people"]["get"]["deprecated"] = True
        spec["paths"]["/people"]["get"]["parameters"][0]["deprecated"] = True
        endpoints = self._generate(tmp_path, spec)
        assert endpoints["GET /api/users/me"]["answer"]["name"] == _field(
            "string", null=True, deprecated=True, values=["blue", "red"]
        )
        assert endpoints["GET /api/people"]["deprecated"] is True
        assert endpoints["GET /api/people"]["query"]["page"]["deprecated"] is True

    def test_request_body_and_empty_answer(self, tmp_path: Path) -> None:
        spec = _spec()
        date = {"type": "object", "properties": {"eq": {"type": "string", "nullable": True}}}
        tree = {"type": "object", "properties": {"trashedAt": date}}
        body = {"type": "object", "properties": {"filter": tree}, "required": ["filter"]}
        content = {"application/json": {"schema": body}}
        spec["paths"]["/search/metadata"] = {
            "post": {"requestBody": {"content": content}, "responses": {"204": {}}}
        }
        search = self._generate(tmp_path, spec)[SEARCH]
        assert search["body"] == {
            "filter": _field("object"),
            "filter.trashedAt": _field("object", required=False),
            "filter.trashedAt.eq": _field("string", required=False, null=True),
        }
        assert (search["answer"], search["no_content"]) == ({}, True)

    def test_existing_file_is_kept_unless_forced(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self._run(tmp_path, _spec()) == 0
        existing = tmp_path / "out" / "9.8.7.json"
        generated = existing.read_text(encoding="utf-8")
        existing.write_text("reviewed", encoding="utf-8")
        assert self._run(tmp_path, _spec()) == 1
        assert "--force" in capsys.readouterr().err
        assert existing.read_text(encoding="utf-8") == "reviewed"
        assert self._run(tmp_path, _spec(), "--force") == 0
        assert existing.read_text(encoding="utf-8") == generated

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            (lambda s: s["info"].update(version="4.0.0-rc.0"), "pre-release"),
            (lambda s: s["info"].update(version="../4.0.0"), "version"),
            (lambda s: s["info"].update(version="4.0.0\n"), "version"),
            (lambda s: s["info"].update(version=4), "version"),
            (lambda s: s.update(openapi="3.2.0"), "OpenAPI"),
            (lambda s: s.update(servers=[{"url": "/v2"}]), "servers"),
            (lambda s: s.update(paths=[]), "paths"),
            (lambda s: s.pop("info"), "info"),
            (lambda s: s["paths"].clear(), "no endpoint of the contract"),
            (lambda s: s["paths"]["/people"].update(parameters=[]), "parameters"),
            (_get("/users/me", callbacks={}), "callbacks"),
            (_get("/users/me", **{"x-immich-permission": "Any text"}), "permission"),
            (_get("/users/me", **{"x-immich-state": "Retired"}), "x-immich-state"),
            (_get("/users/me", deprecated="yes"), "deprecated"),
            (_get("/users/me", responses={}), "successful"),
            (_get("/users/me", responses={"200": {}, "201": {}}), "successful"),
            (_get("/users/me", responses={"200": {"content": {"text/plain": {}}}}), "JSON"),
            (_get("/users/me", requestBody={"required": True}), "request body"),
            (_get("/people", parameters={}), "parameters"),
            (_get("/people", parameters=[_ref("Page")]), "$ref"),
            (
                _get("/people", parameters=[{"in": "query", "name": "new", "required": True}]),
                "required query parameter",
            ),
            (
                _get(
                    "/people",
                    parameters=[{"in": "query", "name": "page", "schema": {"type": "integer"}}] * 2,
                ),
                "twice",
            ),
            (_name({"nullable": "yes", "type": "string"}), "nullable"),
            (_name({"type": ["string", "null"]}), "type"),
            (_name({"type": "text"}), "type"),
            (_name({}), "type"),
            (_name({"type": "string", "not": {}}), "not"),
            (_name({"type": "string", "enum": ["Any text"]}), "enum"),
            (_name({"type": "string", "enum": []}), "enum"),
            (_name({"type": "string", "enum": [None, 5]}), "enum"),
            (_name({"allOf": [_ref("Person"), _ref("People")]}), "allOf"),
            (_name({"anyOf": [{"type": "string"}, {"type": "integer"}]}), "anyOf"),
            (_name({"allOf": [_ref("Person")], "type": "object"}), "allOf"),
            (_name(_ref("Absent")), "Absent"),
            (_name({"$ref": "https://immich.example.invalid/x"}), "$ref"),
            (lambda s: s["components"]["schemas"].update(User=_ref("User")), "refers to itself"),
            (lambda s: _user(s).update(required="id"), "required"),
            (lambda s: _user(s).update(properties=[]), "properties"),
            (lambda s: _user(s).update(nullable=True), "null"),
            (
                lambda s: s["components"]["schemas"]["People"]["properties"]["people"].pop("items"),
                "items",
            ),
        ],
    )
    def test_unknown_construct_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], change: Change, reason: str
    ) -> None:
        spec = _spec()
        change(spec)
        self._assert_refused(tmp_path, capsys, json.dumps(spec), reason)

    @pytest.mark.parametrize(
        ("schema", "reason"),
        [
            ({"type": "string", "nullable": True}, "nullable"),
            ({"type": ["string", "integer"]}, "type"),
            ({"type": ["null"]}, "type"),
            ({"type": "null"}, "type"),
            ({"type": ["string", ["null"]]}, "type"),
            ({"anyOf": [{"type": "null"}]}, "anyOf"),
            ({"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]}, "anyOf"),
        ],
    )
    def test_unknown_null_construct_of_openapi_3_1_is_refused(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        schema: dict[str, Any],
        reason: str,
    ) -> None:
        self._assert_refused(tmp_path, capsys, json.dumps(_spec(schema, "3.1.0")), reason)

    def test_required_body_field_outside_the_contract_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        spec = _spec()
        body = {"type": "object", "properties": {"size": {"type": "integer"}}, "required": ["new"]}
        content = {"application/json": {"schema": body}}
        spec["paths"]["/search/metadata"] = {
            "post": _operation({"type": "object"}, requestBody={"content": content})
        }
        self._assert_refused(tmp_path, capsys, json.dumps(spec), "required body field")

    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            ("[]", "JSON object"),
            ("not JSON", "not valid JSON"),
            ("[" * 200_000, "not valid JSON"),
            ('{"openapi": "3.0.0", "openapi": "3.1.0"}', "duplicate key"),
        ],
    )
    def test_malformed_text_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, reason: str
    ) -> None:
        self._assert_refused(tmp_path, capsys, text, reason)

    def test_missing_source_fails_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main([str(tmp_path / "absent.json"), "--output-dir", str(tmp_path)]) == 1
        assert capsys.readouterr().err.startswith("ERROR: ")

    def _assert_refused(
        self, folder: Path, capsys: pytest.CaptureFixture[str], text: str, reason: str
    ) -> None:
        assert self._run(folder, text) == 1
        stdout, stderr = capsys.readouterr()
        assert stdout == ""
        assert stderr.startswith("ERROR: ")
        assert reason in stderr
        assert list((folder / "out").iterdir()) == []
