#!/usr/bin/env python3
"""Onboard, build, and verify cloudalbumsync releases for PyPI Trusted Publishing.

Note: `cloudalbumsync` 0.0.1 is already reserved on PyPI; configure GitHub Actions
OIDC Trusted Publishing directly in the existing project's Publishing settings.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

PACKAGE_NAME = "cloudalbumsync"
PYPI_API_BASE = "https://pypi.org/pypi"
_VERSION_RE = re.compile(r'version\s*=\s*["\']([^"\']+)["\']')

TRUSTED_PUBLISHER_HINT = (
    "PyPI Trusted Publishing (OIDC) setup for existing project `cloudalbumsync`:\n"
    "1. Open https://pypi.org/manage/project/cloudalbumsync/settings/publishing/\n"
    "2. Add a GitHub Actions publisher:\n"
    f"   - PyPI Project Name: {PACKAGE_NAME}\n"
    "   - Owner: combsmith\n"
    f"   - Repository name: {PACKAGE_NAME}\n"
    "   - Workflow name: publish.yml\n"
    "   - Environment name: pypi\n"
    "3. Subsequent pushes bumping pyproject.toml publish tokenlessly via OIDC."
)


def _project_version_from_text(text: str) -> str:
    """Extract `[project].version` without a TOML parser."""
    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            match = _VERSION_RE.match(line)
            if match:
                return match.group(1)
    return ""


def get_package_version(pyproject_path: Path | None = None) -> str:
    """Read package version from pyproject.toml."""
    path = pyproject_path or Path(__file__).resolve().parent.parent / "pyproject.toml"
    text = path.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    return str(data.get("project", {}).get("version", ""))


def is_version_published_on_pypi(package_name: str = PACKAGE_NAME, version: str = "") -> bool:
    """Return True if a specific version exists on PyPI (404 -> False, 5xx/net -> raise)."""
    if not version:
        return False
    url = f"{PYPI_API_BASE}/{package_name}/{version}/json"
    req = urllib.request.Request(url, headers={"User-Agent": f"pypi-onboard/{package_name}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return bool(resp.status == 200)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return False
        raise


def should_release_version(
    version: str,
    existing_tags: list[str],
    *,
    check_pypi: bool = False,
    package_name: str = PACKAGE_NAME,
) -> bool:
    """Return True if `version` is non-empty, untagged, and unpublished."""
    if not version:
        return False
    if version in existing_tags or f"v{version}" in existing_tags:
        return False
    return not (check_pypi and is_version_published_on_pypi(package_name, version))


def check_pypi_status(package_name: str = PACKAGE_NAME) -> tuple[str, str]:
    """Probe PyPI JSON API for project status."""
    url = f"{PYPI_API_BASE}/{package_name}/json"
    req = urllib.request.Request(url, headers={"User-Agent": f"pypi-onboard/{package_name}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            version = str(data.get("info", {}).get("version", "unknown"))
            return "REGISTERED", f"registered on PyPI (latest version: {version})"
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return "AVAILABLE", "available for registration"
        return "UNKNOWN", f"HTTP {err.code}: {err.reason}"
    except Exception as exc:
        return "ERROR", str(exc)


def build_package(root_dir: Path) -> tuple[bool, str]:
    """Build sdist and wheel via `python -m build --no-isolation`."""
    cmd = [sys.executable, "-m", "build", "--no-isolation", str(root_dir)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if res.returncode != 0:
        return False, res.stderr or res.stdout
    return True, res.stdout


def verify_package(dist_dir: Path) -> tuple[bool, str]:
    """Verify distributions with `twine check --strict`."""
    artifacts = sorted(list(dist_dir.glob("*.tar.gz")) + list(dist_dir.glob("*.whl")))
    if not artifacts:
        return False, "no artifacts found in dist/"
    cmd = [sys.executable, "-m", "twine", "check", "--strict", *(str(a) for a in artifacts)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if res.returncode != 0:
        return False, res.stderr or res.stdout
    return True, res.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and build CloudAlbumSync for PyPI.")
    parser.add_argument("--version", action="store_true", help="Print package version and exit.")
    parser.add_argument("--build", action="store_true", help="Build and verify dist artifacts.")
    args = parser.parse_args(argv)

    root_dir = Path(__file__).resolve().parent.parent
    if args.version:
        print(get_package_version(root_dir / "pyproject.toml"))
        return 0

    status, detail = check_pypi_status()
    print(f"PyPI status: {status} ({detail})")
    if args.build:
        dist_dir = root_dir / "dist"
        if dist_dir.exists():
            shutil.rmtree(dist_dir)
        ok, out = build_package(root_dir)
        if not ok:
            print(out, file=sys.stderr)
            return 1
        ok, out = verify_package(dist_dir)
        if not ok:
            print(out, file=sys.stderr)
            return 1
        print(out)
    print("\n" + TRUSTED_PUBLISHER_HINT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
