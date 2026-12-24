"""Hermetic public-safety scan ensuring no private home paths or RFC1918/Tailscale IPs ship."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRIVATE_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"
)
SCAN_SUFFIXES = frozenset(
    {
        ".py",
        ".md",
        ".yaml",
        ".yml",
        ".toml",
        ".sh",
        ".swift",
        ".html",
        ".properties",
        ".txt",
        ".in",
        ".json",
        ".example",
    }
)


def test_no_private_paths_or_lan_ips_in_repo() -> None:
    hits: list[str] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or path.suffix not in SCAN_SUFFIXES:
            continue
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith((".venv/", ".git/", "dist/", "build/", "tests/test_sanitizers.py")):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in PRIVATE_PATH_RE.findall(text):
            if m.endswith(("<USER>",)):
                continue
            hits.append(f"{rel}: private path {m}")
        for m in PRIVATE_IP_RE.findall(text):
            hits.append(f"{rel}: private IP {m}")
    assert hits == [], "\n".join(hits)
