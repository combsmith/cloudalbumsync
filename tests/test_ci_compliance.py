"""CombSmith CI, secret-scan, workflow stub, and SonarCloud compliance guards."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
SONAR_WORKFLOW = ROOT / ".github" / "workflows" / "sonarcloud.yml"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"
DEV_LEAD_WORKFLOW = ROOT / ".github" / "workflows" / "dev-lead.yml"
FEATURE_IDEATION = ROOT / ".github" / "workflows" / "feature-ideation.yml"
DEV_LEAD_CHANNEL = re.compile(r"^dev-lead/(v\d+-)?(stable|next|ring\d+)$")


def test_ci_preserves_required_jobs_and_secret_scan() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "name: CI" in text
    assert "permissions: {}" in text
    for job_id in ("build-and-test", "secret-scan", "coverage"):
        assert re.search(rf"(?m)^  {job_id}:$", text)
    for display in ("build-and-test", r"Secret scan \(gitleaks\)", "coverage"):
        assert re.search(rf"(?m)^    name: {display}$", text)
    assert "gitleaks detect" in text
    assert "--proto '=https'" in text
    assert "--proto-redir '=https'" in text
    assert "sha256sum -c" in text
    assert "macos-smoke:" in text


def test_sonarcloud_generates_coverage_and_excludes_templates_from_cov() -> None:
    wf = SONAR_WORKFLOW.read_text(encoding="utf-8")
    assert "--cov=cloudalbumsync --cov-report=xml" in wf
    props = (ROOT / "sonar-project.properties").read_text(encoding="utf-8")
    assert "sonar.python.coverage.reportPaths=coverage.xml" in props
    assert "sonar.coverage.exclusions=**/templates/**,tests/**" in props
    assert "sonar.projectKey" not in props
    assert "sonar.organization" not in props


def test_gitleaks_and_dev_lead_and_feature_ideation_compliant() -> None:
    config = tomllib.loads(GITLEAKS_CONFIG.read_text(encoding="utf-8"))
    assert config["extend"].get("useDefault") is True
    assert "allowlist" in config

    dl = DEV_LEAD_WORKFLOW.read_text(encoding="utf-8")
    uses = re.search(r"dev-lead-reusable\.yml@([^\s'\"]+)", dl)
    agent = re.search(r"^\s*agent_ref:\s*([^\s'\"]+)", dl, re.MULTILINE)
    assert uses and agent and uses.group(1) == agent.group(1)
    assert DEV_LEAD_CHANNEL.match(uses.group(1))

    fi = FEATURE_IDEATION.read_text(encoding="utf-8")
    assert "TODO: Replace this" not in fi


def test_gitignore_l1_baseline_intact() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ">>> BEGIN combsmith secrets baseline" in text
    assert "<<< END combsmith secrets baseline <<<" in text
    assert "!.env.example" in text
