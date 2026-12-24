"""CombSmith CI, secret-scan, workflow stub, and SonarCloud compliance guards."""

from __future__ import annotations

import hashlib
import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
SONAR_WORKFLOW = ROOT / ".github" / "workflows" / "sonarcloud.yml"
GITLEAKS_CONFIG = ROOT / ".gitleaks.toml"
DEV_LEAD_WORKFLOW = ROOT / ".github" / "workflows" / "dev-lead.yml"
FEATURE_IDEATION = ROOT / ".github" / "workflows" / "feature-ideation.yml"
DEV_LEAD_CHANNEL = re.compile(r"^dev-lead/(v\d+-)?(stable|next|ring\d+)$")
GITIGNORE_BLOCK_DIGEST = "6b1563f0c3e05a4d45d823e69aa7bbd3d950a639a8ee43cd3f56e0ada052f469"


def test_ci_preserves_required_jobs_and_secret_scan() -> None:
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["name"] == "CI"
    assert data["permissions"] == {}
    jobs = data["jobs"]
    for job_id, display in (
        ("build-and-test", "build-and-test"),
        ("secret-scan", "Secret scan (gitleaks)"),
        ("coverage", "coverage"),
    ):
        assert jobs[job_id]["name"] == display
    assert "macos-smoke" in jobs

    scan_job = jobs["secret-scan"]
    assert scan_job["permissions"] == {"contents": "read"}
    checkout = scan_job["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    install_step = scan_job["steps"][1]
    assert install_step["env"]["GITLEAKS_VERSION"] == "8.30.1"
    assert re.fullmatch(r"[0-9a-f]{64}", install_step["env"]["GITLEAKS_CHECKSUM"])
    install_run = install_step["run"]
    assert "--proto '=https'" in install_run
    assert "--proto-redir '=https'" in install_run
    assert "sha256sum -c" in install_run
    assert "for attempt in 1 2 3;" in install_run
    assert "exit 1" in install_run
    detect_run = scan_job["steps"][2]["run"]
    assert (
        detect_run.strip()
        == "gitleaks detect --source . --config .gitleaks.toml --redact --verbose --exit-code 1"
    )


def test_sonarcloud_generates_coverage_and_excludes_templates_from_cov() -> None:
    wf_text = SONAR_WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    assert "--cov=cloudalbumsync --cov-report=xml" in wf_text
    assert wf["permissions"] == {}
    on_block = wf.get("on") or wf.get(True)
    assert "push" in on_block and "pull_request" in on_block
    jobs = wf["jobs"]
    assert "sonarcloud" in jobs or any("sonar" in k.lower() for k in jobs)
    assert "github.repository_owner" in wf_text or "SONAR_TOKEN" in wf_text
    assert "SonarSource/" in wf_text
    for line in wf_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("uses:"):
            ref = stripped.split("@", 1)[1].split()[0]
            assert re.fullmatch(r"[0-9a-f]{40}", ref), f"Action not SHA-pinned: {line}"
    props = (ROOT / "sonar-project.properties").read_text(encoding="utf-8")
    assert "sonar.python.coverage.reportPaths=coverage.xml" in props
    assert "sonar.coverage.exclusions=**/templates/**,tests/**" in props
    assert "sonar.projectKey" not in props
    assert "sonar.organization" not in props


def test_gitleaks_and_dev_lead_and_feature_ideation_compliant() -> None:
    config = tomllib.loads(GITLEAKS_CONFIG.read_text(encoding="utf-8"))
    assert config["extend"].get("useDefault") is True
    assert "allowlist" not in config
    allowlists = config.get("allowlists", [])
    assert allowlists
    for scoped in allowlists:
        assert scoped.get("paths")
        for pattern in scoped["paths"]:
            for probe in ("README.md", "src/cloudalbumsync/cli.py", "a/b/c.txt", ".github/x.yml"):
                assert not re.search(pattern, probe), f"catch-all gitleaks path: {pattern}"
        if "regexes" in scoped:
            assert scoped.get("condition") == "AND"

    dl = DEV_LEAD_WORKFLOW.read_text(encoding="utf-8")
    uses = re.search(r"dev-lead-reusable\.yml@([^\s'\"]+)", dl)
    agent = re.search(r"^\s*agent_ref:\s*([^\s'\"]+)", dl, re.MULTILINE)
    assert uses and agent and uses.group(1) == agent.group(1)
    assert DEV_LEAD_CHANNEL.match(uses.group(1))

    fi = FEATURE_IDEATION.read_text(encoding="utf-8")
    assert "TODO: Replace this" not in fi


def test_gitignore_l1_baseline_intact() -> None:
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    begin = "# >>> BEGIN combsmith secrets baseline"
    end = "# <<< END combsmith secrets baseline <<<"
    assert text.count(begin) == 1
    assert text.count(end) == 1
    start_idx = text.index(begin)
    assert start_idx == 0
    end_idx = text.index(end)
    end_line = text.index("\n", end_idx) + 1
    span = text[start_idx:end_line]
    assert hashlib.sha256(span.encode("utf-8")).hexdigest() == GITIGNORE_BLOCK_DIGEST
    assert "!.env.example" in text
