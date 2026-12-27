"""Configuration loader and validator for CloudAlbumSync."""

from __future__ import annotations

import copy
import math
import os
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yaml

from ._safe_io import (
    PinnedDir,
    validate_remote_posix_path,
    validate_ssh_host,
    validate_ssh_user,
    verify_owner_only_file,
)
from .album_paths import has_album_prefix
from .canary import detect_system_photo_library
from .credentials import HEARTBEAT_URL_VARS
from .exceptions import ConfigError, UnsafePathError
from .models import (
    AppConfig,
    ForwardMirrorConfig,
    HoldPolicy,
    ImmichConfig,
    MonitoringConfig,
    MonitoringProvider,
    NasConfig,
    NetworkConfig,
    PhotosConfig,
    PowerConfig,
    SpoolConfig,
)
from .profiles import (
    CONFIG_DIR,
    paths_overlap,
    profile_config_path,
    profile_from_config_path,
    profile_keychain_account,
    profile_secrets_path,
    profile_spool_dir,
    profile_state_dir,
)

DEFAULT_CONFIG_DIR = CONFIG_DIR
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "config.yaml"
DEFAULT_SECRETS_PATH = DEFAULT_CONFIG_DIR / "secrets.env"
DEFAULT_STATE_DIR = Path.home() / "Library" / "Application Support" / "CloudAlbumSync"
DEFAULT_SPOOL_DIR = Path.home() / "Library" / "Caches" / "CloudAlbumSync" / "spool"
DEFAULT_KEYCHAIN_ACCOUNT = "immich"
DEFAULT_PHOTOS_LIBRARY = Path.home() / "Pictures" / "Photos Library.photoslibrary"
VALID_IMMICH_MODES = frozenset({"immich_api", "jsonl_queue", "disabled"})
VALID_CONFLICT_POLICIES = frozenset({"fill_empty_only", "immich_wins"})
VALID_HOLD_POLICIES = frozenset({"pause", "flush_only", "full"})
VALID_MONITORING_PROVIDERS = frozenset({"disabled", "healthchecks", "uptime_kuma", "ntfy"})
MONITORING_URL_KEYS = ("url", "sync_url", "flush_url")
PLACEHOLDER_HOST_SUFFIX = ".example.invalid"
NOT_SYSTEM_LIBRARY_REASON = "library is not the System Photo Library"
MAX_IMMICH_PAGE_SIZE = 1000  # Immich rejects larger search pages
DEFAULT_FULL_RECONCILE_INTERVAL_HOURS = 24
FORWARD_MIRROR_KEYS = frozenset({"album_prefix"})
# Files that `queue_sync.py` sends to `immich.remote_sync_dir`, next to the queue itself.
BRIDGE_WRITES_COMPANION = "mac_bridge_writes.jsonl"
WRITEBACK_ACK_COMPANION = "mac_writeback_ack.json"
SNAPSHOT_COMPANION = "mac_photos_snapshot.jsonl"
SNAPSHOT_META_COMPANION = "mac_snapshot_meta.json"
QUEUE_COMPANION_FILES = frozenset(
    {
        BRIDGE_WRITES_COMPANION,
        WRITEBACK_ACK_COMPANION,
        SNAPSHOT_COMPANION,
        SNAPSHOT_META_COMPANION,
    }
)
_paths_overlap = paths_overlap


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


def _check_directory_template(val: Any) -> str:
    """Return the stripped osxphotos `--directory` template (empty: export by date)."""
    label = "spool.directory_template"
    if not isinstance(val, str):
        raise ConfigError(f"{label} must be a string, got {val!r}")
    template = val.strip()
    if template.startswith(("-", "/")):
        raise ConfigError(f"{label} must be a relative path and not start with '-' or '/'")
    if "\\" in template or not template.isprintable():
        raise ConfigError(f"{label} must not contain backslashes or control characters")
    if any(part.strip() == ".." for part in template.split("/")):
        raise ConfigError(f"{label} must not contain '..' path components")
    return template


def _parse_spool(raw: dict[str, Any], state_dir: Path, default_dir: Path) -> SpoolConfig:
    spool_dir = _expand_path(raw.get("dir", str(default_dir)), "spool.dir")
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
        directory_template=_check_directory_template(raw.get("directory_template", "")),
        stall_timeout_seconds=max(60, int(raw.get("stall_timeout_seconds", 600))),
        large_video_stall_seconds=max(600, int(raw.get("large_video_stall_seconds", 3600))),
        large_video_threshold_bytes=int(raw.get("large_video_threshold_bytes", 2_000_000_000)),
        max_runtime_seconds=max(300, int(raw.get("max_runtime_seconds", 14400))),
        max_attempts=max(1, int(raw.get("max_attempts", 4))),
        sidecar_xmp=_as_bool(raw.get("sidecar_xmp", True), "spool.sidecar_xmp"),
        xmp_person_names=_as_bool(raw.get("xmp_person_names", True), "spool.xmp_person_names"),
    )


def _check_port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise ConfigError(f"nas.port must be between 1 and 65535, got {port}")
    return port


def _parse_nas(raw: dict[str, Any]) -> NasConfig:
    host = validate_ssh_host(str(raw.get("host", "")).strip())
    user = validate_ssh_user(str(raw.get("user", "")).strip())
    remote_path = validate_remote_posix_path(str(raw.get("remote_path", "")).strip())
    port = _check_port(int(raw.get("port", 22)))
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


def _check_immich_url(url: str) -> str:
    if not url.startswith(("https://", "http://")):
        raise ConfigError("immich.url must start with https:// or http:// in immich_api mode")
    return url


def _check_external_root(external_root: str) -> str:
    if not external_root.startswith("/"):
        raise ConfigError(
            "immich.external_root must be an absolute container path in immich_api mode"
        )
    return external_root


def _check_page_size(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not 1 <= val <= MAX_IMMICH_PAGE_SIZE:
        raise ConfigError(
            f"immich.page_size must be an integer from 1 to {MAX_IMMICH_PAGE_SIZE}, got {val!r}"
        )
    return val


def _check_full_reconcile_interval(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ConfigError(
            "immich.full_reconcile_interval_hours must be a whole number of hours, 0 or more, "
            f"got {val!r}"
        )
    return val


def _parse_scan_after_transfer(raw: dict[str, Any], mode: str) -> bool:
    enabled = _as_bool(raw.get("scan_after_transfer", False), "immich.scan_after_transfer")
    if enabled and mode != "immich_api":
        raise ConfigError(
            f"immich.scan_after_transfer: true requires immich.mode 'immich_api', got {mode!r}"
        )
    return enabled


def _parse_remote_sync_dir(raw: dict[str, Any], mode: str, queue_path: Path | None) -> str:
    """Return the validated NAS folder of the queue files, or an empty string if it is not set."""
    label = "immich.remote_sync_dir"
    value = raw.get("remote_sync_dir")
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string, got {value!r}")
    if mode != "jsonl_queue":
        raise ConfigError(f"{label} requires immich.mode 'jsonl_queue', got {mode!r}")
    try:
        remote_dir = validate_remote_posix_path(value.strip())
    except UnsafePathError as exc:
        raise ConfigError(f"{label}: {exc}") from exc
    if queue_path is not None:
        _check_remote_queue_name(queue_path.name)
    return remote_dir


def _check_remote_queue_name(name: str) -> None:
    """The queue has the same name on the NAS, where the companion files are stored too."""
    if name.lower() in QUEUE_COMPANION_FILES:
        raise ConfigError(
            f"immich.queue_path must not end in {name!r} when immich.remote_sync_dir is set, "
            "because the bridge writes a file with this name there"
        )
    try:
        validate_remote_posix_path(f"/{name}")
    except UnsafePathError as exc:
        raise ConfigError(
            f"immich.queue_path: the file name {name!r} cannot be used on the NAS; use only "
            "letters, digits and . _ - when immich.remote_sync_dir is set"
        ) from exc


def _parse_immich(raw: dict[str, Any], default_account: str) -> ImmichConfig:
    mode = str(raw.get("mode", "immich_api")).strip()
    if mode not in VALID_IMMICH_MODES:
        raise ConfigError(f"immich.mode must be one of {sorted(VALID_IMMICH_MODES)}, got {mode!r}")
    url = str(raw.get("url", "")).strip().rstrip("/")
    external_root = str(raw.get("external_root", "")).strip()
    queue_raw = raw.get("queue_path")
    queue_path = _expand_path(queue_raw, "immich.queue_path") if queue_raw else None
    if mode == "immich_api":
        _check_immich_url(url)
        _check_external_root(external_root)
    if mode == "jsonl_queue" and queue_path is None:
        raise ConfigError("immich.queue_path is required in jsonl_queue mode")
    return ImmichConfig(
        mode=mode,
        url=url,
        external_root=external_root,
        queue_path=queue_path,
        keychain_account=str(raw.get("keychain_account", default_account)).strip(),
        credential_helper=str(raw.get("credential_helper", "")).strip(),
        request_timeout_seconds=max(5.0, float(raw.get("request_timeout_seconds", 30.0))),
        expect_readonly_mount=_as_bool(
            raw.get("expect_readonly_mount", True), "immich.expect_readonly_mount"
        ),
        page_size=_check_page_size(raw.get("page_size", MAX_IMMICH_PAGE_SIZE)),
        full_reconcile_interval_hours=_check_full_reconcile_interval(
            raw.get("full_reconcile_interval_hours", DEFAULT_FULL_RECONCILE_INTERVAL_HOURS)
        ),
        scan_after_transfer=_parse_scan_after_transfer(raw, mode),
        remote_sync_dir=_parse_remote_sync_dir(raw, mode, queue_path),
    )


def _is_confirmed_secondary_library(library_path: Path) -> bool:
    """Return True only when both libraries are readable and differ; False if undetermined."""
    try:
        system_library = detect_system_photo_library()
        return system_library is not None and not os.path.samefile(library_path, system_library)
    except (OSError, RuntimeError, AttributeError, ValueError):
        return False


def _resolve_writeback(raw: dict[str, Any], library_path: Path) -> tuple[bool, str]:
    """Return (enabled, reason); the reason is set only when the default was switched off."""
    if raw.get("writeback_enabled") is not None:
        return _as_bool(raw["writeback_enabled"], "photos.writeback_enabled"), ""
    if _is_confirmed_secondary_library(library_path):
        return False, NOT_SYSTEM_LIBRARY_REASON
    return True, ""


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
    writeback_enabled, writeback_disabled_reason = _resolve_writeback(raw, library_path)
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
        writeback_enabled=writeback_enabled,
        writeback_disabled_reason=writeback_disabled_reason,
        nested_album_folders=_as_bool(
            raw.get("nested_album_folders", False), "photos.nested_album_folders"
        ),
    )


def _as_hold_policy(val: Any, label: str) -> HoldPolicy:
    # YAML reads a bare `on` or `off` as a boolean, so anything but a listed string is refused.
    if not isinstance(val, str) or val not in VALID_HOLD_POLICIES:
        raise ConfigError(f"{label} must be one of {sorted(VALID_HOLD_POLICIES)}, got {val!r}")
    return cast(HoldPolicy, val)


def _parse_power(raw: dict[str, Any]) -> PowerConfig:
    return PowerConfig(
        on_battery=_as_hold_policy(raw.get("on_battery", "flush_only"), "power.on_battery"),
        respect_low_power_mode=_as_bool(
            raw.get("respect_low_power_mode", True), "power.respect_low_power_mode"
        ),
    )


def _parse_network(raw: dict[str, Any]) -> NetworkConfig:
    return NetworkConfig(
        on_expensive=_as_hold_policy(raw.get("on_expensive", "flush_only"), "network.on_expensive")
    )


def _parse_forward_mirror(
    raw: dict[str, Any], managed_prefixes: tuple[str, ...]
) -> ForwardMirrorConfig | None:
    """Return the `forward_mirror` settings, or None when the config has no such section."""
    if "forward_mirror" not in raw:
        return None
    section = _as_dict(raw, "forward_mirror")
    # Unlike in other sections, a misspelled key is an error: these settings are a safety boundary.
    unknown = sorted(str(key) for key in section if key not in FORWARD_MIRROR_KEYS)
    if unknown:
        raise ConfigError(f"Unknown keys in config section 'forward_mirror': {', '.join(unknown)}")
    prefix = section.get("album_prefix", ForwardMirrorConfig.album_prefix)
    if not isinstance(prefix, str) or not prefix.endswith("/"):
        raise ConfigError(
            "forward_mirror.album_prefix must be a non-empty string that ends in '/', "
            f"got {prefix!r}"
        )
    _check_prefixes_disjoint(prefix, managed_prefixes)
    return ForwardMirrorConfig(album_prefix=prefix)


def _check_prefixes_disjoint(forward: str, managed_prefixes: tuple[str, ...]) -> None:
    for managed in managed_prefixes:
        if has_album_prefix(forward, managed) or has_album_prefix(managed, forward):
            raise ConfigError(
                f"forward_mirror.album_prefix ({forward!r}) and photos.managed_album_prefixes "
                f"({managed!r}) must not overlap, so that the forward mirror and the bridge "
                "never write to the same album"
            )


def _parse_monitoring(raw: dict[str, Any]) -> MonitoringConfig:
    # Ping URLs are secrets, so these errors never repeat a value: one may be a pasted URL.
    for key in MONITORING_URL_KEYS:
        if key in raw:
            raise ConfigError(
                f"monitoring.{key} is not allowed because a ping URL is a secret. Remove it and "
                "store the URL in the secrets file (secrets_file, mode 0600) as "
                f"{' or '.join(HEARTBEAT_URL_VARS.values())}"
            )
    provider = raw.get("provider", "disabled")
    if not isinstance(provider, str) or provider not in VALID_MONITORING_PROVIDERS:
        raise ConfigError(
            f"monitoring.provider must be one of {sorted(VALID_MONITORING_PROVIDERS)}"
        )
    return MonitoringConfig(provider=cast(MonitoringProvider, provider))


def forward_mirror_settings(config: AppConfig) -> ForwardMirrorConfig:
    """Return the mirror settings, or the defaults after the overlap check that a section gets."""
    if config.forward_mirror is not None:
        return config.forward_mirror
    settings = ForwardMirrorConfig()
    _check_prefixes_disjoint(settings.album_prefix, config.photos.managed_album_prefixes)
    return settings


def profile_init_command(profile: str | None) -> str:
    """Return the `cas init` command line that creates this profile's config."""
    return "cas init" if profile is None else f"cas --profile {profile} init"


def load_config(
    path: Path | None = None, *, profile: str | None = None, verify_permissions: bool = True
) -> AppConfig:
    """Load and validate configuration from XDG config path (never implicitly from CWD).

    `profile` selects `profiles/<name>.yaml`; passing that file as `path` gives the same result.
    """
    if profile is not None:
        if path is not None:
            raise ConfigError("A profile and an explicit config path cannot be combined")
        path = profile_config_path(profile)
    raw_path = (path or DEFAULT_CONFIG_PATH).expanduser()
    cfg_path = raw_path.parent.resolve() / raw_path.name
    profile = profile_from_config_path(cfg_path)
    if not os.path.lexists(cfg_path):
        raise ConfigError(
            f"Configuration file not found: {cfg_path}. "
            f"Run '{profile_init_command(profile)}' first."
        )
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
        return _build_config(raw, cfg_path, profile)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"Invalid value in {cfg_path}: {exc}") from exc


def _check_spool_library_disjoint(spool_dir: Path, library_path: Path) -> None:
    if _paths_overlap(spool_dir, library_path):
        raise ConfigError(
            "spool.dir must not overlap photos.library_path so Photos library files "
            "are never transferred or pruned as spool files"
        )


@dataclass(frozen=True)
class _Defaults:
    """Values used for the settings that must differ between profiles."""

    state_dir: Path
    spool_dir: Path
    secrets_file: Path
    keychain_account: str


def _defaults_for(profile: str | None) -> _Defaults:
    if profile is None:
        return _Defaults(
            state_dir=DEFAULT_STATE_DIR,
            spool_dir=DEFAULT_SPOOL_DIR,
            secrets_file=DEFAULT_SECRETS_PATH,
            keychain_account=DEFAULT_KEYCHAIN_ACCOUNT,
        )
    return _Defaults(
        state_dir=profile_state_dir(profile),
        spool_dir=profile_spool_dir(profile),
        secrets_file=profile_secrets_path(profile),
        keychain_account=profile_keychain_account(profile),
    )


def _build_config(raw: dict[str, Any], cfg_path: Path, profile: str | None) -> AppConfig:
    defaults = _defaults_for(profile)
    state_dir = _expand_path(raw.get("state_dir", str(defaults.state_dir)), "state_dir")
    secrets_raw = raw.get("secrets_file", str(defaults.secrets_file))
    secrets_file = _expand_lexical_file(secrets_raw, "secrets_file") if secrets_raw else None
    spool = _parse_spool(_as_dict(raw, "spool"), state_dir, defaults.spool_dir)
    photos = _parse_photos(_as_dict(raw, "photos"))
    _check_spool_library_disjoint(spool.dir, photos.library_path)
    return AppConfig(
        state_dir=state_dir,
        spool=spool,
        nas=_parse_nas(_as_dict(raw, "nas")),
        immich=_parse_immich(_as_dict(raw, "immich"), defaults.keychain_account),
        photos=photos,
        secrets_file=secrets_file,
        config_path=cfg_path,
        profile=profile,
        power=_parse_power(_as_dict(raw, "power")),
        network=_parse_network(_as_dict(raw, "network")),
        forward_mirror=_parse_forward_mirror(raw, photos.managed_album_prefixes),
        monitoring=_parse_monitoring(_as_dict(raw, "monitoring")),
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
  # Set to false to write sidecars without person names and face regions, and cas-manifest.json
  # without person names. Needs osxphotos 0.74.2.
  xmp_person_names: true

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
  # Assets fetched per search request (1 to 1000). Lower it if large responses time out.
  page_size: 1000
  # Hours between full sweeps, which reread every album. Runs in between reread only changed
  # albums and never remove photos from Photos albums, so a removal made in Immich reaches
  # Photos at the next full sweep. 0 makes every run a full sweep.
  full_reconcile_interval_hours: 24
  # Ask Immich to scan the external library after new photos reach the NAS.
  # This needs a second API key with administrator rights, so that the everyday key above never
  # needs them. Never put that key here. Store it in the secrets file named at the top of this
  # file, as CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY. An environment variable with this name does not
  # reach scheduled (LaunchAgent) runs. Only available with mode "immich_api".
  scan_after_transfer: false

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
  # writeback_enabled is not set here on purpose. By default, write-back is on for the
  # System Photo Library and off for a library confirmed to differ from it, which is then only
  # exported. If that cannot be determined, write-back stays on; set it to false explicitly.
  # Set "writeback_enabled: false" to turn write-back off for the System Photo Library too.
  # EXPERIMENTAL: create new managed albums inside Photos folders, one folder per slash
  # ("Immich/Travel/2026-Alps" becomes album "2026-Alps" in folder "Immich" > "Travel").
  # Existing flat albums are reused where they are, never moved.
  nested_album_folders: false

# Reserves an Immich album prefix for the planned mirror of your own Photos albums to Immich.
# Nothing is mirrored yet; the bridge only stops reading Immich albums under this prefix.
# It must end in "/" and must not overlap photos.managed_album_prefixes.
# forward_mirror:
#   album_prefix: "Photos/"

monitoring:
  # Heartbeat pings to a monitoring service that alerts you when this Mac stops syncing:
  #   disabled      send nothing (default)
  #   healthchecks  Healthchecks.io or a compatible self-hosted server
  #   uptime_kuma   Uptime Kuma, with one push monitor for each ping URL
  #   ntfy          a message to an ntfy topic when a run fails, and nothing else. ntfy cannot
  #                 tell that a message is missing, so it does not alert you when this Mac is off.
  # A ping URL is a secret, so never put it here. Store it in the secrets file named at the top
  # of this file, as CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL and CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL.
  # Environment variables with these names do not reach scheduled (LaunchAgent) runs.
  provider: disabled

network:
  # What sync, export and flush do on a connection that macOS marks as metered: a phone hotspot,
  # or any network with Low Data Mode turned on. Takes the same values as power.on_battery below.
  # Needs the Xcode Command Line Tools; `cas doctor` shows whether it is active.
  on_expensive: flush_only

power:
  # What sync, export and flush do while the Mac runs on battery:
  #   flush_only  download nothing, but still send already exported photos to the NAS (default)
  #   pause       do nothing until the Mac is plugged in
  #   full        run as on AC power
  on_battery: flush_only
  # Apply at least flush_only while Low Power Mode is on, even on AC power.
  respect_low_power_mode: true
"""


_STARTER_REMOTE_PATH = "/volume1/photos/cloudalbumsync"
_PER_PROFILE_LINES = ("state_dir:", "secrets_file:", "  dir:", "  keychain_account:")


def render_profile_config(profile: str) -> str:
    """Return the starter YAML for a named profile, without the per-profile settings.

    Those settings would point the profile at the default profile's files and API key.
    """
    header = f"""# CloudAlbumSync configuration for the profile "{profile}" (required mode: 0600)
# Never store API keys here. Store this profile's Immich key in
# ~/.config/cloudalbumsync/secrets.{profile}.env (mode 0600), or in the macOS Keychain under
# the account "{profile_keychain_account(profile)}". CLOUDALBUMSYNC_IMMICH_API_KEY is not used.
# state_dir, spool.dir, secrets_file and immich.keychain_account are left out on purpose:
# each profile has its own defaults for them.
"""
    _header, _, body = render_default_config().partition("\n\n")
    kept = [
        line for line in body.splitlines(keepends=True) if not line.startswith(_PER_PROFILE_LINES)
    ]
    return header + "".join(kept).replace(_STARTER_REMOTE_PATH, f"/volume1/photos/{profile}")


# --------------------------------------------------------------------------- setup helpers

_CONFIG_HEADER = """# CloudAlbumSync configuration (written by 'cas setup', mode 0600)
# Never store API keys here — use CLOUDALBUMSYNC_IMMICH_API_KEY,
# ~/.config/cloudalbumsync/secrets.env (mode 0600), or macOS Keychain.
# monitoring.provider is "disabled" (default), "healthchecks" or "uptime_kuma" (heartbeat pings), or
# "ntfy" (a message when a run fails; it does not alert you when this Mac is off). Ping URLs are
# secrets too: store them in the secrets file set as secrets_file below, as
# CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL and CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL. Environment variables
# with these names do not reach scheduled (LaunchAgent) runs.
# The separate key for immich.scan_after_transfer goes in the secrets file too, as
# CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY.

"""


def starter_settings() -> dict[str, Any]:
    """Return the starter configuration as a fresh nested settings mapping."""
    data = yaml.safe_load(render_default_config())
    if not isinstance(data, dict):  # pragma: no cover - static template
        raise ConfigError("Starter configuration template is not a mapping")
    return data


def is_placeholder_host(host: str) -> bool:
    """Return True for documentation placeholder hosts (``*.example.invalid``)."""
    return host.strip().rstrip(".").lower().endswith(PLACEHOLDER_HOST_SUFFIX)


def check_not_placeholder_host(host: str, label: str) -> str:
    """Reject placeholder hosts copied from the starter template."""
    if is_placeholder_host(host):
        raise ConfigError(
            f"{label} still uses a placeholder host ending in {PLACEHOLDER_HOST_SUFFIX}; "
            "enter your real host name or SSH alias"
        )
    return host


def _url_host(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).hostname or ""
    except ValueError as exc:
        raise ConfigError(f"immich.url is not a valid URL: {exc}") from exc


def _section(settings: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    val = settings.get(name, {})
    return val if isinstance(val, Mapping) else {}


def _field_path(raw: str, label: str) -> str:
    _expand_path(raw, label)
    return raw.strip()


def _field_spool_dir(raw: str, settings: Mapping[str, Any]) -> str:
    state_dir = _expand_path(settings.get("state_dir", str(DEFAULT_STATE_DIR)), "state_dir")
    spool = _parse_spool({"dir": raw}, state_dir, DEFAULT_SPOOL_DIR)
    library = _section(settings, "photos").get("library_path", str(DEFAULT_PHOTOS_LIBRARY))
    _check_spool_library_disjoint(spool.dir, _expand_path(library, "photos.library_path"))
    return raw.strip()


def _field_port(raw: str, settings: Mapping[str, Any]) -> int:
    try:
        port = int(raw.strip())
    except ValueError as exc:
        raise ConfigError("nas.port must be a whole number between 1 and 65535") from exc
    return _check_port(port)


def _field_host(raw: str, settings: Mapping[str, Any]) -> str:
    return check_not_placeholder_host(validate_ssh_host(raw.strip()), "nas.host")


def _field_url(raw: str, settings: Mapping[str, Any]) -> str:
    url = _check_immich_url(raw.strip().rstrip("/"))
    check_not_placeholder_host(_url_host(url), "immich.url")
    return url


_FieldValidator = Callable[[str, Mapping[str, Any]], Any]
_SETUP_FIELDS: dict[str, _FieldValidator] = {
    "photos.library_path": lambda v, s: _field_path(v, "photos.library_path"),
    "state_dir": lambda v, s: _field_path(v, "state_dir"),
    "spool.dir": _field_spool_dir,
    "nas.host": _field_host,
    "nas.user": lambda v, s: validate_ssh_user(v.strip()),
    "nas.port": _field_port,
    "nas.remote_path": lambda v, s: validate_remote_posix_path(v.strip()),
    "immich.url": _field_url,
    "immich.external_root": lambda v, s: _check_external_root(v.strip()),
}
SETUP_FIELD_KEYS: tuple[str, ...] = tuple(_SETUP_FIELDS)


def validate_setup_field(key: str, raw: str, settings: Mapping[str, Any]) -> Any:
    """Validate one ``cas setup`` answer with the same rules ``load_config`` applies.

    ``settings`` supplies earlier answers (e.g. ``state_dir`` for the spool overlap check).
    Returns the normalized value to store; raises ``CloudAlbumSyncError`` on invalid input.
    """
    validator = _SETUP_FIELDS.get(key)
    if validator is None:
        raise ConfigError(f"Unknown setup field: {key!r}")
    return validator(str(raw), settings)


def validate_settings(settings: Mapping[str, Any], cfg_path: Path) -> AppConfig:
    """Validate a full settings mapping exactly as ``load_config`` would, plus placeholders."""
    raw = copy.deepcopy(dict(settings))
    try:
        cfg = _build_config(raw, cfg_path, profile_from_config_path(cfg_path))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"Invalid value in settings: {exc}") from exc
    check_not_placeholder_host(cfg.nas.host, "nas.host")
    if cfg.immich.mode == "immich_api":
        check_not_placeholder_host(_url_host(cfg.immich.url), "immich.url")
    return cfg


def render_config(settings: Mapping[str, Any]) -> str:
    """Render a settings mapping as YAML via ``yaml.safe_dump`` with a safety header."""
    body = yaml.safe_dump(
        copy.deepcopy(dict(settings)),
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
    return _CONFIG_HEADER + body
