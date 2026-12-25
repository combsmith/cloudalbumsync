"""Every `cas` command shown in the README and the onboarding skill must parse."""

from __future__ import annotations

import itertools
import re
import shlex
from pathlib import Path

import pytest

from cloudalbumsync.cli import _build_parser

ROOT = Path(__file__).resolve().parent.parent
DOCS = ("README.md", "skill/SKILL.md")
_FENCE_RE = re.compile(r"^[ \t]*```[^\n]*\n(.*?)^[ \t]*```[ \t]*$", re.MULTILINE | re.DOTALL)
_INLINE_RE = re.compile(r"`([^`\n]+)`")
_GROUP_RE = re.compile(r"\[([^\[\]]*)\]|\{([^{}]*)\}")


def expand(command: str) -> list[str]:
    """Expand usage notation: `[a | b]` is optional, `{a,b}` needs one of the choices."""
    match = _GROUP_RE.search(command)
    if match is None:
        return [command]
    optional, required = match.groups()
    choices = ["", *optional.split("|")] if required is None else required.split(",")
    head, tail = command[: match.start()], command[match.end() :]
    return list(itertools.chain.from_iterable(expand(f"{head}{c}{tail}") for c in choices))


def cas_commands(markdown: str) -> list[list[str]]:
    """Return the arguments of each `cas` command in fenced blocks and inline code."""
    snippets = [line for block in _FENCE_RE.findall(markdown) for line in block.splitlines()]
    snippets += _INLINE_RE.findall(_FENCE_RE.sub("", markdown))
    commands: list[list[str]] = []
    for snippet in snippets:
        # A table cell writes `|` as `\|`.
        for part in re.split(r"&&|;", snippet.replace("\\|", "|")):
            if re.match(r"cas\s+\S", part.strip()):
                commands += [shlex.split(c, comments=True)[1:] for c in expand(part.strip())]
    return commands


def parser_accepts(argv: list[str]) -> bool:
    try:
        _build_parser().parse_args(argv)
    except SystemExit:
        return False
    return True


@pytest.mark.parametrize("doc", DOCS)
def test_documented_commands_are_accepted(doc: str, capsys: pytest.CaptureFixture[str]) -> None:
    commands = cas_commands((ROOT / doc).read_text(encoding="utf-8"))
    for expected in (["setup"], ["init"], ["doctor", "--redact"], ["sync", "--dry-run"]):
        assert expected in commands, f"{doc} does not show: cas {' '.join(expected)}"
    rejected = [" ".join(argv) for argv in commands if not parser_accepts(argv)]
    assert rejected == [], f"{doc}: {rejected}\n{capsys.readouterr().err}"


def test_extraction_covers_fences_tables_and_usage_notation() -> None:
    text = (
        "Run `cas init && chmod 600 x`, not `cas` or `castle up`.\n\n"
        "   ```bash\n   cas sync --dry-run  # plan only\n   ```\n\n"
        "| `cas status [--json \\| --html PATH]` | `cas launchd {render,install}` |\n"
    )
    assert cas_commands(text) == [
        ["sync", "--dry-run"],
        ["init"],
        ["status"],
        ["status", "--json"],
        ["status", "--html", "PATH"],
        ["launchd", "render"],
        ["launchd", "install"],
    ]


def test_parser_check_rejects_unknown_commands() -> None:
    assert not parser_accepts(["launchd", "start"])
    assert not parser_accepts(["setup", "--api-key", "x"])


@pytest.mark.parametrize("doc", DOCS)
def test_docs_lead_with_setup_and_explain_drift(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    assert text.index("cas setup") < text.index("cas init")
    drift = text[text.index("drift") :]
    assert "cas launchd install" in drift
    assert "Full Disk Access" in text and "Automation" in text
