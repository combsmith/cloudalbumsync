"""Agent instruction pointer compliance guard."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_LINK = re.compile(r"\]\((docs/[^)#?\s]+\.md)(?:[?#][^)\s]*)?\)")


def test_claude_md_is_exact_pointer() -> None:
    assert (REPO_ROOT / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"


def test_gemini_md_is_exact_pointer() -> None:
    assert (REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"


def test_copilot_instructions_is_short_agents_pointer() -> None:
    text = (REPO_ROOT / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
    assert len(text.encode("utf-8")) < 2048
    assert "(../AGENTS.md)" in text
    assert "Do not add rules to this file." in text


def test_agents_md_size_headings_and_doc_links() -> None:
    agents = REPO_ROOT / "AGENTS.md"
    assert agents.stat().st_size < 16 * 1024
    text = agents.read_text(encoding="utf-8")
    assert "## Local Development Commands" in text
    assert "## Required Environment Variables" in text
    targets = set(DOC_LINK.findall(text))
    assert "docs/developer-quick-reference.md" in targets
    assert "docs/claude-code-settings.md" in targets
    for target in sorted(targets):
        assert (REPO_ROOT / target).is_file(), f"Broken AGENTS.md link: {target}"
