"""Guards for OpenSSF Scorecard Pinned-Dependencies compliance."""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml
from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
REQUIREMENTS_DIR = ROOT / "requirements"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
LOCK_EXTRAS = {
    "ci.txt": ["mcp", "test", "keyring", "build"],
    "copilot.txt": ["all"],
    "build.txt": ["build"],
}
_FLAG = re.compile(r"^(--?\w+)+$")
_PYTHON = re.compile(r"^python(\d+(\.\d+)?)?$")
_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _pip_args(tokens: list[str]) -> list[str]:
    while tokens and tokens[0] in ("if", "elif", "then", "do", "!"):
        tokens = tokens[1:]
    if not tokens:
        return []
    exe = tokens[0].rsplit("/", 1)[-1]
    if exe in ("pip", "pip3"):
        rest = tokens[1:]
    elif _PYTHON.match(exe):
        for idx in range(1, len(tokens) - 1):
            if tokens[idx] == "-m" and tokens[idx + 1] == "pip":
                rest = tokens[idx + 2 :]
                break
        else:
            return []
    else:
        return []
    lowered = [r.lower() for r in rest]
    if "install" not in lowered:
        return []
    return rest[lowered.index("install") + 1 :] or ["<bare>"]


def is_unpinned_pip_install(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    args = _pip_args(tokens)
    if not args:
        return False
    if args == ["<bare>"]:
        return True
    no_deps = editable = require_hashes = wheel = additional = False
    for arg in args:
        if arg.lower() == "--no-deps":
            no_deps = True
        elif arg in ("-e", "--editable"):
            editable = True
        elif arg.lower() == "--require-hashes":
            require_hashes = True
            break
        elif _FLAG.match(arg):
            continue
        elif arg.endswith(".whl"):
            wheel = True
        elif not editable:
            additional = True
    if editable:
        return not no_deps
    if require_hashes:
        return False
    if additional:
        return True
    return not wheel


def _run_blocks(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "run" and isinstance(value, str):
                yield value
            else:
                yield from _run_blocks(value)
    elif isinstance(node, list):
        for item in node:
            yield from _run_blocks(item)


def _split_commands(script: str) -> Iterator[str]:
    joined = re.sub(r"\\\n", " ", script)
    for line in joined.splitlines():
        for part in re.split(r"&&|\|\||;|\|", line):
            part = part.strip()
            if part and not part.startswith("#"):
                yield part


def _lock_entries(path: Path) -> list[str]:
    text = re.sub(r"\\\n", " ", path.read_text(encoding="utf-8"))
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "-"))
    ]


def test_every_workflow_pip_install_is_pinned() -> None:
    found = 0
    unpinned: list[str] = []
    for path in sorted(WORKFLOWS_DIR.glob("*.y*ml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for block in _run_blocks(data):
            for cmd in _split_commands(block):
                try:
                    toks = shlex.split(cmd)
                except ValueError:
                    toks = cmd.split()
                if _pip_args(toks):
                    found += 1
                    if is_unpinned_pip_install(cmd):
                        unpinned.append(f"{path.name}: {cmd}")
    assert found > 0
    assert unpinned == []


def test_all_lock_entries_are_exact_and_hashed() -> None:
    locks = [
        *(REQUIREMENTS_DIR / name for name in LOCK_EXTRAS),
        ROOT / "scripts" / "pip-audit-requirements.txt",
    ]
    for lock in locks:
        entries = _lock_entries(lock)
        assert entries, f"{lock} is empty"
        for entry in entries:
            assert re.match(r"^[A-Za-z0-9._-]+(\[[^\]]*\])?==\S+", entry), entry
            assert "--hash=sha256:" in entry, entry


def test_locks_cover_pyproject_dependencies() -> None:
    optional = PYPROJECT["project"]["optional-dependencies"]
    requires = PYPROJECT["build-system"]["requires"]
    for lock, extras in LOCK_EXTRAS.items():
        locked_versions: dict[str, Version] = {}
        for entry in _lock_entries(REQUIREMENTS_DIR / lock):
            match = re.match(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;\\]+)", entry)
            assert match is not None, entry
            locked_versions[_normalize(match.group(1))] = Version(match.group(2))
        declared = (
            list(requires)
            if lock == "build.txt"
            else [*PYPROJECT["project"]["dependencies"], *requires]
        )
        for extra in extras:
            declared.extend(optional[extra])
        for spec in declared:
            req = Requirement(spec)
            key = _normalize(req.name)
            assert key in locked_versions, f"{lock} missing {spec}"
            assert locked_versions[key] in req.specifier, (
                f"{lock} pins {key}=={locked_versions[key]}, violating {spec}"
            )
