"""Inline SonarCloud suppression marker policy guard."""

from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCANNED_DIRS = ("src", "tests", "scripts")
KEYWORD = "NO" + "SONAR"
VALID_MARKER = re.compile(r"^#[ \t]*" + KEYWORD + r"\((?P<keys>[^)]*)\)(?P<reason>.*)$")
BARE_RULE_ID = re.compile(r"^[A-Za-z0-9]+$")


def marker_violations(source: str, path: str = "<memory>") -> list[str]:
    violations: list[str] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type != tokenize.COMMENT or KEYWORD not in tok.string:
            continue
        where = f"{path}:{tok.start[0]}"
        match = VALID_MARKER.match(tok.string)
        if match is None:
            violations.append(f"{where}: invalid marker syntax")
            continue
        keys = [k.strip() for k in match.group("keys").split(",")]
        if not keys or any(not BARE_RULE_ID.match(k) for k in keys):
            violations.append(f"{where}: rule keys must be bare IDs")
        elif not match.group("reason")[:1].isspace() or not re.search(r"\w", match.group("reason")):
            violations.append(f"{where}: marker requires a reason")
    return violations


def test_repository_markers_valid() -> None:
    violations: list[str] = []
    for directory in SCANNED_DIRS:
        for path in sorted((REPO_ROOT / directory).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            violations.extend(marker_violations(path.read_text(encoding="utf-8"), rel))
    assert violations == []


def test_checker_rejects_bare_marker() -> None:
    assert marker_violations(f"x = 1  # {KEYWORD}\n")
    assert marker_violations(f"x = 1  # {KEYWORD}(S1234) validated\n") == []
