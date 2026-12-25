"""Guided `cas setup`: collect answers, check them live, then write config and secrets files.

Neither file is written until every answer (and the API key) has been collected, the whole
configuration validates, and the live NAS and Immich checks passed or the user chose to save
anyway. The checks can add one confirmed NAS host key to `known_hosts` before that.

After writing, setup runs the doctor report and a sync dry run (both passed in by `cli.py`, which
imports this module). Only when both pass can it install the LaunchAgents or link the SwiftBar
plugin. Nothing after the write removes the files.
"""

from __future__ import annotations

import getpass
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import urllib.parse
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import yaml

from . import swiftbar_link
from ._safe_io import PinnedDir
from .canary import detect_system_photo_library
from .config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_SECRETS_PATH,
    SETUP_FIELD_KEYS,
    is_placeholder_host,
    load_config,
    render_config,
    starter_settings,
    validate_settings,
    validate_setup_field,
)
from .credentials import (
    ENV_API_KEY,
    read_stored_api_key,
    resolve_immich_api_key,
    validate_api_key_value,
    write_secrets_file,
)
from .exceptions import (
    CanaryFailedError,
    CloudAlbumSyncError,
    ConfigError,
    CredentialError,
    ImmichApiError,
    LockHeldError,
    SystemLibraryMismatchError,
    TCCPermissionError,
    TransferError,
)
from .launchd import FLUSH_LABEL, SYNC_LABEL, install_and_record_identity
from .models import AppConfig
from .sanitizers import redact_sensitive_text, terminal_safe_text
from .setup_checks import (
    HostKeyMismatchError,
    SetupCheckError,
    check_immich_path,
    check_nas,
    ssh_config_port,
)
from .tcc_identity import REGRANT_STEPS, check_identity

_T = TypeVar("_T")

FIELD_LABELS: dict[str, str] = {
    "photos.library_path": "Photos library path",
    "state_dir": "State directory (state_dir)",
    "spool.dir": "Local export spool directory (spool.dir)",
    "nas.host": "NAS host or SSH alias",
    "nas.user": "NAS user (SSH login)",
    "nas.port": "NAS port (SSH)",
    "nas.remote_path": "NAS remote path",
    "immich.url": "Immich URL",
    "immich.external_root": "Immich external library path inside the container (external_root)",
}
NAS_CHECK_KEYS = ("photos.library_path", "nas.host", "nas.user", "nas.port", "nas.remote_path")
IMMICH_CHECK_KEYS = ("immich.url", "immich.external_root")
CANCELLED_BEFORE_CHECKS = "Setup cancelled; no files were changed."
CANCELLED_DURING_CHECKS = (
    "Setup cancelled; no configuration or API key was written. "
    "A NAS host key that you confirmed stays in known_hosts."
)
CANCELLED_AFTER_WRITE = "Setup stopped. The configuration and API key files were kept."
ANSWER_CONTROL_KEYS = frozenset(
    {
        "replace_existing",
        "immich_readonly_mount_confirmed",
        "install_launch_agents",
        "swiftbar_plugin_dir",
        "swiftbar_replace_existing",
    }
)
_SECRET_LIKE_KEY_RE = re.compile(r"key|secret|token|passw|pwd|credential|auth", re.IGNORECASE)
_DISPLAYABLE_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class SetupCancelledError(CloudAlbumSyncError):
    """The user cancelled or declined; the message says which files were changed."""


def _print(text: str) -> None:
    print(text)


def _stdin_is_tty() -> bool:
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _is_interactive() -> bool:
    return _stdin_is_tty()


def safe_getpass(prompt: str) -> str:
    """Read a secret without echo; refuse to fall back to echoed input."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise CredentialError(
                "Cannot turn off echo on this terminal, so the API key was not read. "
                f"Run 'cas setup' in Terminal, or set {ENV_API_KEY} and use "
                "'cas setup --answers FILE'."
            ) from None


@dataclass(frozen=True)
class SetupIO:
    """Injectable prompt, secret prompt, output, and terminal-detection functions."""

    input_fn: Callable[[str], str] = input
    secret_fn: Callable[[str], str] = safe_getpass
    output_fn: Callable[[str], None] = _print
    is_interactive: Callable[[], bool] = _is_interactive


@dataclass
class SetupPlan:
    """Collected answers waiting to be validated and written."""

    settings: dict[str, Any]
    config_path: Path
    api_key: str | None = field(default=None, repr=False)
    readonly_confirmed: bool = False
    environ: Mapping[str, str] | None = field(default=None, repr=False)
    # Set only by an answers file; interactive setup asks after the dry run.
    install_agents: bool = False
    swiftbar_dir: Path | None = None
    swiftbar_replace: bool = False


@dataclass(frozen=True)
class FinalChecks:
    """The doctor report and the dry-run phase results, supplied by `cli.py`."""

    doctor: Callable[[AppConfig], dict[str, Any]]
    dry_run: Callable[[AppConfig], dict[str, dict[str, Any]]]


# --------------------------------------------------------------------------- helpers


def _normalize_path(path: Path) -> Path:
    expanded = path.expanduser()
    return expanded.parent.resolve() / expanded.name


def _get(settings: Mapping[str, Any], key: str) -> Any:
    cur: Any = settings
    for part in key.split("."):
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(part)
    return cur


def _set(settings: dict[str, Any], key: str, value: Any) -> None:
    *parents, leaf = key.split(".")
    cur = settings
    for part in parents:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[leaf] = value


def _cancellable(fn: Callable[[], _T], message: str = CANCELLED_BEFORE_CHECKS) -> _T:
    try:
        return fn()
    except (KeyboardInterrupt, EOFError):
        raise SetupCancelledError(message) from None


def _read_existing_settings(path: Path) -> dict[str, Any] | None:
    try:
        with PinnedDir(path.parent) as pinned:
            data = yaml.safe_load(pinned.read_text(path.name))
    except (CloudAlbumSyncError, OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def _default_secrets_file(config_path: Path) -> str:
    """Keep a custom config's secrets next to it, away from the default installation's file."""
    if config_path == _normalize_path(DEFAULT_CONFIG_PATH):
        return str(DEFAULT_SECRETS_PATH)
    return str(config_path.parent / "secrets.env")


def _drop_explicit_writeback_true(settings: dict[str, Any]) -> None:
    """Drop the `true` older starter configs always wrote, so the library decides the default."""
    photos = settings.get("photos")
    if isinstance(photos, dict) and photos.get("writeback_enabled") is True:
        del photos["writeback_enabled"]


def _starting_settings(config_path: Path, io: SetupIO) -> dict[str, Any]:
    if os.path.lexists(config_path):
        existing = _read_existing_settings(config_path)
        if existing is not None:
            if not existing.get("secrets_file"):
                existing["secrets_file"] = _default_secrets_file(config_path)
            _drop_explicit_writeback_true(existing)
            return existing
        io.output_fn("Note: the existing configuration could not be read; using starter defaults.")
    settings = starter_settings()
    detected = detect_system_photo_library()
    if detected is not None:
        _set(settings, "photos.library_path", str(detected))
    if config_path != _normalize_path(DEFAULT_CONFIG_PATH):
        settings["secrets_file"] = _default_secrets_file(config_path)
    return settings


def _display_default(key: str, value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)) or str(value).strip() == "":
        return None
    text = str(value).strip()
    if key == "nas.host" and is_placeholder_host(text):
        return None
    if key == "immich.url" and is_placeholder_host(urllib.parse.urlsplit(text).hostname or ""):
        return None
    return text


def _readonly_warning(settings: Mapping[str, Any]) -> str:
    remote = _get(settings, "nas.remote_path") or "/path/on/nas"
    root = _get(settings, "immich.external_root") or "/usr/src/app/external/photos"
    return (
        "WARNING: the NAS folder must be mounted read-only (:ro) in Immich.\n"
        "  Risk: if Immich can write there it may add XMP sidecars or change and delete\n"
        "  originals. CloudAlbumSync then sees those edits as new changes (sidecar\n"
        "  ping-pong), and your NAS copy of the photos can be damaged.\n"
        "  Fix: in Immich's docker-compose.yml, end the external library volume with :ro,\n"
        f"    - {remote}:{root}:ro\n"
        "  then restart Immich (for example: docker compose up -d)."
    )


# --------------------------------------------------------------------------- interactive


def _ask_yes_no(io: SetupIO, question: str, *, default: bool = False) -> bool:
    suffix = " [Y/n]: " if default else " [y/N]: "
    while True:
        answer = io.input_fn(question + suffix).strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        io.output_fn("  Please answer yes or no.")


def _ask_field(io: SetupIO, settings: Mapping[str, Any], key: str) -> Any:
    default = _display_default(key, _get(settings, key))
    label = FIELD_LABELS[key]
    shown = terminal_safe_text(default) if default is not None else None
    prompt = f"{label} [{shown}]: " if shown is not None else f"{label}: "
    while True:
        answer = io.input_fn(prompt).strip() or default
        if answer is None:
            io.output_fn("  A value is required.")
            continue
        try:
            return validate_setup_field(key, answer, settings)
        except CloudAlbumSyncError as exc:
            io.output_fn(f"  Invalid answer: {terminal_safe_text(exc)}")
            io.output_fn("  Please try again.")


def _offer_ssh_config_port(io: SetupIO, settings: dict[str, Any]) -> None:
    """Make a port set in the user's SSH configuration the default for `nas.port`."""
    port = ssh_config_port(str(_get(settings, "nas.host")), str(_get(settings, "nas.user")))
    if port is not None and port != _get(settings, "nas.port"):
        io.output_fn(f"Your SSH configuration uses port {port} for this host.")
        _set(settings, "nas.port", port)


def _ask_fields(io: SetupIO, settings: dict[str, Any], keys: Iterable[str]) -> None:
    previous_host = _get(settings, "nas.host")
    for key in keys:
        # Keep a port the user already chose for this same host.
        if key == "nas.port" and (
            _get(settings, "nas.host") != previous_host or _get(settings, key) in (None, 22)
        ):
            _offer_ssh_config_port(io, settings)
        _set(settings, key, _ask_field(io, settings, key))


def _ask_api_key(io: SetupIO) -> str:
    while True:
        value = io.secret_fn("Immich API key (input hidden): ").strip()
        try:
            return validate_api_key_value(value)
        except CredentialError as exc:
            io.output_fn(f"  {exc}. Please try again.")


def _secrets_path(cfg: AppConfig) -> Path:
    if cfg.secrets_file is None:
        raise ConfigError("secrets_file must be set so the API key can be stored")
    return cfg.secrets_file


def collect_interactive(config_path: Path, io: SetupIO) -> SetupPlan:
    """Prompt for every setting and the API key; writes nothing."""
    if os.path.lexists(config_path) and not _ask_yes_no(
        io, f"A configuration already exists at {config_path}. Replace it?"
    ):
        raise SetupCancelledError("Existing configuration left unchanged; no files were changed.")
    settings = _starting_settings(config_path, io)
    io.output_fn("Press Enter to keep the value shown in [brackets].")
    _ask_fields(io, settings, SETUP_FIELD_KEYS)
    readonly = _ask_yes_no(io, "Is the NAS folder mounted read-only (:ro) in Immich?")
    if not readonly:
        io.output_fn(_readonly_warning(settings))
    cfg = validate_settings(settings, config_path)
    plan = SetupPlan(settings=settings, config_path=config_path, readonly_confirmed=readonly)
    if cfg.immich.mode != "immich_api":
        return plan
    secrets_path = _secrets_path(cfg)
    if read_stored_api_key(secrets_path) is None or _ask_yes_no(
        io, f"An Immich API key is already stored in {secrets_path}. Replace it?"
    ):
        plan.api_key = _ask_api_key(io)
    return plan


# --------------------------------------------------------------------------- answers file


def _key_label(key: str) -> str:
    return key if _DISPLAYABLE_KEY_RE.fullmatch(key) else "<unprintable key>"


def _iter_keys(mapping: Mapping[Any, Any], prefix: str = "") -> Iterator[str]:
    for key, value in mapping.items():
        if not isinstance(key, str):
            raise ConfigError("Answers file keys must be text")
        dotted = f"{prefix}{key}"
        yield dotted
        if isinstance(value, Mapping):
            yield from _iter_keys(value, dotted + ".")


def _check_answer_keys(answers: Mapping[Any, Any]) -> None:
    """Reject secret-like and unknown keys; error messages never include values."""
    keys = list(_iter_keys(answers))
    for dotted in keys:
        if _SECRET_LIKE_KEY_RE.search(dotted):
            raise ConfigError(
                f"Refusing secret-like key {_key_label(dotted)!r} in the answers file. "
                f"The API key is read only from {ENV_API_KEY} or the secrets file."
            )
    sections = {key.split(".", 1)[0] for key in SETUP_FIELD_KEYS if "." in key}
    for dotted in keys:
        if dotted in sections:
            if not isinstance(answers[dotted], Mapping):
                raise ConfigError(f"Answers file section {dotted!r} must be a mapping")
            continue
        if dotted not in SETUP_FIELD_KEYS and dotted not in ANSWER_CONTROL_KEYS:
            raise ConfigError(f"Unknown key {_key_label(dotted)!r} in the answers file")


def _load_answers(path: Path) -> dict[str, Any]:
    target = _normalize_path(path)
    try:
        with PinnedDir(target.parent) as pinned:
            text = pinned.read_text(target.name)
    except OSError as exc:
        raise ConfigError(f"Cannot read answers file {target}: {exc.strerror}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        # The parser message can quote file content (possibly a secret), so omit it.
        raise ConfigError(f"Invalid YAML in answers file {target}") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"Answers file {target} must be a YAML mapping")
    _check_answer_keys(data)
    return data


def _answer_bool(answers: Mapping[str, Any], key: str) -> bool:
    value = answers.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError(f"{key} in the answers file must be a YAML boolean (true/false)")
    return value


def _plugin_folder(text: str) -> Path | None:
    """Return the existing folder named by an absolute or `~` path, else None."""
    try:
        path = Path(text).expanduser()
        return path.resolve() if path.is_absolute() and path.is_dir() else None
    except (OSError, RuntimeError, ValueError):
        return None


def _answer_plugin_folder(answers: Mapping[str, Any]) -> Path | None:
    value = answers.get("swiftbar_plugin_dir")
    if value is None:
        return None
    folder = _plugin_folder(value) if isinstance(value, str) else None
    if folder is None:
        raise ConfigError(
            "swiftbar_plugin_dir in the answers file must be the absolute path of an "
            "existing folder"
        )
    return folder


def _api_key_from_environment(
    environ: Mapping[str, str], secrets_path: Path, *, replace: bool
) -> str | None:
    env_key = environ.get(ENV_API_KEY, "").strip()
    stored = read_stored_api_key(secrets_path)
    if not env_key:
        if stored is None:
            raise CredentialError(
                f"No Immich API key found. Set {ENV_API_KEY} or store the key in "
                f"{secrets_path} (mode 0600) before running 'cas setup --answers'."
            )
        return None
    validate_api_key_value(env_key)
    if stored is None:
        return env_key
    if stored == env_key:
        return None
    if not replace:
        raise CredentialError(
            f"A different API key is already stored in {secrets_path}. Set "
            "replace_existing: true in the answers file to replace it."
        )
    return env_key


def collect_from_answers(
    config_path: Path, answers_path: Path, io: SetupIO, environ: Mapping[str, str]
) -> SetupPlan:
    """Read settings from an answers file without prompting; writes nothing."""
    answers = _load_answers(answers_path)
    replace = _answer_bool(answers, "replace_existing")
    readonly = _answer_bool(answers, "immich_readonly_mount_confirmed")
    install_agents = _answer_bool(answers, "install_launch_agents")
    swiftbar_replace = _answer_bool(answers, "swiftbar_replace_existing")
    swiftbar_dir = _answer_plugin_folder(answers)
    if os.path.lexists(config_path) and not replace:
        raise ConfigError(
            f"A configuration already exists at {config_path}. Set replace_existing: true "
            "in the answers file to replace it."
        )
    settings = _starting_settings(config_path, io)
    for key in SETUP_FIELD_KEYS:
        raw = _get(answers, key)
        if raw is not None:
            if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
                raise ConfigError(f"Answer '{key}' must be a plain text or number value.")
            _set(settings, key, validate_setup_field(key, str(raw), settings))
    cfg = validate_settings(settings, config_path)
    if not readonly:
        io.output_fn(_readonly_warning(settings))
    plan = SetupPlan(
        settings=settings,
        config_path=config_path,
        readonly_confirmed=readonly,
        install_agents=install_agents,
        swiftbar_dir=swiftbar_dir,
        swiftbar_replace=swiftbar_replace,
    )
    if cfg.immich.mode == "immich_api":
        plan.api_key = _api_key_from_environment(environ, _secrets_path(cfg), replace=replace)
    return plan


# --------------------------------------------------------------------------- live checks


def _edit_settings(plan: SetupPlan, io: SetupIO, keys: tuple[str, ...]) -> None:
    """Re-ask `keys` with the current values as defaults until the whole plan validates."""
    io.output_fn("Press Enter to keep the value shown in [brackets].")
    while True:
        _ask_fields(io, plan.settings, keys)
        try:
            validate_settings(plan.settings, plan.config_path)
        except CloudAlbumSyncError as exc:
            io.output_fn(f"  Invalid answers: {terminal_safe_text(exc)}")
            continue
        if keys == IMMICH_CHECK_KEYS and _ask_yes_no(io, "Enter a different Immich API key?"):
            plan.api_key = _ask_api_key(io)
        return


def _ask_failure_action(io: SetupIO) -> str:
    actions = ("edit", "retry", "save", "cancel")
    while True:
        answer = io.input_fn("[e]dit these settings, [r]etry, [s]ave anyway, or [c]ancel? ").strip()
        for action in actions:
            if answer.lower() in (action, action[0]):
                return action
        io.output_fn("  Please answer edit, retry, save or cancel.")


def _check_until_accepted(
    plan: SetupPlan, io: SetupIO, check: Callable[[AppConfig], None], keys: tuple[str, ...]
) -> None:
    """Repeat `check` until it passes or the user saves anyway; cancelling raises."""
    while True:
        try:
            check(validate_settings(plan.settings, plan.config_path))
            return
        except HostKeyMismatchError:
            raise  # A conflicting host key always stops setup.
        except CloudAlbumSyncError as exc:
            # SetupCheckError text is sanitized already and may span several lines.
            text = str(exc) if isinstance(exc, SetupCheckError) else terminal_safe_text(exc)
            io.output_fn(f"Check failed: {text}")
        action = _ask_failure_action(io)
        if action == "cancel":
            raise SetupCancelledError(CANCELLED_DURING_CHECKS)
        if action == "edit":
            _edit_settings(plan, io, keys)
        elif action == "save" and _ask_yes_no(
            io, "Save these settings even though the check failed?"
        ):
            return


def _check_immich(plan: SetupPlan, cfg: AppConfig, io: SetupIO) -> None:
    api_key = plan.api_key or read_stored_api_key(_secrets_path(cfg))
    if api_key is None and plan.environ is not None:
        api_key = plan.environ.get(ENV_API_KEY, "").strip() or None
    if api_key is None:
        api_key = resolve_immich_api_key(
            secrets_file=_secrets_path(cfg), credential_helper=cfg.immich.credential_helper
        )
    if api_key is None:
        raise SetupCheckError("The Immich check needs an API key, but none is stored.")
    result = check_immich_path(cfg, api_key)
    if result.status == "mismatch":
        raise SetupCheckError(result.message)
    io.output_fn(result.message)


def run_live_checks(plan: SetupPlan, io: SetupIO, *, interactive: bool) -> None:
    """Check the NAS and Immich settings before anything is written.

    Unattended setup never prompts: the first failed check or mismatch raises.
    """
    confirm = io.input_fn if interactive else None

    def nas(cfg: AppConfig) -> None:
        check_nas(cfg, io.output_fn, confirm)

    def immich(cfg: AppConfig) -> None:
        if cfg.immich.mode == "immich_api":
            _check_immich(plan, cfg, io)

    io.output_fn("Checking the NAS and Immich settings...")
    if interactive:
        _check_until_accepted(plan, io, nas, NAS_CHECK_KEYS)
        _check_until_accepted(plan, io, immich, IMMICH_CHECK_KEYS)
        return
    cfg = validate_settings(plan.settings, plan.config_path)
    nas(cfg)
    immich(cfg)


# --------------------------------------------------------------------------- write


def write_setup(plan: SetupPlan, io: SetupIO) -> AppConfig:
    """Validate the whole plan, then write config (0600) and, if needed, the secrets file."""
    cfg = validate_settings(plan.settings, plan.config_path)
    target = plan.config_path
    if plan.api_key is not None:
        secrets_path = write_secrets_file(_secrets_path(cfg), plan.api_key)
        io.output_fn(f"Stored the Immich API key in {secrets_path} (mode 0600).")
    with PinnedDir(target.parent, create=True, mode=0o700) as pinned:
        pinned.write_atomic(target.name, render_config(plan.settings), mode=0o600)
    io.output_fn(f"Wrote {target} (mode 0600).")
    return load_config(target)


# --------------------------------------------------------------------------- final checks

_RERUN_FIX = "Correct the problem, then run 'cas sync --dry-run' to test again."
_DOCTOR_FIXES = {
    "osxphotos_version": (
        "Run 'pipx install osxphotos', or 'pipx upgrade osxphotos' if it is already installed."
    ),
    "photos_sqlite": (
        "Check photos.library_path. If access was denied, open System Settings > Privacy & "
        "Security > Full Disk Access, allow your terminal app, then reopen it."
    ),
}
# The first matching class wins, so subclasses come before their base class.
_DRY_RUN_FIXES: tuple[tuple[type[Exception], str], ...] = (
    (
        TCCPermissionError,
        "Open System Settings > Privacy & Security, allow your terminal app under Full Disk "
        "Access, and allow it to control Photos under Automation.",
    ),
    (
        SystemLibraryMismatchError,
        "Set photos.library_path to the System Photo Library, or set photos.writeback_enabled "
        "to false.",
    ),
    (CanaryFailedError, "Run 'cas doctor --redact' and correct each ERROR."),
    (TransferError, "Check the NAS settings, the SSH key login and the remote folder."),
    (ImmichApiError, "Check that Immich is running, and check immich.url and the API key."),
    (CredentialError, f"Store {ENV_API_KEY} in the secrets file (mode 0600)."),
    (LockHeldError, "Wait for the other CloudAlbumSync run to finish."),
)
_EXPORT_FIXES = {
    "paused_disk_guard": "Free some disk space, or change spool.free_min_gb or spool.max_gb.",
    "paused_offline": "Check the internet connection; iCloud could not be reached.",
    "capped_runtime": "Raise spool.max_runtime_seconds; the library needs more time.",
    "exhausted_attempts": "Run 'cas problems list' to see the photos that stalled.",
}


def _safe(value: object) -> str:
    return redact_sensitive_text(terminal_safe_text(value))


def _doctor_warning(name: str, value: Mapping[str, Any]) -> list[str]:
    """Lines for a structured doctor check that needs attention, else nothing."""
    if value.get("status") != "WARN" and not value.get("error"):
        return []
    text = value.get("summary") or value.get("reason") or value.get("error")
    return [
        f"  WARN {name}: {terminal_safe_text(text)}",
        *(f"    - {terminal_safe_text(step)}" for step in value.get("steps", ())),
    ]


def _show_doctor(report: Mapping[str, Any], io: SetupIO) -> bool:
    """Show each problem in the redacted report; only an `ERROR` check returns False."""
    errors: list[str] = []
    warnings_shown: list[str] = []
    count = 0
    for name, value in report["checks"].items():
        if isinstance(value, str) and value.startswith("ERROR"):
            detail = terminal_safe_text(value.removeprefix("ERROR").removeprefix(":").strip())
            fix = _DOCTOR_FIXES.get(name, "Run 'cas doctor --redact' for the full report.")
            errors += [f"  ERROR {name}: {detail}", f"    Fix: {fix}"]
        elif isinstance(value, Mapping) and (lines := _doctor_warning(name, value)):
            warnings_shown += lines
            count += 1
    for layer in report["layers"]:
        if layer["status"] != "ok":
            warnings_shown.append(
                f"  WARN {layer['layer']}: {terminal_safe_text(layer['summary'])}"
            )
            count += 1
    result = "FAILED" if errors else "ok"
    io.output_fn(f"Doctor: {result}" + (f" with {count} warning(s)" if count else ""))
    for line in (*errors, *warnings_shown):
        io.output_fn(line)
    return not errors


def _doctor_failed(io: SetupIO, reason: object) -> bool:
    io.output_fn(f"Doctor: FAILED: {_safe(reason)}")
    io.output_fn("    Fix: Run 'cas doctor --redact' for the full report.")
    return False


def _dry_run_failed(io: SetupIO, reason: object, fix: str) -> bool:
    io.output_fn(f"Dry run: FAILED: {_safe(reason)}")
    io.output_fn(f"    Fix: {fix}")
    return False


def _run_dry_run(cfg: AppConfig, checks: FinalChecks, io: SetupIO) -> bool:
    """Run the dry run and show a short result; an export that did not finish is a failure."""
    io.output_fn("Starting a dry run. No photos are copied. A large library can take a while.")
    if cfg.immich.mode != "disabled" and cfg.photos.writeback_enabled:
        io.output_fn(
            "macOS may ask whether your terminal app may control Photos. Choose Allow: metadata "
            "write-back needs it."
        )
    try:
        phases = checks.dry_run(cfg)
    except (CloudAlbumSyncError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
        fix = next((text for kind, text in _DRY_RUN_FIXES if isinstance(exc, kind)), _RERUN_FIX)
        return _dry_run_failed(io, exc, fix)
    spool = phases.get("spool")
    if not isinstance(spool, Mapping):
        return _dry_run_failed(io, "the export check did not return a result", _RERUN_FIX)
    status = str(spool.get("status", ""))
    if status != "ok":
        reason = f"the export check stopped ({status}): {spool.get('detail', '')}"
        return _dry_run_failed(io, reason, _EXPORT_FIXES.get(status, _RERUN_FIX))
    transfer, bridge = phases.get("transfer"), phases.get("bridge")
    if not isinstance(transfer, Mapping) or not isinstance(bridge, Mapping):
        return _dry_run_failed(io, "the dry run stopped before all phases finished", _RERUN_FIX)
    io.output_fn(
        f"Dry run: ok (export checked; {transfer['files_transferred']} file(s) waiting for the "
        f"NAS; {bridge['ops_planned']} change(s) planned for Photos)"
    )
    for warning in bridge["warnings"]:
        io.output_fn(f"  WARN: {_safe(warning)}")
    return True


# --------------------------------------------------------------------------- offers


def _explain_scheduling(cfg: AppConfig, io: SetupIO) -> None:
    current = check_identity(cfg.state_dir).current
    binaries = current.binaries if current else (str(Path(sys.executable).resolve()),)
    io.output_fn(
        "The LaunchAgents sync every night and retry the NAS every 30 minutes. They replace any "
        "CloudAlbumSync LaunchAgents that are already installed."
    )
    io.output_fn(
        "This dry run used your terminal's permissions. It does not prove that the scheduled "
        "runs have their own. They run with:"
    )
    for path in binaries:
        io.output_fn(f"  {terminal_safe_text(path)}")
    for step in REGRANT_STEPS:
        io.output_fn(f"  - {step}")


def _install_agents(cfg: AppConfig, io: SetupIO) -> bool:
    try:
        written, messages = install_and_record_identity(cfg.state_dir, config_path=cfg.config_path)
    except (CloudAlbumSyncError, OSError, subprocess.SubprocessError) as exc:
        io.output_fn(f"The LaunchAgents were not installed: {terminal_safe_text(exc)}")
        io.output_fn("    Fix: correct the problem, then run 'cas launchd install'.")
        return False
    for line in (*(f"Installed {path}" for path in written), *messages):
        io.output_fn(line)
    io.output_fn(
        "Setup did not check that macOS loaded them. To check, run "
        f"'launchctl list {SYNC_LABEL}' and 'launchctl list {FLUSH_LABEL}'."
    )
    return True


def _offer_agents(plan: SetupPlan, cfg: AppConfig, io: SetupIO, *, interactive: bool) -> bool:
    if not interactive and not plan.install_agents:
        return True
    _explain_scheduling(cfg, io)
    if interactive and not _ask_yes_no(io, "Install the LaunchAgents now?"):
        io.output_fn("Not scheduled. Run 'cas launchd install' when you are ready.")
        return True
    return _install_agents(cfg, io)


def _ask_plugin_folder(io: SetupIO) -> Path | None:
    while True:
        answer = io.input_fn("SwiftBar plugin folder (press Enter to skip): ").strip()
        if not answer:
            return None
        folder = _plugin_folder(answer)
        if folder is not None:
            return folder
        io.output_fn("  That is not an existing folder. Enter its full path.")


def _may_replace(plan: SetupPlan, io: SetupIO, link: Path, *, interactive: bool) -> bool:
    if interactive:
        return _ask_yes_no(io, f"{terminal_safe_text(link)} already exists. Replace it?")
    if not plan.swiftbar_replace:
        io.output_fn(
            f"{terminal_safe_text(link)} already exists and was not changed. Set "
            "swiftbar_replace_existing: true in the answers file to replace it."
        )
    return plan.swiftbar_replace


def _link_swiftbar(plan: SetupPlan, io: SetupIO, folder: Path, *, interactive: bool) -> bool:
    """Link the plugin; False means the requested link was not made (a declined replace is fine)."""
    link = folder / swiftbar_link.PLUGIN_NAME
    try:
        source = swiftbar_link.plugin_source()
        if swiftbar_link.is_linked(source, folder):
            io.output_fn(f"The SwiftBar plugin is already linked at {link}.")
        else:
            replace = os.path.lexists(link)
            if replace and not _may_replace(plan, io, link, interactive=interactive):
                return interactive
            swiftbar_link.link_plugin(source, folder, replace=replace)
            io.output_fn(f"Linked {link} to {source}.")
    except (CloudAlbumSyncError, OSError) as exc:
        io.output_fn(f"The SwiftBar plugin was not linked: {terminal_safe_text(exc)}")
        return False
    if not swiftbar_link.is_executable(source):
        io.output_fn("  The plugin file is not executable, so SwiftBar may not run it. Run:")
        io.output_fn(f"    chmod +x {shlex.quote(str(source))}")
    return True


def _offer_swiftbar(plan: SetupPlan, io: SetupIO, *, interactive: bool) -> bool:
    folder = plan.swiftbar_dir
    if interactive and _ask_yes_no(io, "Link the SwiftBar plugin into a folder you choose?"):
        folder = _ask_plugin_folder(io)
    return folder is None or _link_swiftbar(plan, io, folder, interactive=interactive)


def finish_setup(
    plan: SetupPlan, cfg: AppConfig, io: SetupIO, checks: FinalChecks, *, interactive: bool
) -> int:
    """Test the written setup, then make the optional offers; returns the exit code."""
    io.output_fn("Running the doctor checks...")
    try:
        healthy = _show_doctor(checks.doctor(cfg), io)
    except (CloudAlbumSyncError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
        healthy = _doctor_failed(io, exc)
    dry_run_ok = _run_dry_run(cfg, checks, io)
    if not (healthy and dry_run_ok):
        io.output_fn(
            "Setup is not finished, but the files it wrote were kept. After the fixes, run "
            "'cas doctor --redact' and 'cas sync --dry-run', then 'cas launchd install' to "
            "schedule syncs."
        )
        return 1
    scheduled = _offer_agents(plan, cfg, io, interactive=interactive)
    linked = _offer_swiftbar(plan, io, interactive=interactive)
    if not (scheduled and linked):
        io.output_fn("The configuration works, but not every requested step was done.")
        return 1
    io.output_fn("Setup complete. Run 'cas sync' to start the first sync.")
    return 0


def run_setup(
    config_path: Path | None = None,
    *,
    answers_path: Path | None = None,
    io: SetupIO | None = None,
    environ: Mapping[str, str] | None = None,
    checks: FinalChecks | None = None,
) -> int:
    """Run `cas setup` (interactive or `--answers`); returns the process exit code.

    Without `checks`, setup stops after it writes the files.
    """
    io = io or SetupIO()
    env = os.environ if environ is None else environ
    target = _normalize_path(config_path or DEFAULT_CONFIG_PATH)
    if answers_path is None:
        if not io.is_interactive():
            raise ConfigError(
                "'cas setup' needs an interactive terminal to ask questions. Run it in "
                "Terminal, or use 'cas setup --answers FILE' for unattended setup."
            )
        plan = _cancellable(lambda: collect_interactive(target, io))
        plan.environ = env
        _cancellable(
            lambda: run_live_checks(plan, io, interactive=True), message=CANCELLED_DURING_CHECKS
        )
    else:
        plan = collect_from_answers(target, answers_path, io, env)
        plan.environ = env
        run_live_checks(plan, io, interactive=False)
    cfg = write_setup(plan, io)
    if checks is None:
        io.output_fn("Setup complete. Next: run 'cas doctor' to check the connection.")
        return 0
    interactive = answers_path is None
    return _cancellable(
        lambda: finish_setup(plan, cfg, io, checks, interactive=interactive),
        message=CANCELLED_AFTER_WRITE,
    )
