"""Homebrew formula pins and caveats, its CI workflow, and the README install notes."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.version import Version

from cloudalbumsync.cli import main

ROOT = Path(__file__).resolve().parent.parent
FORMULA = (ROOT / "packaging" / "homebrew" / "cloudalbumsync.rb").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "homebrew.yml"
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
REMAINING_FOLDERS = (
    "~/.config/cloudalbumsync",
    "~/Library/Application Support/CloudAlbumSync",
    "~/Library/Caches/CloudAlbumSync/spool",
)
_SDIST = re.compile(
    r'^\s+url "https://files\.pythonhosted\.org/packages/[0-9a-f/]+/'
    r'(?P<name>[A-Za-z0-9_.]+)-(?P<version>[0-9][^/"]*)\.tar\.gz"\n'
    r'\s+sha256 "[0-9a-f]{64}"$',
    re.MULTILINE,
)


def _sdists() -> dict[str, Version]:
    return {
        m["name"].lower().replace("_", "-"): Version(m["version"]) for m in _SDIST.finditer(FORMULA)
    }


def _caveats() -> str:
    match = re.search(r"def caveats\n(.*?)\n  end\n", FORMULA, re.DOTALL)
    assert match is not None
    return match.group(1)


def _workflow() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _job_script() -> str:
    steps = _workflow()["jobs"]["homebrew-formula"]["steps"]
    return "\n".join(step["run"] for step in steps if "run" in step)


def _assert_uninstall_notes(text: str) -> None:
    assert text.index("cas launchd uninstall") < text.index("brew uninstall cloudalbumsync")
    for folder in REMAINING_FOLDERS:
        assert folder in text


def test_formula_pins_source_and_every_resource() -> None:
    sdists = _sdists()
    resources = re.findall(r'^  resource "([^"]+)" do$', FORMULA, re.MULTILINE)
    assert set(sdists) == {"cloudalbumsync", *resources}
    assert len(re.findall(r"^\s+url ", FORMULA, re.MULTILINE)) == len(resources) + 1
    assert "virtualenv_install_with_resources" in FORMULA
    assert "depends_on :macos" in FORMULA


def test_formula_resources_cover_runtime_dependencies_only() -> None:
    sdists = _sdists()
    for spec in PROJECT["dependencies"]:
        requirement = Requirement(spec)
        assert sdists[requirement.name] in requirement.specifier
    assert not {"osxphotos", "mcp", "keyring"} & set(sdists)


def test_formula_python_is_a_supported_version() -> None:
    match = re.search(r'depends_on "python@(3\.\d+)"', FORMULA)
    assert match is not None
    assert f"Programming Language :: Python :: {match.group(1)}" in PROJECT["classifiers"]


def test_formula_test_block_matches_sandbox_status(capsys: pytest.CaptureFixture[str]) -> None:
    match = re.search(
        r'assert_match "([^"]+)", shell_output\("#\{bin\}/cas status --sandbox"\)', FORMULA
    )
    assert match is not None
    assert main(["status", "--sandbox"]) == 0
    assert match.group(1) in capsys.readouterr().out


def test_formula_caveats() -> None:
    caveats = _caveats()
    for expected in (
        "pipx install osxphotos",
        "cas setup",
        "Grant access again",
        "cas launchd install",
        'pipx install "cloudalbumsync[mcp]"',
    ):
        assert expected in caveats
    _assert_uninstall_notes(caveats)


def test_homebrew_workflow_is_hardened_and_path_filtered() -> None:
    data = _workflow()
    assert data["permissions"] == {}
    triggers = data.get("on") or data[True]
    for event in ("push", "pull_request"):
        assert {
            "packaging/homebrew/**",
            "pyproject.toml",
            "src/cloudalbumsync/launchd.py",
        } <= set(triggers[event]["paths"])
    job = data["jobs"]["homebrew-formula"]
    assert job["runs-on"] == "macos-latest"
    assert job["permissions"] == {"contents": "read"}
    assert job["timeout-minutes"] > 0
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", step["uses"])
    assert job["steps"][0]["with"]["persist-credentials"] is False
    assert "${{" not in _job_script()
    required = json.dumps(json.loads((ROOT / ".github" / "required-checks.json").read_text()))
    assert job["name"] not in required


def test_homebrew_workflow_audits_committed_formula_before_patching_it() -> None:
    script = _job_script()
    order = [
        script.index(command)
        for command in (
            "brew tap-new --no-git",
            "brew audit --strict",
            "sed ",
            "brew install --build-from-source",
            "brew test",
            "launchd render",
        )
    ]
    assert order == sorted(order)


def test_readme_describes_both_install_methods_without_unpublished_tap() -> None:
    assert 'pipx install "cloudalbumsync[mcp]"' in README
    assert 'uv tool install "cloudalbumsync[mcp]"' in README
    assert "fewer re-grants" in README
    assert re.search(r"\bbrew install\b", README) is None
    _assert_uninstall_notes(README)
