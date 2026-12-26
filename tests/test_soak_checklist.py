"""Keep `docs/beta-soak-checklist.md` in line with the CLI: testers paste its commands as is."""

from __future__ import annotations

import os
import re
import shlex
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from cloudalbumsync.cli import _build_parser, main
from cloudalbumsync.config import load_config

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKLIST = REPO_ROOT / "docs" / "beta-soak-checklist.md"
LINK_TARGET = "(docs/beta-soak-checklist.md)"
TRIP_DIR = "$HOME/cas-canary-trip"

_FENCE_RE = re.compile(r"^ *```(\w*)\n(.*?)^ *```$", re.MULTILINE | re.DOTALL)
_INLINE_CAS_RE = re.compile(r"`(cas [^`\n]+)`")
_CAS_WORD_RE = re.compile(r"(?:^|[\s;&|(])cas\s")
_HEREDOC_RE = re.compile(r"^([^\n]*)<<'EOF'\n(.*?)^EOF$", re.MULTILINE | re.DOTALL)


def _text() -> str:
    return CHECKLIST.read_text(encoding="utf-8") if CHECKLIST.is_file() else ""


def _bash_lines(text: str) -> list[str]:
    blocks = [body for language, body in _FENCE_RE.findall(text) if language == "bash"]
    return [line.strip() for block in blocks for line in block.splitlines()]


def _cas_commands(text: str) -> list[str]:
    """Every `cas` command line in a bash block, then every one written inline."""
    fenced = [line for line in _bash_lines(text) if line.startswith("cas ")]
    return [*fenced, *_INLINE_CAS_RE.findall(_FENCE_RE.sub("", text))]


def _argv(command: str) -> list[str]:
    """Arguments after `cas`, up to the first shell operator, with `$HOME` filled in."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    args: list[str] = []
    for token in lexer:
        if set(token) <= set("();<>|&"):
            break
        args.append(os.path.expandvars(token))
    return args[1:]


def _section(title_start: str) -> str:
    parts = re.split(r"^## ", _text(), flags=re.MULTILINE)
    matches = [part for part in parts if part.startswith(title_start)]
    assert len(matches) == 1, title_start
    return matches[0]


def _trip_heredoc(command_start: str) -> str:
    bodies = [
        body
        for command, body in _HEREDOC_RE.findall(_section("Night 5"))
        if command.startswith(command_start)
    ]
    assert len(bodies) == 1, command_start
    return str(bodies[0])


def _trip_command(name: str) -> list[str]:
    commands = [_argv(line) for line in _bash_lines(_section("Night 5")) if line.startswith("cas ")]
    matches = [argv for argv in commands if name in argv]
    assert len(matches) == 1, name
    return matches[0]


@pytest.mark.parametrize("command", sorted(set(_cas_commands(_text()))))
def test_every_cas_command_is_accepted_by_the_cli_parser(command: str) -> None:
    try:
        _build_parser().parse_args(_argv(command))
    except SystemExit:
        pytest.fail(f"The CLI rejects a command from the checklist: {command}")


def test_no_cas_command_escapes_the_parser_check() -> None:
    lines = [line for line in _bash_lines(_text()) if _CAS_WORD_RE.search(line)]
    assert lines
    assert [line for line in lines if not line.startswith("cas ")] == []
    # A second command on one line would be cut off with the shell operator before it.
    assert [line for line in lines if len(_CAS_WORD_RE.findall(line)) != 1] == []


def test_checklist_covers_seven_nights() -> None:
    nights = re.findall(r"^## Night (\d)", _text(), flags=re.MULTILINE)
    assert nights == ["1", "2", "3", "4", "5", "6", "7"]


@pytest.mark.parametrize("page", ["README.md", "AGENTS.md"])
def test_page_links_to_the_checklist(page: str) -> None:
    assert LINK_TARGET in (REPO_ROOT / page).read_text(encoding="utf-8")


def test_simulated_canary_trip_does_what_the_checklist_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    trip = Path(os.path.expandvars(TRIP_DIR))
    database = trip / "Fake.photoslibrary" / "database" / "Photos.sqlite"
    database.parent.mkdir(parents=True)
    conn = sqlite3.connect(database)
    conn.executescript(_trip_heredoc("sqlite3 "))
    conn.close()
    database_before = database.read_bytes()

    assert main(_trip_command("init")) == 0
    config_path = trip / "config.yaml"
    config_path.write_text(_trip_heredoc("cat "), encoding="utf-8")  # keeps mode 0600, like `cat >`
    cfg = load_config(config_path)
    assert cfg.secrets_file is not None
    own_paths = (cfg.photos.library_path, cfg.state_dir, cfg.spool.dir, cfg.secrets_file)
    assert all(path.is_relative_to(trip.resolve()) for path in own_paths)
    assert not cfg.photos.writeback_enabled
    capsys.readouterr()

    argv = _trip_command("sync")
    assert "--dry-run" not in argv  # a dry run sends no notification
    with (
        patch("cloudalbumsync.cli.check_osxphotos_cli", return_value="osxphotos, version 0.70.0"),
        patch("cloudalbumsync.cli.send_notification") as notify,
        patch("cloudalbumsync.cli.refresh_photos_snapshot") as snapshot,
        patch("cloudalbumsync.cli.run_spool_export") as export,
        patch("cloudalbumsync.cli.run_transfer") as transfer,
    ):
        assert main(argv) == 1

    for phase in (snapshot, export, transfer):
        phase.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "missing required columns: ZASSET.ZFAVORITE. " in captured.err
    err_lines = captured.err.strip().splitlines()
    assert len(err_lines) == 3
    assert "run lock acquired by custom config (cas sync)" in err_lines[0]
    assert "run lock released by custom config (cas sync)" in err_lines[1]
    assert err_lines[2] in _section("Night 5")
    notify.assert_called_once()
    assert "ZASSET.ZFAVORITE" in notify.call_args.args[1]
    assert database.read_bytes() == database_before
    assert sorted(p.name for p in trip.iterdir()) == ["Fake.photoslibrary", "config.yaml", "state"]


def test_simulated_canary_trip_deletes_only_its_own_folder() -> None:
    removals = [line for line in _bash_lines(_section("Night 5")) if line.startswith("rm ")]
    assert removals == [f'rm -r "{TRIP_DIR}"']
