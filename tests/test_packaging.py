"""Packaging metadata, trademark/OBA README checks, publish workflow, and wheel contents test."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = ROOT / "pyproject.toml"
README_PATH = ROOT / "README.md"
PUBLISH_WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"


def test_pyproject_metadata_and_mcp_security_floor() -> None:
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    project = data["project"]
    assert project["name"] == "cloudalbumsync"
    assert project["license"] == "MIT"
    assert "License :: OSI Approved :: MIT License" not in project.get("classifiers", [])
    assert project["authors"][0]["name"] == "Don Petry"
    assert project["urls"]["Homepage"] == "https://cloudalbumsync.combsmith.com"
    assert "osxphotos" not in " ".join(project["dependencies"])
    assert "mcp>=1.23.0,<2" in project["optional-dependencies"]["mcp"]


def test_readme_apple_trademark_and_clean_commercial_notice() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    assert "# CloudAlbumSync — macOS Photos Library to NAS & Immich Sync" in readme
    assert "not affiliated with, endorsed by, or sponsored by Apple Inc." in readme
    assert "trademarks or service marks of Apple Inc." in readme
    for forbidden in ("Architecture Advisory", "Security audit", "$250/hour", "$250"):
        assert forbidden not in readme


def test_publish_workflow_sha_pinned_and_oidc_isolated() -> None:
    text = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["permissions"].get("id-token") is None
    jobs = data["jobs"]
    for job_id, job in jobs.items():
        perms = job.get("permissions") or {}
        if job_id == "publish":
            assert perms.get("id-token") == "write"
        else:
            assert perms.get("id-token") is None, f"{job_id} must not receive id-token"
    assert "RELEASE_TAG" in text
    assert "python -m build --no-isolation" in text
    assert "url: https://pypi.org/p/cloudalbumsync" in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("uses:"):
            ref = stripped.split("@", 1)[1].split()[0]
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"Action not SHA-pinned: {line}"


def test_built_wheel_includes_templates_and_py_typed(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    wheels = list(tmp_path.glob("cloudalbumsync-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
    for expected in (
        "cloudalbumsync/py.typed",
        "cloudalbumsync/templates/AlbumRemoveHelper.swift",
        "cloudalbumsync/templates/NetworkCostHelper.swift",
        "cloudalbumsync/templates/dashboard.html",
        "cloudalbumsync/templates/swiftbar.15m.sh",
    ):
        assert expected in names, f"Missing from wheel: {expected}"
    assert not [name for name in names if "photokit_bench" in name]


def test_pypi_onboard_helpers() -> None:
    from scripts.pypi_onboard import (
        _project_version_from_text,
        get_package_version,
        should_release_version,
    )

    expected_version = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert get_package_version() == expected_version
    assert (
        _project_version_from_text('[tool.x]\nversion="9.9"\n[project]\nversion = "0.1.0"\n')
        == "0.1.0"
    )
    assert should_release_version("0.2.0", ["v0.1.0"]) is True
    assert should_release_version("0.1.0", ["v0.1.0"]) is False
