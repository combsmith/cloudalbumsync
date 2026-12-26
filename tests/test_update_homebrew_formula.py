"""Formula pinning from release metadata and the tap pull request, without network access."""

from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from scripts import update_homebrew_formula as uhf

ROOT = Path(__file__).resolve().parent.parent
SOURCE = (ROOT / "packaging" / "homebrew" / "cloudalbumsync.rb").read_text(encoding="utf-8")
SDIST_NAME = "cloudalbumsync-9.8.7.tar.gz"
SDIST_BYTES = b"synthetic source distribution"
SDIST_DIGEST = hashlib.sha256(SDIST_BYTES).hexdigest()
PYPI_URL = f"https://files.pythonhosted.org/packages/ab/cd/{'e' * 60}/{SDIST_NAME}"
BRANCH = "cloudalbumsync-9.8.7"
REAL_RUN = subprocess.run


@pytest.fixture
def formula(tmp_path: Path) -> Path:
    path = tmp_path / "cloudalbumsync.rb"
    path.write_text(SOURCE, encoding="utf-8")
    return path


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    path = tmp_path / "dist"
    path.mkdir()
    (path / SDIST_NAME).write_bytes(SDIST_BYTES)
    (path / "cloudalbumsync-9.8.7-py3-none-any.whl").write_bytes(b"wheel")
    return path


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []
    monkeypatch.setattr("time.sleep", calls.append)
    return calls


class _Response:
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def _release(**overrides: Any) -> dict[str, Any]:
    sdist = {
        "packagetype": "sdist",
        "filename": SDIST_NAME,
        "url": PYPI_URL,
        "digests": {"sha256": SDIST_DIGEST},
        **overrides,
    }
    wheel = {"packagetype": "bdist_wheel", "filename": "x.whl", "url": "x", "digests": {}}
    return {"urls": [wheel, sdist]}


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://pypi.org", code, "error", Message(), None)


def _mock_pypi(monkeypatch: pytest.MonkeyPatch, *results: object) -> list[str]:
    """Serve `results` in order and repeat the last one; return the list of requested URLs."""
    requested: list[str] = []

    def fake_urlopen(request: Any, timeout: float) -> _Response:
        result = results[min(len(requested), len(results) - 1)]
        requested.append(request.full_url)
        if isinstance(result, Exception):
            raise result
        return _Response(result)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return requested


def _pin(formula: Path, dist: Path, source: str) -> int:
    return uhf.main(["pin", "--formula", str(formula), "--dist-dir", str(dist), "--source", source])


def _assert_only_source_changed(text: str, url: str) -> None:
    before, after = SOURCE.splitlines(), text.splitlines()
    assert len(before) == len(after)
    changed = [new for old, new in zip(before, after, strict=True) if old != new]
    assert changed == [f'  url "{url}"', f'  sha256 "{SDIST_DIGEST}"']


def test_pin_from_pypi_updates_only_the_source(
    formula: Path, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = _mock_pypi(monkeypatch, _release())
    assert _pin(formula, dist, "pypi") == 0
    assert requested == ["https://pypi.org/pypi/cloudalbumsync/9.8.7/json"]
    _assert_only_source_changed(formula.read_text(encoding="utf-8"), PYPI_URL)


def test_pin_fails_when_pypi_digest_differs_from_build(
    formula: Path,
    dist: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _mock_pypi(monkeypatch, _release(digests={"sha256": "0" * 64}))
    assert _pin(formula, dist, "pypi") == 1
    assert "does not match" in capsys.readouterr().err
    assert formula.read_text(encoding="utf-8") == SOURCE


def test_pin_waits_for_a_release_that_is_not_visible_yet(
    formula: Path, dist: Path, monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    requested = _mock_pypi(
        monkeypatch,
        _http_error(404),
        urllib.error.URLError("offline"),
        TimeoutError("slow"),
        {"urls": []},
        _release(),
    )
    assert _pin(formula, dist, "pypi") == 0
    assert len(requested) == 5
    assert len(sleeps) == 4


def test_pin_gives_up_after_the_last_attempt(
    formula: Path,
    dist: Path,
    monkeypatch: pytest.MonkeyPatch,
    sleeps: list[float],
    capsys: pytest.CaptureFixture[str],
) -> None:
    requested = _mock_pypi(monkeypatch, _http_error(404))
    assert _pin(formula, dist, "pypi") == 1
    assert len(requested) == uhf.PYPI_ATTEMPTS
    assert len(sleeps) == uhf.PYPI_ATTEMPTS - 1
    assert SDIST_NAME in capsys.readouterr().err
    assert formula.read_text(encoding="utf-8") == SOURCE


@pytest.mark.parametrize(
    "url",
    [
        f"https://example.com/packages/{SDIST_NAME}",
        f'https://files.pythonhosted.org/packages/"\n  system "id"/{SDIST_NAME}',
        f"https://files.pythonhosted.org/packages/#{{ENV}}/{SDIST_NAME}",
    ],
)
def test_pin_refuses_unexpected_pypi_url(
    formula: Path, dist: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _mock_pypi(monkeypatch, _release(url=url))
    assert _pin(formula, dist, "pypi") == 1
    assert formula.read_text(encoding="utf-8") == SOURCE


def test_pin_to_local_file_and_computed_url_make_no_request(
    formula: Path, dist: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested = _mock_pypi(monkeypatch, _http_error(500))
    assert _pin(formula, dist, "local") == 0
    _assert_only_source_changed(
        formula.read_text(encoding="utf-8"), f"file://{dist.resolve() / SDIST_NAME}"
    )
    assert _pin(formula, dist, "computed") == 0
    blake = hashlib.blake2b(SDIST_BYTES, digest_size=32).hexdigest()
    _assert_only_source_changed(
        formula.read_text(encoding="utf-8"),
        f"https://files.pythonhosted.org/packages/{blake[:2]}/{blake[2:4]}/{blake[4:]}/{SDIST_NAME}",
    )
    assert requested == []


@pytest.mark.parametrize("extra", [None, "cloudalbumsync-9.9.9.tar.gz"])
def test_pin_needs_exactly_one_source_distribution(
    formula: Path, dist: Path, extra: str | None
) -> None:
    if extra is None:
        (dist / SDIST_NAME).unlink()
    else:
        (dist / extra).write_bytes(b"other")
    assert _pin(formula, dist, "local") == 1


def test_pin_refuses_a_formula_without_a_single_source(formula: Path, dist: Path) -> None:
    formula.write_text(SOURCE.replace('  url "', '  mirror "', 1), encoding="utf-8")
    assert _pin(formula, dist, "local") == 1


# --- open-pr -------------------------------------------------------------------------------


class _Tap:
    """A local bare repository as the tap, plus a fake `gh` that remembers pull requests."""

    def __init__(self, root: Path) -> None:
        self.bare = root / "tap.git"
        self.pulls: list[dict[str, Any]] = []
        self.created: list[list[str]] = []
        self.git_commands: list[list[str]] = []
        self.git("init", "--bare", "--initial-branch=main", str(self.bare))

    @staticmethod
    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        proc = REAL_RUN(["git", *identity, *args], capture_output=True, text=True, check=True)
        return proc.stdout.strip()

    def seed(self, root: Path, formula: str | None = None) -> None:
        work = root / "seed"
        self.git("clone", str(self.bare), str(work))
        (work / "README.md").write_text("tap\n", encoding="utf-8")
        if formula is not None:
            (work / "Formula").mkdir()
            (work / "Formula" / "cloudalbumsync.rb").write_text(formula, encoding="utf-8")
        self.git("-C", str(work), "add", ".")
        self.git("-C", str(work), "commit", "-m", "seed")
        self.git("-C", str(work), "push", "origin", "HEAD:main")

    def rev(self, ref: str) -> str:
        return self.git("-C", str(self.bare), "rev-parse", ref)

    def branches(self) -> list[str]:
        out = self.git("-C", str(self.bare), "for-each-ref", "--format=%(refname:short)")
        return out.splitlines()

    def formula_on(self, branch: str) -> str:
        return self.git("-C", str(self.bare), "show", f"{branch}:Formula/cloudalbumsync.rb")

    def run(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "git":
            self.git_commands.append(cmd)
            return REAL_RUN(cmd, **kwargs)
        assert cmd[:2] == ["gh", "pr"]
        if cmd[2] == "list":
            head = cmd[cmd.index("--head") + 1]
            pulls = [pull for pull in self.pulls if pull["head"] == head]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(pulls), "")
        assert cmd[2] == "create"
        self.created.append(cmd)
        url = f"https://github.com/combsmith/homebrew-tap/pull/{len(self.pulls) + 1}"
        self.pulls.append(
            {"head": cmd[cmd.index("--head") + 1], "url": url, "isCrossRepository": False}
        )
        return subprocess.CompletedProcess(cmd, 0, f"{url}\n", "")


@pytest.fixture
def tap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Tap:
    fake = _Tap(tmp_path)
    monkeypatch.setattr(uhf, "TAP_GIT_URL", str(fake.bare))
    monkeypatch.setattr("subprocess.run", fake.run)
    monkeypatch.setenv("GH_TOKEN", "dummy")
    return fake


@pytest.fixture
def released(formula: Path) -> Path:
    text = uhf.replace_source(SOURCE, PYPI_URL, SDIST_DIGEST)
    formula.write_text(text, encoding="utf-8")
    return formula


def _open_pr(formula: Path) -> int:
    return uhf.main(["open-pr", "--formula", str(formula)])


@pytest.mark.parametrize("existing", [None, SOURCE])
def test_open_pr_adds_or_updates_formula_on_its_own_branch(
    tmp_path: Path, tap: _Tap, released: Path, existing: str | None
) -> None:
    tap.seed(tmp_path, existing)
    main_before = tap.rev("main")
    assert _open_pr(released) == 0
    assert tap.rev("main") == main_before
    assert tap.rev(f"{BRANCH}~1") == main_before
    assert sorted(tap.branches()) == [BRANCH, "main"]
    assert tap.formula_on(BRANCH) == released.read_text(encoding="utf-8").strip()
    (create,) = tap.created
    assert create[create.index("--repo") + 1] == "combsmith/homebrew-tap"
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--head") + 1] == BRANCH
    assert "9.8.7" in create[create.index("--title") + 1]


def test_open_pr_updates_the_open_pull_request_for_the_same_version(
    tmp_path: Path, tap: _Tap, released: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tap.seed(tmp_path)
    assert _open_pr(released) == 0
    first = tap.rev(BRANCH)
    released.write_text(
        released.read_text(encoding="utf-8").replace("Then run", "Now run"), encoding="utf-8"
    )
    assert _open_pr(released) == 0
    assert len(tap.created) == 1
    assert tap.rev(BRANCH) != first
    assert "Now run" in tap.formula_on(BRANCH)
    assert "Updated https://github.com/combsmith/homebrew-tap/pull/1" in capsys.readouterr().out


def test_open_pr_ignores_a_fork_branch_with_the_same_name(
    tmp_path: Path, tap: _Tap, released: Path
) -> None:
    tap.seed(tmp_path)
    tap.pulls.append({"head": BRANCH, "url": "fork", "isCrossRepository": True})
    assert _open_pr(released) == 0
    assert len(tap.created) == 1


def test_open_pr_does_nothing_when_the_tap_is_current(
    tmp_path: Path, tap: _Tap, released: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tap.seed(tmp_path, released.read_text(encoding="utf-8"))
    assert _open_pr(released) == 0
    assert tap.branches() == ["main"]
    assert tap.created == []
    assert "::notice::" in capsys.readouterr().out


def test_open_pr_refuses_an_empty_tap(
    tap: _Tap, released: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The first branch pushed to an empty repository would become its default branch."""
    assert _open_pr(released) == 1
    assert tap.branches() == []
    assert "no commits" in capsys.readouterr().err


def test_open_pr_never_puts_the_credential_in_a_command_or_output(
    tmp_path: Path,
    tap: _Tap,
    released: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = "synthetic-credential"
    monkeypatch.setenv("GH_TOKEN", marker)
    tap.seed(tmp_path)
    assert _open_pr(released) == 0
    assert marker not in json.dumps([tap.git_commands, tap.created])
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    clone = next(cmd for cmd in tap.git_commands if "clone" in cmd)
    # The empty helper first drops any helper configured on the machine.
    assert [arg for arg in clone if arg.startswith("credential.helper=")] == [
        "credential.helper=",
        "credential.helper=!gh auth git-credential",
    ]


def test_open_pr_needs_the_credential_and_a_released_source(
    tap: _Tap, formula: Path, released: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GH_TOKEN")
    assert _open_pr(released) == 1
    monkeypatch.setenv("GH_TOKEN", "dummy")
    local = uhf.replace_source(SOURCE, f"file:///tmp/{SDIST_NAME}", SDIST_DIGEST)
    formula.write_text(local, encoding="utf-8")
    assert _open_pr(formula) == 1
    assert tap.git_commands == []


def test_open_pr_reports_a_failed_command(
    tap: _Tap,
    released: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(uhf, "TAP_GIT_URL", str(tap.bare / "missing"))
    assert _open_pr(released) == 1
    assert "::error::git clone failed" in capsys.readouterr().err
