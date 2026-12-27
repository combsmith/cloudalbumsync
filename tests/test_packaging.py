"""Packaging metadata, trademark/OBA README checks, publish workflow, and wheel contents test."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT_PATH = ROOT / "pyproject.toml"
README_PATH = ROOT / "README.md"
PUBLISH_WORKFLOW = ROOT / ".github" / "workflows" / "publish.yml"
TAP_CREDENTIAL = "HOMEBREW_TAP_GITHUB_TOKEN"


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


def _publish_jobs() -> dict[str, Any]:
    data = yaml.safe_load(PUBLISH_WORKFLOW.read_text(encoding="utf-8"))
    assert data["permissions"] == {}
    jobs = data["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def test_every_publish_job_declares_its_permissions() -> None:
    for job_id, job in _publish_jobs().items():
        assert job.get("permissions"), f"{job_id} must declare permissions"


def test_tap_job_runs_after_publish_and_cannot_block_the_release() -> None:
    jobs = _publish_jobs()
    job = jobs["homebrew-tap"]
    assert set(job["needs"]) == {"build", "publish"}
    assert "needs.publish.result == 'success'" in job["if"]
    assert "github.event_name == 'workflow_dispatch' && inputs.dry_run" in job["if"]
    assert job["runs-on"] == "macos-latest"
    assert job["timeout-minutes"] > 0
    assert "environment" not in job
    for other in jobs.values():
        assert "homebrew-tap" not in other.get("needs", [])


def test_tap_job_is_hardened() -> None:
    job = _publish_jobs()["homebrew-tap"]
    assert job["permissions"] == {"contents": "read"}
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", step["uses"])
        assert "${{" not in step.get("run", "")
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False


def test_tap_credential_reaches_only_the_pull_request_step() -> None:
    jobs = _publish_jobs()
    steps = jobs["homebrew-tap"]["steps"]
    gate, pull_request = steps[0], steps[-1]
    # The first step learns only whether the credential exists, never its value.
    assert gate["env"]["TAP_CREDENTIAL_SET"] == f"${{{{ secrets.{TAP_CREDENTIAL} != '' }}}}"
    assert pull_request["env"] == {"GH_TOKEN": f"${{{{ secrets.{TAP_CREDENTIAL} }}}}"}
    assert "open-pr" in pull_request["run"]
    assert str(jobs).count(f"secrets.{TAP_CREDENTIAL}") == 2
    assert str(jobs).count("secrets.") == 2


def _run_tap_gate(tmp_path: Path, *, dry_run: str, credential_set: str) -> tuple[str, str]:
    gate = _publish_jobs()["homebrew-tap"]["steps"][0]
    output = tmp_path / "output"
    output.touch()
    proc = subprocess.run(
        ["bash", "-e", "-c", gate["run"]],
        env={
            "DRY_RUN": dry_run,
            "TAP_CREDENTIAL_SET": credential_set,
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return output.read_text(encoding="utf-8").strip(), proc.stdout


def test_tap_job_skips_with_a_notice_without_the_credential(tmp_path: Path) -> None:
    output, stdout = _run_tap_gate(tmp_path, dry_run="false", credential_set="false")
    assert output == "proceed=false"
    assert "::notice" in stdout
    assert TAP_CREDENTIAL in stdout
    for step in _publish_jobs()["homebrew-tap"]["steps"][1:]:
        assert "steps.gate.outputs.proceed == 'true'" in step["if"], step["name"]


def test_tap_job_proceeds_with_the_credential_or_a_dry_run(tmp_path: Path) -> None:
    for dry_run, credential_set in (("false", "true"), ("true", "false")):
        case = tmp_path / dry_run
        case.mkdir()
        output, _ = _run_tap_gate(case, dry_run=dry_run, credential_set=credential_set)
        assert output == "proceed=true"


def test_tap_job_audits_before_the_pull_request_and_dry_run_opens_none() -> None:
    steps = _publish_jobs()["homebrew-tap"]["steps"]
    script = "\n".join(step.get("run", "") for step in steps)
    order = [
        script.index(command)
        for command in (
            "--source local",
            "brew update-python-resources",
            '--source "${FINAL_SOURCE}"',
            "brew audit --strict",
            "diff -u",
            "open-pr",
        )
    ]
    assert order == sorted(order)
    assert "env.DRY_RUN != 'true'" in steps[-1]["if"]
    sources = [
        step["env"]["FINAL_SOURCE"] for step in steps if "FINAL_SOURCE" in step.get("env", {})
    ]
    assert sources == ["${{ env.DRY_RUN == 'true' && 'computed' || 'pypi' }}"]


def test_developer_reference_describes_the_tap_release() -> None:
    text = (ROOT / "docs" / "developer-quick-reference.md").read_text(encoding="utf-8")
    for expected in (
        TAP_CREDENTIAL,
        "combsmith/homebrew-tap",
        "Contents: read and write",
        "Pull requests: read and write",
        "brew update-python-resources",
        "brew install combsmith/tap/cloudalbumsync",
        "Re-run failed jobs",
    ):
        assert expected in text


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
        "cloudalbumsync/templates/MenuBarApp.swift",
        "cloudalbumsync/templates/NetworkCostHelper.swift",
        "cloudalbumsync/templates/dashboard.html",
        "cloudalbumsync/templates/swiftbar.15m.sh",
        "cloudalbumsync/templates/xmp_sidecar_no_persons.mako",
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
