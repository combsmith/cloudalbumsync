"""Tests for the `cas setup` wizard, settings validation/rendering, and secrets writer."""

from __future__ import annotations

import getpass
import os
import stat
import warnings
from pathlib import Path
from typing import Any

import pytest
import yaml

from cloudalbumsync import setup_wizard
from cloudalbumsync.cli import main
from cloudalbumsync.config import (
    DEFAULT_SECRETS_PATH,
    load_config,
    render_config,
    starter_settings,
    validate_settings,
    validate_setup_field,
)
from cloudalbumsync.credentials import (
    ENV_API_KEY,
    _read_secrets_file,
    read_stored_api_key,
    validate_api_key_value,
    write_secrets_file,
)
from cloudalbumsync.exceptions import CloudAlbumSyncError, ConfigError, CredentialError
from cloudalbumsync.setup_wizard import SetupCancelledError, SetupIO, run_setup

# Deliberately not hex/token shaped so secret scanners do not flag the fixture.
SENTINEL = "sentinel-value-must-never-leak-" + "x7q"


class Scripted:
    """Injectable prompt/secret/output functions that replay scripted answers."""

    def __init__(
        self,
        answers: list[str | BaseException],
        secrets: list[str | BaseException] | None = None,
        *,
        interactive: bool = True,
    ) -> None:
        self.answers = list(answers)
        self.secrets = list(secrets or [])
        self.prompts: list[str] = []
        self.secret_prompts: list[str] = []
        self.lines: list[str] = []
        self.interactive = interactive

    def _input(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"unexpected prompt: {prompt}")
        item = self.answers.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def _secret(self, prompt: str) -> str:
        self.secret_prompts.append(prompt)
        if not self.secrets:
            raise AssertionError(f"unexpected secret prompt: {prompt}")
        item = self.secrets.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def io(self) -> SetupIO:
        return SetupIO(
            input_fn=self._input,
            secret_fn=self._secret,
            output_fn=self.lines.append,
            is_interactive=lambda: self.interactive,
        )

    @property
    def text(self) -> str:
        return "\n".join(self.lines + self.prompts + self.secret_prompts)


@pytest.fixture(autouse=True)
def _no_system_library(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_wizard, "detect_system_photo_library", lambda: None)
    # The live checks have their own tests in test_setup_checks.py.
    monkeypatch.setattr(setup_wizard, "ssh_config_port", lambda host, user: None)
    monkeypatch.setattr(setup_wizard, "run_live_checks", lambda plan, io, *, interactive: None)
    monkeypatch.setattr("cloudalbumsync.config.detect_system_photo_library", lambda: None)
    monkeypatch.delenv(ENV_API_KEY, raising=False)


def _paths(tmp_path: Path) -> dict[str, Path]:
    return {
        "library": tmp_path / "Pictures" / "Photos Library.photoslibrary",
        "state": tmp_path / "state",
        "spool": tmp_path / "spool",
        "config": tmp_path / "cfg" / "config.yaml",
        "secrets": tmp_path / "cfg" / "secrets.env",
    }


def _good_answers(p: dict[str, Path]) -> list[str | BaseException]:
    return [
        str(p["library"]),
        str(p["state"]),
        str(p["spool"]),
        "nas.lan.test",
        "photos-sync",
        "2222",
        "/volume1/photos/cas",
        "https://immich.lan.test",
        "/usr/src/app/external/photos",
        "y",  # read-only mount confirmed
    ]


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _write_answers(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _answers_data(p: dict[str, Path], **extra: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "state_dir": str(p["state"]),
        "spool": {"dir": str(p["spool"])},
        "photos": {"library_path": str(p["library"])},
        "nas": {
            "host": "nas.lan.test",
            "user": "photos-sync",
            "port": 22,
            "remote_path": "/volume1/photos/cas",
        },
        "immich": {"url": "https://immich.lan.test", "external_root": "/ext/photos"},
        "immich_readonly_mount_confirmed": True,
    }
    data.update(extra)
    return data


# --------------------------------------------------------------------------- interactive


def test_interactive_writes_valid_private_files(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    s = Scripted(_good_answers(p), [SENTINEL])
    assert run_setup(p["config"], io=s.io()) == 0

    assert _mode(p["config"]) == 0o600
    assert _mode(p["secrets"]) == 0o600
    cfg = load_config(p["config"])
    assert cfg.nas.host == "nas.lan.test"
    assert cfg.nas.port == 2222
    assert cfg.spool.dir == p["spool"].resolve()
    assert cfg.immich.external_root == "/usr/src/app/external/photos"
    assert cfg.secrets_file == p["secrets"].resolve()
    assert _read_secrets_file(p["secrets"]) == SENTINEL
    # Every required setting was prompted for.
    joined = "\n".join(s.prompts)
    for label in ("Photos library", "state_dir", "spool.dir", "NAS host", "NAS user"):
        assert label in joined
    for label in ("NAS port", "NAS remote path", "Immich URL", "external_root"):
        assert label in joined


def test_interactive_shows_defaults_and_accepts_them(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    answers = _good_answers(p)
    answers[4] = ""  # accept default NAS user
    answers[5] = ""  # accept default port
    s = Scripted(answers, [SENTINEL])
    run_setup(p["config"], io=s.io())
    assert any("[photos-sync]" in pr for pr in s.prompts)
    assert any("[22]" in pr for pr in s.prompts)
    cfg = load_config(p["config"])
    assert cfg.nas.user == "photos-sync"
    assert cfg.nas.port == 22


def test_detected_system_library_offered_as_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setattr(setup_wizard, "detect_system_photo_library", lambda: p["library"])
    answers = _good_answers(p)
    answers[0] = ""
    s = Scripted(answers, [SENTINEL])
    run_setup(p["config"], io=s.io())
    assert str(p["library"]) in s.prompts[0]
    assert load_config(p["config"]).photos.library_path == p["library"].resolve()


def test_invalid_answers_explain_and_reask(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    answers: list[str | BaseException] = [
        str(p["library"]),
        str(p["state"]),
        str(p["state"] / "spool"),  # overlaps state_dir
        str(p["library"] / "spool"),  # overlaps photos library
        str(p["spool"]),
        "",  # placeholder default is not offered -> value required
        "nas.example.invalid",  # placeholder rejected
        "-oProxyCommand=x",  # option injection rejected
        "nas.lan.test",
        "bad user",
        "photos-sync",
        "notaport",
        "70000",
        "22",
        "relative/path",
        "/volume1/photos/cas",
        "ftp://immich.lan.test",
        "https://immich.example.invalid",
        "https://immich.lan.test",
        "not-absolute",
        "/ext",
        "maybe",  # invalid yes/no
        "yes",
    ]
    s = Scripted(answers, [SENTINEL])
    assert run_setup(p["config"], io=s.io()) == 0
    out = "\n".join(s.lines)
    assert "state_dir" in out and "strictly disjoint" in out
    assert "photos.library_path" in out
    assert "value is required" in out
    assert ".example.invalid" in out
    assert "Invalid SSH host" in out
    assert "Invalid SSH user" in out
    assert "nas.port" in out
    assert "Invalid remote POSIX path" in out
    assert "immich.url" in out
    assert "immich.external_root" in out
    assert "yes or no" in out
    assert load_config(p["config"]).immich.external_root == "/ext"


def test_placeholder_defaults_are_not_offered(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    s = Scripted(_good_answers(p), [SENTINEL])
    run_setup(p["config"], io=s.io())
    assert not any("example.invalid" in pr for pr in s.prompts)


def test_readonly_mount_not_confirmed_explains_risk(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    answers = _good_answers(p)
    answers[-1] = ""  # default is no
    s = Scripted(answers, [SENTINEL])
    assert run_setup(p["config"], io=s.io()) == 0
    out = "\n".join(s.lines)
    assert ":ro" in out
    assert "WARNING" in out
    assert "restart" in out.lower()


def test_existing_config_replaced_only_after_yes(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    run_setup(p["config"], io=Scripted(_good_answers(p), [SENTINEL]).io())
    before = p["config"].read_bytes()
    secrets_before = p["secrets"].read_bytes()

    declined = Scripted(["n"])
    with pytest.raises(SetupCancelledError):
        run_setup(p["config"], io=declined.io())
    assert p["config"].read_bytes() == before
    assert p["secrets"].read_bytes() == secrets_before

    answers: list[str | BaseException] = ["y", *_good_answers(p)]
    answers[4] = "nas2.lan.test"
    accepted = Scripted([*answers, "n"])  # keep stored key
    assert run_setup(p["config"], io=accepted.io()) == 0
    assert load_config(p["config"]).nas.host == "nas2.lan.test"
    assert accepted.secret_prompts == []
    assert p["secrets"].read_bytes() == secrets_before


def test_existing_config_values_become_defaults(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    run_setup(p["config"], io=Scripted(_good_answers(p), [SENTINEL]).io())
    s = Scripted(["y", *([""] * 9), "y", "n"])
    assert run_setup(p["config"], io=s.io()) == 0
    assert any("[nas.lan.test]" in pr for pr in s.prompts)
    assert load_config(p["config"]).nas.port == 2222


def test_setup_does_not_write_explicit_writeback(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    run_setup(p["config"], io=Scripted(_good_answers(p), [SENTINEL]).io())
    written = yaml.safe_load(p["config"].read_text(encoding="utf-8"))
    assert "writeback_enabled" not in written["photos"]


@pytest.mark.parametrize(("existing", "kept"), [(True, False), (False, True), ("no", True)])
def test_setup_rerun_drops_only_explicit_true_writeback(
    tmp_path: Path, existing: object, kept: bool
) -> None:
    p = _paths(tmp_path)
    p["config"].parent.mkdir(parents=True)
    old = {"photos": {"library_path": str(p["library"]), "writeback_enabled": existing}}
    p["config"].write_text(yaml.safe_dump(old), encoding="utf-8")
    photos = setup_wizard._starting_settings(p["config"], SetupIO())["photos"]
    assert photos["library_path"] == str(p["library"])
    assert ("writeback_enabled" in photos) is kept
    if kept:
        assert photos["writeback_enabled"] == existing


def test_prompt_default_is_terminal_sanitized() -> None:
    s = Scripted(["", "nas.lan.test"])
    settings = {"nas": {"host": "nas.lan.test\x1b]0;pwned\x07\x1b[2J"}}
    setup_wizard._ask_field(s.io(), settings, "nas.host")
    assert "\x1b" not in s.prompts[0]
    assert "\x07" not in s.prompts[0]


def test_unreadable_existing_config_falls_back_to_starter(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    p["config"].parent.mkdir(parents=True)
    p["config"].write_text("{not: [valid", encoding="utf-8")
    s = Scripted(["y", *_good_answers(p)], [SENTINEL])
    assert run_setup(p["config"], io=s.io()) == 0
    assert "starter defaults" in "\n".join(s.lines)


@pytest.mark.parametrize("content", ["secrets_file: null\n", "nas: {port: 22}\n"])
def test_existing_custom_config_without_secrets_file_uses_its_folder(
    tmp_path: Path, content: str
) -> None:
    p = _paths(tmp_path)
    p["config"].parent.mkdir(parents=True)
    p["config"].write_text(content, encoding="utf-8")
    s = Scripted(["y", *_good_answers(p)], [SENTINEL])
    plan = setup_wizard.collect_interactive(p["config"], s.io())
    assert plan.settings["secrets_file"] == str(p["secrets"])
    assert plan.api_key == SENTINEL
    assert "sentinel" not in repr(plan)


def test_existing_default_config_without_secrets_file_keeps_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path.resolve() / "config.yaml"
    config.write_text("secrets_file: null\n", encoding="utf-8")
    monkeypatch.setattr(setup_wizard, "DEFAULT_CONFIG_PATH", config)
    settings = setup_wizard._starting_settings(config, Scripted([]).io())
    assert settings["secrets_file"] == str(DEFAULT_SECRETS_PATH)


def test_stored_key_replaced_after_yes(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    p["secrets"].parent.mkdir(parents=True)
    write_secrets_file(p["secrets"], "old-value")
    s = Scripted([*_good_answers(p), "y"], [SENTINEL])
    run_setup(p["config"], io=s.io())
    assert _read_secrets_file(p["secrets"]) == SENTINEL


def test_empty_or_multiline_secret_is_reasked(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    s = Scripted(_good_answers(p), ["", SENTINEL + "\nINJECTED=1", SENTINEL])
    run_setup(p["config"], io=s.io())
    assert len(s.secret_prompts) == 3
    assert SENTINEL not in s.text
    assert "INJECTED" not in p["secrets"].read_text(encoding="utf-8")
    assert _read_secrets_file(p["secrets"]) == SENTINEL


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt(), EOFError()])
@pytest.mark.parametrize("at_secret", [False, True])
def test_cancel_leaves_files_unchanged(
    tmp_path: Path, interrupt: BaseException, at_secret: bool
) -> None:
    p = _paths(tmp_path)
    p["config"].parent.mkdir(parents=True)
    p["config"].write_text("# original\n", encoding="utf-8")
    os.chmod(p["config"], 0o600)
    answers: list[str | BaseException] = ["y", *_good_answers(p)]
    secrets: list[str | BaseException] = []
    if at_secret:
        secrets = [interrupt]
    else:
        answers[3] = interrupt
    with pytest.raises(SetupCancelledError):
        run_setup(p["config"], io=Scripted(answers, secrets).io())
    assert p["config"].read_text(encoding="utf-8") == "# original\n"
    assert not p["secrets"].exists()
    assert sorted(x.name for x in p["config"].parent.iterdir()) == ["config.yaml"]


def test_non_interactive_without_answers_fails(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    s = Scripted([], [], interactive=False)
    with pytest.raises(CloudAlbumSyncError, match="interactive terminal"):
        run_setup(p["config"], io=s.io())
    assert s.prompts == [] and s.secret_prompts == []
    assert not p["config"].exists()


def test_cli_setup_without_tty_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: False)
    called: list[str] = []

    def fake_getpass(*args: Any, **kwargs: Any) -> str:
        called.append("x")
        return ""

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    rc = main(["--config", str(tmp_path / "config.yaml"), "setup"])
    assert rc == 1
    assert "interactive terminal" in capsys.readouterr().err
    assert called == []


def test_safe_getpass_treats_echo_warning_as_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getpass(prompt: str = "", stream: Any = None) -> str:
        warnings.warn("Can not control echo", getpass.GetPassWarning, stacklevel=2)
        return SENTINEL

    monkeypatch.setattr(getpass, "getpass", fake_getpass)
    with pytest.raises(CredentialError) as excinfo:
        setup_wizard.safe_getpass("key: ")
    assert "echo" in str(excinfo.value)
    assert SENTINEL not in str(excinfo.value)


def test_safe_getpass_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda prompt="", stream=None: "abc")
    assert setup_wizard.safe_getpass("key: ") == "abc"


def test_default_io_helpers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_wizard._print("hello")
    assert capsys.readouterr().out == "hello\n"
    assert isinstance(setup_wizard._stdin_is_tty(), bool)
    io = SetupIO()
    assert io.secret_fn is setup_wizard.safe_getpass


# --------------------------------------------------------------------------- answers mode


def test_answers_mode_with_env_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    s = Scripted([], [], interactive=False)
    assert run_setup(p["config"], answers_path=ans, io=s.io()) == 0
    assert s.prompts == [] and s.secret_prompts == []
    assert _mode(p["config"]) == 0o600
    assert _mode(p["secrets"]) == 0o600
    assert _read_secrets_file(p["secrets"]) == SENTINEL
    assert load_config(p["config"]).immich.external_root == "/ext/photos"


def test_answers_mode_uses_existing_secrets_file(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    p["secrets"].parent.mkdir(parents=True)
    write_secrets_file(p["secrets"], "stored-key")
    before = p["secrets"].read_bytes()
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    assert run_setup(p["config"], answers_path=ans, io=Scripted([]).io()) == 0
    assert p["secrets"].read_bytes() == before


def test_answers_mode_without_key_fails_before_writing(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    with pytest.raises(CredentialError, match=ENV_API_KEY):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert not p["config"].exists()


def test_answers_mode_env_key_vs_stored_key_requires_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    p["secrets"].parent.mkdir(parents=True)
    write_secrets_file(p["secrets"], "stored-key")
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    with pytest.raises(CloudAlbumSyncError, match="replace_existing") as excinfo:
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert SENTINEL not in str(excinfo.value)
    assert not p["config"].exists()
    assert _read_secrets_file(p["secrets"]) == "stored-key"

    ans2 = _write_answers(tmp_path / "a2.yaml", _answers_data(p, replace_existing=True))
    assert run_setup(p["config"], answers_path=ans2, io=Scripted([]).io()) == 0
    assert _read_secrets_file(p["secrets"]) == SENTINEL


def test_answers_mode_same_env_and_stored_key_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    p["secrets"].parent.mkdir(parents=True)
    write_secrets_file(p["secrets"], SENTINEL)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    assert run_setup(p["config"], answers_path=ans, io=Scripted([]).io()) == 0


def test_answers_mode_existing_config_requires_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    p["config"].parent.mkdir(parents=True)
    p["config"].write_text("# keep\n", encoding="utf-8")
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    with pytest.raises(CloudAlbumSyncError, match="replace_existing"):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert p["config"].read_text(encoding="utf-8") == "# keep\n"
    assert not p["secrets"].exists()


@pytest.mark.parametrize(
    "extra",
    [
        {"immich": {"url": "https://immich.lan.test", "api_key": SENTINEL}},
        {"CLOUDALBUMSYNC_IMMICH_API_KEY": SENTINEL},
        {"password": SENTINEL},
        {"nas": {"token": SENTINEL}},
    ],
)
def test_answers_secret_like_keys_rejected_without_value(
    tmp_path: Path, extra: dict[str, Any]
) -> None:
    p = _paths(tmp_path)
    data = _answers_data(p)
    for k, v in extra.items():
        if isinstance(v, dict):
            data[k] = {**data[k], **v}
        else:
            data[k] = v
    ans = _write_answers(tmp_path / "answers.yaml", data)
    s = Scripted([])
    with pytest.raises(ConfigError, match="secret") as excinfo:
        run_setup(p["config"], answers_path=ans, io=s.io())
    assert SENTINEL not in str(excinfo.value)
    assert SENTINEL not in s.text
    assert not p["config"].exists()


@pytest.mark.parametrize(
    "extra",
    [
        {"bogus": "unseen-value-1"},
        {"nas": {"host": "nas.lan.test", "shell": "unseen-value-1"}},
        {"spool": "unseen-value-1"},
        {7: "unseen-value-1"},
    ],
)
def test_answers_unknown_keys_rejected_without_value(tmp_path: Path, extra: dict[Any, Any]) -> None:
    p = _paths(tmp_path)
    data = _answers_data(p)
    data.update(extra)
    ans = _write_answers(tmp_path / "answers.yaml", data)
    with pytest.raises(ConfigError) as excinfo:
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert "unseen-value-1" not in str(excinfo.value)
    assert not p["config"].exists()


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("- a\n- b\n", "mapping"),
        ("{bad: [", "Invalid YAML"),
        ("immich_readonly_mount_confirmed: maybe\n", "boolean"),
    ],
)
def test_answers_file_shape_errors(tmp_path: Path, content: str, match: str) -> None:
    p = _paths(tmp_path)
    ans = tmp_path / "answers.yaml"
    ans.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())


def test_answers_invalid_value_and_placeholder_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    data = _answers_data(p)
    data["nas"] = {**data["nas"], "host": "nas.example.invalid"}
    ans = _write_answers(tmp_path / "answers.yaml", data)
    with pytest.raises(CloudAlbumSyncError, match=r"example\.invalid"):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    data = _answers_data(p)
    data["spool"] = {"dir": str(p["state"] / "x")}
    ans = _write_answers(tmp_path / "answers.yaml", data)
    with pytest.raises(CloudAlbumSyncError, match="disjoint"):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert not p["config"].exists()


def test_answers_mode_missing_values_use_placeholder_and_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    ans = _write_answers(tmp_path / "answers.yaml", {"state_dir": str(p["state"])})
    with pytest.raises(CloudAlbumSyncError, match=r"example\.invalid"):
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())


def test_answers_mode_readonly_not_confirmed_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    data = _answers_data(p)
    del data["immich_readonly_mount_confirmed"]
    ans = _write_answers(tmp_path / "answers.yaml", data)
    s = Scripted([])
    assert run_setup(p["config"], answers_path=ans, io=s.io()) == 0
    assert "WARNING" in "\n".join(s.lines)


def test_answers_mode_bad_env_key_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL + "\nX=1")
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    with pytest.raises(CredentialError) as excinfo:
        run_setup(p["config"], answers_path=ans, io=Scripted([]).io())
    assert SENTINEL not in str(excinfo.value)
    assert not p["config"].exists()


def test_cli_has_no_key_option() -> None:
    with pytest.raises(SystemExit):
        main(["setup", "--api-key", "x"])


# --------------------------------------------------------------------------- sentinel


def test_sentinel_never_leaks_interactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p = _paths(tmp_path)
    s = Scripted(_good_answers(p), [SENTINEL + "\r\nbad", SENTINEL])
    monkeypatch.setattr(setup_wizard, "SetupIO", lambda: s.io())
    rc = main(["--config", str(p["config"]), "setup"])
    assert rc == 0
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err
    assert SENTINEL not in s.text
    assert SENTINEL not in p["config"].read_text(encoding="utf-8")
    assert _read_secrets_file(p["secrets"]) == SENTINEL


def test_sentinel_never_leaks_answers_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p = _paths(tmp_path)
    monkeypatch.setenv(ENV_API_KEY, SENTINEL)
    monkeypatch.setattr(setup_wizard, "_stdin_is_tty", lambda: False)
    ans = _write_answers(tmp_path / "answers.yaml", _answers_data(p))
    assert main(["--config", str(p["config"]), "setup", "--answers", str(ans)]) == 0
    # Failure path: secret-like key in answers file plus a stored-key conflict.
    bad = _write_answers(tmp_path / "bad.yaml", _answers_data(p, api_key=SENTINEL))
    assert main(["--config", str(p["config"]), "setup", "--answers", str(bad)]) == 1
    captured = capsys.readouterr()
    assert SENTINEL not in captured.out
    assert SENTINEL not in captured.err
    assert SENTINEL not in p["config"].read_text(encoding="utf-8")
    assert _mode(p["config"]) == 0o600
    assert _mode(p["secrets"]) == 0o600


def test_sentinel_absent_from_exception_text(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    for bad in (SENTINEL + "\n", "\n" + SENTINEL, SENTINEL + "\x00", '"' + SENTINEL + '"'):
        with pytest.raises(CredentialError) as excinfo:
            validate_api_key_value(bad)
        assert SENTINEL not in str(excinfo.value)
        assert SENTINEL not in repr(excinfo.value)
        with pytest.raises(CredentialError) as excinfo:
            write_secrets_file(p["secrets"], bad)
        assert SENTINEL not in str(excinfo.value)
    assert not p["secrets"].exists()


# --------------------------------------------------------------------------- credentials


def test_write_secrets_file_preserves_other_lines(tmp_path: Path) -> None:
    target = tmp_path / "cfg" / "secrets.env"
    target.parent.mkdir()
    target.write_text(
        f"# comment\nOTHER=1\n{ENV_API_KEY}=old\nEXTRA='two'\n{ENV_API_KEY}=dupe\n",
        encoding="utf-8",
    )
    os.chmod(target, 0o600)
    write_secrets_file(target, SENTINEL)
    text = target.read_text(encoding="utf-8")
    assert text == f"# comment\nOTHER=1\n{ENV_API_KEY}={SENTINEL}\nEXTRA='two'\n"
    assert _mode(target) == 0o600
    assert _read_secrets_file(target) == SENTINEL
    assert _read_secrets_file(target, "OTHER") == "1"


def test_write_secrets_file_appends_and_creates(tmp_path: Path) -> None:
    target = tmp_path / "new" / "secrets.env"
    write_secrets_file(target, "k1 with space")
    assert _mode(target) == 0o600
    assert _mode(target.parent) == 0o700
    assert read_stored_api_key(target) == "k1 with space"
    target.write_text("OTHER=1", encoding="utf-8")  # no trailing newline
    write_secrets_file(target, "k2")
    assert target.read_text(encoding="utf-8") == f"OTHER=1\n{ENV_API_KEY}=k2\n"


def test_write_secrets_file_refuses_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.env"
    real.write_text("X=1\n", encoding="utf-8")
    link = tmp_path / "secrets.env"
    link.symlink_to(real)
    with pytest.raises(CloudAlbumSyncError):
        write_secrets_file(link, "k")
    assert real.read_text(encoding="utf-8") == "X=1\n"


def test_read_stored_api_key_missing(tmp_path: Path) -> None:
    assert read_stored_api_key(tmp_path / "none.env") is None
    assert read_stored_api_key(None) is None


@pytest.mark.parametrize("value", ["a b", "abc-123_XYZ", "x#y", "a'b"])
def test_api_key_round_trips_exactly(tmp_path: Path, value: str) -> None:
    target = tmp_path / "secrets.env"
    assert validate_api_key_value(value) == value
    write_secrets_file(target, value)
    assert _read_secrets_file(target) == value


@pytest.mark.parametrize("value", ["", "  ", " lead", "trail ", "'q", 'q"', "a\rb", "a\x1bb"])
def test_api_key_rejects_non_round_trippable(value: str) -> None:
    with pytest.raises(CredentialError):
        validate_api_key_value(value)


# --------------------------------------------------------------------------- config helpers


def test_render_config_round_trips_and_uses_safe_dump(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    settings = starter_settings()
    settings["state_dir"] = str(p["state"])
    settings["spool"]["dir"] = str(p["spool"])
    settings["photos"]["library_path"] = str(p["library"])
    settings["nas"]["host"] = "nas: {evil}\nimmich:"
    with pytest.raises(CloudAlbumSyncError):
        validate_settings(settings, p["config"])
    settings["nas"]["host"] = "nas.lan.test"
    settings["immich"]["url"] = "https://immich.lan.test"
    validate_settings(settings, p["config"])
    text = render_config(settings)
    assert text.startswith("#")
    assert yaml.safe_load(text) == settings


def test_validate_settings_rejects_placeholder_and_bad_values(tmp_path: Path) -> None:
    p = _paths(tmp_path)
    settings = starter_settings()
    with pytest.raises(ConfigError, match=r"example\.invalid"):
        validate_settings(settings, p["config"])
    settings["nas"]["host"] = "nas.lan.test"
    with pytest.raises(ConfigError, match=r"example\.invalid"):
        validate_settings(settings, p["config"])
    settings["immich"]["url"] = "https://immich.lan.test"
    settings["nas"]["port"] = "x"
    with pytest.raises(ConfigError, match="Invalid value"):
        validate_settings(settings, p["config"])


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("nas.port", "  443 ", 443),
        ("nas.host", "NAS.lan.test", "NAS.lan.test"),
        ("immich.url", "https://immich.lan.test/", "https://immich.lan.test"),
        ("nas.remote_path", "/a/b", "/a/b"),
    ],
)
def test_validate_setup_field_normalizes(key: str, value: str, expected: Any) -> None:
    assert validate_setup_field(key, value, starter_settings()) == expected


def test_validate_setup_field_unknown_key() -> None:
    with pytest.raises(ConfigError, match="Unknown"):
        validate_setup_field("nope", "x", {})


def test_cas_init_still_writes_starter(tmp_path: Path) -> None:
    target = tmp_path / "init" / "config.yaml"
    assert main(["init", "--output", str(target)]) == 0
    assert _mode(target) == 0o600
    assert "nas.example.invalid" in target.read_text(encoding="utf-8")


def test_answers_reject_non_scalar_values(tmp_path: Path) -> None:
    answers = tmp_path / "a.yaml"
    answers.write_text("state_dir: true\n")
    with pytest.raises(ConfigError):
        setup_wizard.collect_from_answers(tmp_path / "cfg" / "config.yaml", answers, SetupIO(), {})
