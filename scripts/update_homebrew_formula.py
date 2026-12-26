#!/usr/bin/env python3
"""Pin the Homebrew formula to a release and open the pull request in the tap.

Run from the repository root, as the `homebrew-tap` job in `publish.yml` does:

    python -m scripts.update_homebrew_formula pin --formula F --dist-dir dist --source pypi
    python -m scripts.update_homebrew_formula open-pr --formula F
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from scripts.pypi_onboard import PACKAGE_NAME, PYPI_API_BASE

FILES_URL = "https://files.pythonhosted.org/packages"
TAP_REPO = "combsmith/homebrew-tap"
TAP_GIT_URL = f"https://github.com/{TAP_REPO}.git"
TAP_FORMULA = Path("Formula") / f"{PACKAGE_NAME}.rb"
PYPI_ATTEMPTS = 10
PYPI_DELAY_SECONDS = 15.0
COMMAND_TIMEOUT_SECONDS = 120

_VERSION = r"[0-9][A-Za-z0-9.]*"
_SDIST_NAME = re.compile(rf"{PACKAGE_NAME}-{_VERSION}\.tar\.gz")
# The digests make up the path of every file on PyPI, so nothing else is expected in the URL.
_RELEASED_URL = re.compile(
    rf"{re.escape(FILES_URL)}/[0-9a-f]{{2}}/[0-9a-f]{{2}}/[0-9a-f]{{60}}"
    rf"/{PACKAGE_NAME}-(?P<version>{_VERSION})\.tar\.gz"
)
# Two-space indentation matches the formula's own source, not its resources.
_SOURCE_URL = re.compile(r'^  url "([^"]*)"$', re.MULTILINE)
_SOURCE_SHA256 = re.compile(r'^  sha256 "([^"]*)"$', re.MULTILINE)

# The empty helper drops any helper configured on the machine. The token stays in GH_TOKEN.
_GIT = (
    "git",
    "-c",
    "credential.helper=",
    "-c",
    "credential.helper=!gh auth git-credential",
    "-c",
    "user.name=github-actions[bot]",
    "-c",
    "user.email=41898282+github-actions[bot]@users.noreply.github.com",
)


class FormulaUpdateError(Exception):
    """The formula or the tap pull request could not be updated."""


def find_sdist(dist_dir: Path) -> Path:
    """Return the only source distribution in `dist_dir`."""
    sdists = [path for path in dist_dir.iterdir() if _SDIST_NAME.fullmatch(path.name)]
    if len(sdists) != 1:
        raise FormulaUpdateError(
            f"expected one {PACKAGE_NAME} source distribution in {dist_dir}, found {len(sdists)}"
        )
    return sdists[0].resolve()


def computed_url(sdist: Path) -> str:
    """Return the URL PyPI gives this exact file, which is based on its BLAKE2b digest."""
    digest = hashlib.blake2b(sdist.read_bytes(), digest_size=32).hexdigest()
    return f"{FILES_URL}/{digest[:2]}/{digest[2:4]}/{digest[4:]}/{sdist.name}"


def _find_release_file(filename: str) -> dict[str, Any] | None:
    version = filename.removeprefix(f"{PACKAGE_NAME}-").removesuffix(".tar.gz")
    request = urllib.request.Request(
        f"{PYPI_API_BASE}/{PACKAGE_NAME}/{version}/json",
        headers={"User-Agent": f"pypi-onboard/{PACKAGE_NAME}"},
    )
    with urllib.request.urlopen(request, timeout=15) as resp:
        files: list[dict[str, Any]] = json.loads(resp.read().decode("utf-8"))["urls"]
    return next((item for item in files if item["filename"] == filename), None)


def fetch_release_file(filename: str) -> tuple[str, str]:
    """Return the URL and SHA-256 PyPI publishes for `filename`, waiting for a new release."""
    problem = ""
    for attempt in range(PYPI_ATTEMPTS):
        if attempt:
            time.sleep(PYPI_DELAY_SECONDS)
        try:
            found = _find_release_file(filename)
        except (OSError, json.JSONDecodeError) as exc:  # URLError and timeouts are OSErrors
            problem = str(exc)
            continue
        if found is not None:
            return str(found["url"]), str(found["digests"]["sha256"])
        problem = "the release does not list the file"
    raise FormulaUpdateError(f"PyPI did not return {filename}: {problem}")


def released_source(sdist: Path, digest: str) -> str:
    """Return the PyPI URL of `sdist` after checking that PyPI serves the same file."""
    url, published = fetch_release_file(sdist.name)
    if published != digest:
        raise FormulaUpdateError(
            f"the sha256 on PyPI ({published}) does not match the {sdist.name} "
            f"built in this run ({digest})"
        )
    if _RELEASED_URL.fullmatch(url) is None:
        raise FormulaUpdateError(f"unexpected PyPI file URL: {url!r}")
    return url


def replace_source(text: str, url: str, digest: str) -> str:
    """Replace the formula's own `url` and `sha256`; Homebrew reads the version from the URL."""
    for pattern, name, value in ((_SOURCE_URL, "url", url), (_SOURCE_SHA256, "sha256", digest)):
        matches = list(pattern.finditer(text))
        if len(matches) != 1:
            raise FormulaUpdateError(f"the formula must have exactly one source {name}")
        text = f'{text[: matches[0].start()]}  {name} "{value}"{text[matches[0].end() :]}'
    return text


def pin(formula: Path, dist_dir: Path, source: str) -> None:
    """Point `formula` at the built file, at its PyPI release, or at its future PyPI URL."""
    sdist = find_sdist(dist_dir)
    digest = hashlib.sha256(sdist.read_bytes()).hexdigest()
    if source == "local":
        url = f"file://{sdist}"
    elif source == "computed":
        url = computed_url(sdist)
    else:
        url = released_source(sdist, digest)
    text = replace_source(formula.read_text(encoding="utf-8"), url, digest)
    formula.write_text(text, encoding="utf-8")
    print(f"Pinned {formula.name} to {url} (sha256 {digest})")


def _run(cmd: list[str], *, cwd: Path, label: str) -> str:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise FormulaUpdateError(f"{label} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def _git(repo: Path, *args: str) -> str:
    return _run([*_GIT, *args], cwd=repo, label=f"git {args[0]}")


def _clone_tap(parent: Path) -> tuple[Path, str]:
    """Clone the tap and return the clone and the name of its default branch."""
    _git(parent, "clone", "--depth=1", TAP_GIT_URL, "tap")
    repo = parent / "tap"
    # In an empty repository the first pushed branch would become the default branch.
    if not _git(repo, "for-each-ref", "refs/remotes/origin"):
        raise FormulaUpdateError(f"{TAP_REPO} has no commits; add a README to it first")
    return repo, _git(repo, "symbolic-ref", "--short", "HEAD")


def _open_pull_request(repo: Path, branch: str) -> str | None:
    """Return the URL of the open pull request for `branch`, ignoring forks."""
    listed = _run(
        [
            *("gh", "pr", "list", "--repo", TAP_REPO, "--head", branch),
            *("--state", "open", "--json", "url,isCrossRepository"),
        ],
        cwd=repo,
        label="gh pr list",
    )
    pulls: list[dict[str, Any]] = json.loads(listed)
    return next((str(pull["url"]) for pull in pulls if not pull["isCrossRepository"]), None)


def _create_pull_request(repo: Path, base: str, branch: str, version: str) -> str:
    body = (
        f"Updates the `{PACKAGE_NAME}` formula to {version}. Opened by the release workflow of "
        f"`combsmith/{PACKAGE_NAME}`.\n\n"
        f"- Release: https://pypi.org/project/{PACKAGE_NAME}/{version}/\n"
        "- The source `sha256` on PyPI matches the file built by the release run.\n"
        "- The formula passed `brew audit --strict`.\n"
    )
    return _run(
        [
            *("gh", "pr", "create", "--repo", TAP_REPO, "--base", base, "--head", branch),
            *("--title", f"{PACKAGE_NAME} {version}", "--body", body),
        ],
        cwd=repo,
        label="gh pr create",
    )


def open_pr(formula: Path) -> None:
    """Push `formula` to its version's branch in the tap and open a pull request if needed."""
    if not os.environ.get("GH_TOKEN"):
        raise FormulaUpdateError("GH_TOKEN is not set")
    text = formula.read_text(encoding="utf-8")
    source = _SOURCE_URL.search(text)
    released = _RELEASED_URL.fullmatch(source.group(1)) if source else None
    if released is None:
        raise FormulaUpdateError("the formula does not point at a PyPI release")
    version = released["version"]
    branch = f"{PACKAGE_NAME}-{version}"
    with tempfile.TemporaryDirectory(prefix="homebrew-tap-") as tmp:
        repo, base = _clone_tap(Path(tmp))
        _git(repo, "checkout", "-b", branch)
        target = repo / TAP_FORMULA
        target.parent.mkdir(exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _git(repo, "add", str(TAP_FORMULA))
        if not _git(repo, "status", "--porcelain"):
            print(f"::notice::{TAP_REPO} already has this formula for {version}")
            return
        _git(repo, "commit", "-m", f"{PACKAGE_NAME} {version}")
        # Only this job writes to the version's branch, so a repeated run replaces it.
        _git(repo, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")
        existing = _open_pull_request(repo, branch)
        if existing is not None:
            print(f"Updated {existing}")
            return
        print(f"Opened {_create_pull_request(repo, base, branch, version)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Update the Homebrew formula for a release.")
    commands = parser.add_subparsers(dest="command", required=True)
    pin_parser = commands.add_parser("pin", help="Set the formula's source URL and sha256.")
    pin_parser.add_argument("--formula", type=Path, required=True, help="Formula to edit.")
    pin_parser.add_argument("--dist-dir", type=Path, required=True, help="Built distributions.")
    pin_parser.add_argument(
        "--source",
        choices=("local", "computed", "pypi"),
        required=True,
        help="local: the built file; computed: its future PyPI URL; pypi: the checked release.",
    )
    pr_parser = commands.add_parser("open-pr", help="Open or update the tap pull request.")
    pr_parser.add_argument("--formula", type=Path, required=True, help="Formula to publish.")
    args = parser.parse_args(argv)
    try:
        if args.command == "pin":
            pin(args.formula, args.dist_dir, args.source)
        else:
            open_pr(args.formula)
    except (FormulaUpdateError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
