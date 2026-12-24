"""Configuration loader and validator for CloudAlbumSync."""

from __future__ import annotations

import math
import os
import unicodedata
from pathlib import Path
from typing import Any

import yaml

from ._safe_io import (
    PinnedDir,
    validate_remote_posix_path,
    validate_ssh_host,
    validate_ssh_user,
    verify_owner_only_file,
)
from .exceptions import ConfigError
from .models import AppConfig, ImmichConfig, NasConfig, PhotosConfig, SpoolConfig

DEFAULT_CONFIG_DIR = Path.home() / ".config" / "cloudalbumsync"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_SECRETS_PATH = DEFAULT_CONFIG_DIR / "secrets.env"
DEFAULT_STATE_DIR = Path.home() / "Library" / "Application Support" / "CloudAlbumSync"
DEFAULT_SPOOL_DIR = Path.home() / "Library" / "Caches" / "CloudAlbumSync" / "spool"
DEFAULT_PHOTOS_LIBRARY = Path.home() / "Pictures" / "Photos Library.photoslibrary"
VALID_IMMICH_MODES = frozenset({"immich_api", "jsonl_queue", "disabled"})
VALID_CONFLICT_POLICIES = frozenset({"fill_empty_only", "immich_wins"})


def _expand_path(raw: Any, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} must be a non-empty path string")
    return Path(os.path.expanduser(raw.strip())).resolve()


def _expand_lexical_file(raw: Any, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError(f"{label} must be a non-empty path string")
    expanded = Path(os.path.expanduser(raw.strip()))
    if not expanded.name or expanded.name in (".", ".."):
        raise ConfigError(f"{label} must refer to a file")
    return expanded.parent.resolve() / expanded.name


def _as_bool(val: Any, label: str) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"{label} must be a YAML boolean (true/false), got {val!r}")
    return val


def _as_dict(data: dict[str, Any], section: str) -> dict[str, Any]:
    val = data.get(section, {})
    if not isinstance(val, dict):
        raise ConfigError(f"Config section '{section}' must be a mapping")
    return val


def _as_str_tuple(val: Any, label: str) -> tuple[str, ...]:
    if val is None:
        return ()
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ConfigError(f"{label} must be a list of strings")
    return tuple(item for item in val if item)


def _parse_spool(raw: dict[str, Any], state_dir: Path) -> SpoolConfig:
    spool_dir = _expand_path(raw.get("dir", str(DEFAULT_SPOOL_DIR)), "spool.dir")
    if _paths_overlap(spool_dir, state_dir):
        raise ConfigError(
            "spool.dir and state_dir must be strictly disjoint so export.db is never "
            "synced to Immich or deleted during spool pruning"
        )
    max_gb = float(raw.get("max_gb", 25.0))
    free_min_gb = float(raw.get("free_min_gb", 15.0))
    if not (math.isfinite(max_gb) and math.isfinite(free_min_gb)):
        raise ConfigError("spool.max_gb and spool.free_min_gb must be finite numbers")
    if max_gb <= 0 or free_min_gb < 0:
        raise ConfigError("spool.max_gb must be > 0 and spool.free_min_gb must be >= 0")
    return SpoolConfig(
        dir=spool_dir,
        max_gb=max_gb,
        free_min_gb=free_min_gb,
        filename_template=str(raw.get("filename_template", "{original_name}_{uuid|slice(0:8)}")),
        stall_timeout_seconds=max(60, int(raw.get("stall_timeout_seconds", 600))),
        large_video_stall_seconds=max(600, int(raw.get("large_video_stall_seconds", 3600))),
        large_video_threshold_bytes=int(raw.get("large_video_threshold_bytes", 2_000_000_000)),
        max_runtime_seconds=max(300, int(raw.get("max_runtime_seconds", 14400))),
        max_attempts=max(1, int(raw.get("max_attempts", 4))),
        sidecar_xmp=_as_bool(raw.get("sidecar_xmp", True), "spool.sidecar_xmp"),
    )


def _parse_nas(raw: dict[str, Any]) -> NasConfig:
    host = validate_ssh_host(str(raw.get("host", "")).strip())
    user = validate_ssh_user(str(raw.get("user", "")).strip())
    remote_path = validate_remote_posix_path(str(raw.get("remote_path", "")).strip())
    port = int(raw.get("port", 22))
    if not 1 <= port <= 65535:
        raise ConfigError(f"nas.port must be between 1 and 65535, got {port}")
    return NasConfig(
        host=host,
        user=user,
        remote_path=remote_path,
        port=port,
        transfer_timeout_seconds=max(60, int(raw.get("transfer_timeout_seconds", 7200))),
        db_backup_interval_days=max(1, int(raw.get("db_backup_interval_days", 7))),
        db_backup_retries=max(1, int(raw.get("db_backup_retries", 3))),
        db_backup_retry_delay_seconds=max(1, int(raw.get("db_backup_retry_delay_seconds", 30))),
        min_free_backup_bytes=max(0, int(raw.get("min_free_backup_bytes", 5 * 1024 * 1024 * 1024))),
    )


def _parse_immich(raw: dict[str, Any]) -> ImmichConfig:
    mode = str(raw.get("mode", "immich_api")).strip()
    if mode not in VALID_IMMICH_MODES:
        raise ConfigError(f"immich.mode must be one of {sorted(VALID_IMMICH_MODES)}, got {mode!r}")
    url = str(raw.get("url", "")).strip().rstrip("/")
    external_root = str(raw.get("external_root", "")).strip()
    queue_raw = raw.get("queue_path")
    queue_path = _expand_path(queue_raw, "immich.queue_path") if queue_raw else None
    if mode == "immich_api":
        if not url.startswith(("https://", "http://")):
            raise ConfigError("immich.url must start with https:// or http:// in immich_api mode")
        if not external_root.startswith("/"):
            raise ConfigError(
                "immich.external_root must be an absolute container path in immich_api mode"
            )
    if mode == "jsonl_queue" and queue_path is None:
        raise ConfigError("immich.queue_path is required in jsonl_queue mode")
    return ImmichConfig(
        mode=mode,
        url=url,
        external_root=external_root,
        queue_path=queue_path,
        keychain_account=str(raw.get("keychain_account", "immich")).strip(),
        credential_helper=str(raw.get("credential_helper", "")).strip(),
        request_timeout_seconds=max(5.0, float(raw.get("request_timeout_seconds", 30.0))),
        expect_readonly_mount=_as_bool(
            raw.get("expect_readonly_mount", True), "immich.expect_readonly_mount"
        ),
    )


def _parse_photos(raw: dict[str, Any]) -> PhotosConfig:
    library_path = _expand_path(
        raw.get("library_path", str(DEFAULT_PHOTOS_LIBRARY)), "photos.library_path"
    )
    conflict_policy = str(raw.get("conflict_policy", "fill_empty_only")).strip()
    if conflict_policy not in VALID_CONFLICT_POLICIES:
        raise ConfigError(
            f"photos.conflict_policy must be one of {sorted(VALID_CONFLICT_POLICIES)}, "
            f"got {conflict_policy!r}"
        )
    return PhotosConfig(
        library_path=library_path,
        managed_album_prefixes=_as_str_tuple(
            raw.get("managed_album_prefixes", ["Immich/"]), "photos.managed_album_prefixes"
        ),
        managed_keyword_prefixes=_as_str_tuple(
            raw.get("managed_keyword_prefixes", ["immich:"]), "photos.managed_keyword_prefixes"
        ),
        protected_albums=_as_str_tuple(raw.get("protected_albums", []), "photos.protected_albums"),
        conflict_policy=conflict_policy,
        batch_size=max(1, min(200, int(raw.get("batch_size", 50)))),
        snapshot_max_age_hours=max(1, int(raw.get("snapshot_max_age_hours", 20))),
        writeback_enabled=_as_bool(raw.get("writeback_enabled", True), "photos.writeback_enabled"),
    )


def load_config(path: Path | None = None, *, verify_permissions: bool = True) -> AppConfig:
    """Load and validate configuration from XDG config path (never implicitly from CWD)."""
    raw_path = (path or DEFAULT_CONFIG_PATH).expanduser()
    cfg_path = raw_path.parent.resolve() / raw_path.name
    if not os.path.lexists(cfg_path):
        raise ConfigError(f"Configuration file not found: {cfg_path}. Run 'cas init' first.")
    if verify_permissions:
        verify_owner_only_file(cfg_path, allow_root=True, require_private=True)
        with (
            PinnedDir(cfg_path.parent) as pinned,
            pinned.open_text(cfg_path.name, check_owner=False) as handle,
        ):
            cfg_text = handle.read()
    else:
        cfg_text = cfg_path.resolve().read_text(encoding="utf-8")
    try:
        raw = yaml.safe_load(cfg_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {cfg_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Configuration root must be a YAML mapping: {cfg_path}")

    try:
        return _build_config(raw, cfg_path)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"Invalid value in {cfg_path}: {exc}") from exc


def _fold(path: Path) -> Path:
    """Case/Unicode-fold a path so APFS case-insensitive aliases compare equal."""
    return Path(unicodedata.normalize("NFC", str(path)).casefold())


def _paths_overlap(a: Path, b: Path) -> bool:
    fa, fb = _fold(a), _fold(b)
    return fa == fb or fa.is_relative_to(fb) or fb.is_relative_to(fa)


def _build_config(raw: dict[str, Any], cfg_path: Path) -> AppConfig:
    state_dir = _expand_path(raw.get("state_dir", str(DEFAULT_STATE_DIR)), "state_dir")
    secrets_raw = raw.get("secrets_file", str(DEFAULT_SECRETS_PATH))
    secrets_file = _expand_lexical_file(secrets_raw, "secrets_file") if secrets_raw else None
    spool = _parse_spool(_as_dict(raw, "spool"), state_dir)
    photos = _parse_photos(_as_dict(raw, "photos"))
    lib = photos.library_path
    if _paths_overlap(spool.dir, lib):
        raise ConfigError(
            "spool.dir must not overlap photos.library_path so Photos library files "
            "are never transferred or pruned as spool files"
        )
    return AppConfig(
        state_dir=state_dir,
        spool=spool,
        nas=_parse_nas(_as_dict(raw, "nas")),
        immich=_parse_immich(_as_dict(raw, "immich")),
        photos=photos,
        secrets_file=secrets_file,
        config_path=cfg_path,
    )


def render_default_config() -> str:
    """Return a documented starter YAML configuration with placeholder values."""
    return """# CloudAlbumSync configuration (recommended mode: 0600)
# Never store API keys here — use CLOUDALBUMSYNC_IMMICH_API_KEY,
# ~/.config/cloudalbumsync/secrets.env (mode 0600), or macOS Keychain.

state_dir: "~/Library/Application Support/CloudAlbumSync"
secrets_file: "~/.config/cloudalbumsync/secrets.env"

spool:
  dir: "~/Library/Caches/CloudAlbumSync/spool"
  max_gb: 25
  free_min_gb: 15
  filename_template: "{original_name}_{uuid|slice(0:8)}"
  stall_timeout_seconds: 600
  large_video_stall_seconds: 3600
  max_runtime_seconds: 14400
  max_attempts: 4
  sidecar_xmp: true

nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos/cloudalbumsync"
  port: 22
  transfer_timeout_seconds: 7200
  db_backup_interval_days: 7

immich:
  mode: "immich_api"
  url: "https://immich.example.invalid"
  external_root: "/usr/src/app/external/photos"
  keychain_account: "immich"
  expect_readonly_mount: true

photos:
  library_path: "~/Pictures/Photos Library.photoslibrary"
  managed_album_prefixes:
    - "Immich/"
  managed_keyword_prefixes:
    - "immich:"
  protected_albums: []
  conflict_policy: "fill_empty_only"
  batch_size: 50
  snapshot_max_age_hours: 20
  writeback_enabled: true
"""
