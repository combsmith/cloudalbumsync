"""OpenSSF Scorecard Security-Policy inheritance compliance test."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_no_local_security_md_shadows_org_policy() -> None:
    assert not (ROOT / "SECURITY.md").exists()
    assert not (ROOT / ".github" / "SECURITY.md").exists()
    assert not (ROOT / "docs" / "SECURITY.md").exists()


def test_readme_links_to_org_security_policy() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "[Security Policy](https://github.com/combsmith/.github/blob/main/SECURITY.md)" in readme
    assert "(SECURITY.md)" not in readme
