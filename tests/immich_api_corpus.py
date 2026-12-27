"""Importable helpers that load the Immich API files and compare one with the contract."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from cloudalbumsync.immich_contract import (
    ENDPOINTS,
    SPEC_EXCEPTIONS,
    AnswerField,
    Endpoint,
    SentField,
    Version,
    fields_for,
)
from scripts.immich_api_fixture import (
    FIXTURE_DIR,
    ApiEndpoint,
    ApiExcerpt,
    ApiField,
    field_steps,
    parse_fixture,
)


def parse_version(text: str) -> Version:
    major, minor, patch = map(int, text.split("."))
    return major, minor, patch


# A stem that is no version sorts first, so that the folder test can report it by name.
FIXTURE_PATHS = sorted(
    FIXTURE_DIR.glob("*.json"),
    key=lambda path: [int(n) for n in path.stem.split(".") if n.isdigit()],
)


def load_fixture(path: Path) -> ApiExcerpt:
    return parse_fixture(path.read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Problem:
    """One difference between the contract and a release; `field` is empty for the endpoint."""

    release: str
    endpoint: str
    field: str
    what: str

    def __str__(self) -> str:
        subject = f"{self.endpoint} {self.field}".rstrip()
        return f"Immich {self.release}: {subject} {self.what}"


MISSING = "is missing"
OPTIONAL = "may be missing"
NULLABLE = "may be null"
DEPRECATED = "is deprecated"
NULL_REJECTED = "must not be null, but cas sends null"
NOT_SENT = "is required, but cas does not send it"
_EXCEPTION_WHAT = {"missing": MISSING, "optional": OPTIONAL, "deprecated": DEPRECATED}
EXCEPTED = {
    (f"{entry.method} {entry.path}", entry.field, _EXCEPTION_WHAT[entry.allows])
    for entry in SPEC_EXCEPTIONS
}


def value_missing(value: str) -> str:
    return f"does not have the value {value}"


Found = Iterator[tuple[str, str]]  # field and what is wrong with it


def _check_answer_field(entry: AnswerField | None, field: ApiField) -> Iterator[str]:
    """Check one field; `entry` is None for a parent that only its children name."""
    if entry is not None and field["type"] != entry.type:
        yield f"has the type {field['type']} instead of {entry.type}"
    if not field["required"] and not (entry and entry.missing_ok):
        yield OPTIONAL
    if field["null"] and not (entry and entry.null_ok):
        yield NULLABLE
    if field["deprecated"]:
        yield DEPRECATED
    for value in entry.values if entry else ():
        if value not in field.get("values", ()):
            yield value_missing(value)


def _check_answer(entries: tuple[AnswerField, ...], fields: dict[str, ApiField]) -> Found:
    """Check each field and its parents once. Below a missing parent nothing else is reported."""
    listed = {entry.path: entry for entry in entries}
    checked: set[str] = set()
    for path in listed:
        for step in field_steps(path):
            entry, field = listed.get(step), fields.get(step)
            if step not in checked:
                checked.add(step)
                if field is not None:
                    yield from ((step, what) for what in _check_answer_field(entry, field))
                elif not (entry and entry.missing_ok):
                    yield step, MISSING
            if field is None:
                break


def _check_sent_field(entry: SentField | None, field: ApiField) -> Iterator[str]:
    if entry is not None and field["type"] != entry.type:
        yield f"has the type {field['type']} instead of {entry.type}"
    if entry is not None and entry.sends_null and not field["null"]:
        yield NULL_REJECTED
    if field["deprecated"]:
        yield DEPRECATED


def _check_sent(entries: tuple[SentField, ...], fields: dict[str, ApiField]) -> Found:
    listed = {entry.path: entry for entry in entries}
    checked: set[str] = set()
    for path in listed:
        for step in field_steps(path):
            field = fields.get(step)
            if step not in checked:
                checked.add(step)
                if field is None:
                    yield step, MISSING
                else:
                    yield from ((step, w) for w in _check_sent_field(listed.get(step), field))
            if field is None:
                break
    for path, field in fields.items():
        parents = field_steps(path)[:-1]
        if field["required"] and path not in checked and checked.issuperset(parents):
            yield path, NOT_SENT


def _check_endpoint(entry: Endpoint, api: ApiEndpoint, version: Version) -> Found:
    if api["permission"] != entry.permission:
        yield "", f"needs the permission {api['permission']} instead of {entry.permission}"
    if api["no_content"] != entry.no_content:
        yield "", f"{'does not answer' if entry.no_content else 'answers'} with HTTP 204"
    if api["deprecated"]:
        yield "", DEPRECATED
    yield from _check_sent(fields_for(entry.query, version), api["query"])
    yield from _check_sent(fields_for(entry.body, version), api["body"])
    yield from _check_answer(fields_for(entry.answer, version), api["answer"])


def check_contract(api: ApiExcerpt, *, exceptions: bool = True) -> list[Problem]:
    """Return every way in which this release does not offer what the contract needs."""
    problems: list[Problem] = []
    for entry in ENDPOINTS:
        name = f"{entry.method} {entry.path}"
        found: Found = iter([("", MISSING)])
        if name in api["endpoints"]:
            found = _check_endpoint(entry, api["endpoints"][name], parse_version(api["version"]))
        problems += [Problem(api["version"], name, field, what) for field, what in found]
    if not exceptions:
        return problems
    return [p for p in problems if (p.endpoint, p.field, p.what) not in EXCEPTED]
