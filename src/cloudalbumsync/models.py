"""Typed immutable data models for CloudAlbumSync."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

# What a run may still do while a power or network rule applies.
HoldPolicy = Literal["pause", "flush_only", "full"]
MonitoringProvider = Literal["disabled", "healthchecks", "uptime_kuma", "ntfy"]


@dataclass(frozen=True)
class SpoolConfig:
    """Phase 1 local APFS spool settings."""

    dir: Path
    max_gb: float = 25.0
    free_min_gb: float = 15.0
    filename_template: str = "{original_name}_{uuid|slice(0:8)}"
    directory_template: str = ""  # empty: osxphotos `--export-by-date` (YYYY/MM/DD)
    stall_timeout_seconds: int = 600
    large_video_stall_seconds: int = 3600
    large_video_threshold_bytes: int = 2_000_000_000
    max_runtime_seconds: int = 14400
    max_attempts: int = 4
    sidecar_xmp: bool = True
    xmp_person_names: bool = True


@dataclass(frozen=True)
class NasConfig:
    """Phase 2 SSH/openrsync NAS destination settings."""

    host: str
    user: str
    remote_path: str
    port: int = 22
    transfer_timeout_seconds: int = 7200
    db_backup_interval_days: int = 7
    db_backup_retries: int = 3
    db_backup_retry_delay_seconds: int = 30
    min_free_backup_bytes: int = 5 * 1024 * 1024 * 1024


@dataclass(frozen=True)
class ImmichConfig:
    """Metadata bridge source settings (`immich_api` or `jsonl_queue`)."""

    mode: str = "immich_api"
    url: str = ""
    external_root: str = ""
    queue_path: Path | None = None
    keychain_account: str = "immich"
    credential_helper: str = ""
    request_timeout_seconds: float = 30.0
    expect_readonly_mount: bool = True
    page_size: int = 1000
    full_reconcile_interval_hours: int = 24  # 0 makes every bridge run a full sweep
    scan_after_transfer: bool = False  # needs a separate scan key
    # NAS folder for the `jsonl_queue` files; empty: only the local `queue_path` is used.
    remote_sync_dir: str = ""


@dataclass(frozen=True)
class PhotosConfig:
    """Apple Photos library and namespace safety settings."""

    library_path: Path
    managed_album_prefixes: tuple[str, ...] = ("Immich/",)
    managed_keyword_prefixes: tuple[str, ...] = ("immich:",)
    protected_albums: tuple[str, ...] = ()
    conflict_policy: str = "fill_empty_only"
    batch_size: int = 50
    snapshot_max_age_hours: int = 20
    writeback_enabled: bool = True
    nested_album_folders: bool = False
    # Derived by `load_config` (not a YAML key): why write-back was switched off by default.
    writeback_disabled_reason: str = ""


@dataclass(frozen=True)
class PowerConfig:
    """How much of a run may proceed on battery power and in Low Power Mode."""

    on_battery: HoldPolicy = "flush_only"
    respect_low_power_mode: bool = True


@dataclass(frozen=True)
class NetworkConfig:
    """How much of a run may proceed on a phone hotspot or in Low Data Mode."""

    on_expensive: HoldPolicy = "flush_only"


@dataclass(frozen=True)
class ForwardMirrorConfig:
    """Immich album namespace reserved for the Photos-to-Immich mirror (ADR-0007)."""

    album_prefix: str = "Photos/"


@dataclass(frozen=True)
class MonitoringConfig:
    """Opt-in heartbeat pings; the ping URLs are secrets and never part of the configuration."""

    provider: MonitoringProvider = "disabled"


@dataclass(frozen=True)
class AppConfig:
    """Validated top-level application configuration."""

    state_dir: Path
    spool: SpoolConfig
    nas: NasConfig
    immich: ImmichConfig
    photos: PhotosConfig
    secrets_file: Path | None = None
    config_path: Path | None = None
    # Named profile the config file belongs to; None for the default configuration.
    profile: str | None = None
    power: PowerConfig = PowerConfig()
    network: NetworkConfig = NetworkConfig()
    # None when the config has no `forward_mirror` section, which differs from its defaults.
    forward_mirror: ForwardMirrorConfig | None = None
    monitoring: MonitoringConfig = MonitoringConfig()

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to plain JSON-safe primitives."""
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class FileStatStamp:
    """Inode/size/mtime stamp captured pre-rsync for TOCTOU-safe pruning."""

    relpath: str
    st_ino: int
    st_size: int
    st_mtime_ns: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SentPhotoRecord:
    """When a new photo reached the NAS and when a bridge run first saw it in Immich."""

    uuid: str
    sent_at: float
    first_seen_at: float | None


@dataclass(frozen=True)
class PhotoVisibility:
    """How long new photos took to be seen in Immich, and how many are not seen yet."""

    measured_photos: int
    median_delay_seconds: float | None
    not_seen_photos: int
    oldest_not_seen_seconds: float | None


@dataclass(frozen=True)
class LibraryChanges:
    """How many photos newly left the Photos library, and how many came back."""

    left: int
    returned: int


@dataclass(frozen=True)
class FileExpectation:
    """Durable post-transfer baseline for one spool file (`xmp_sha256` set only for `.xmp`)."""

    relpath: str
    uuid: str
    st_size: int
    st_mtime_ns: int
    xmp_sha256: str | None
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SyncedAssetRecord:
    """Signature-aware record of a UUID fully transferred to the NAS."""

    uuid: str
    apple_mod_ts: float
    metadata_sig: str
    exported_relpaths: tuple[str, ...]
    synced_at: float

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class ProblemAssetRecord:
    """Backoff/quarantine tracking entry for repeatedly stalling UUIDs."""

    uuid: str
    strikes: int
    first_failed_at: float
    next_retry_at: float
    quarantined: bool
    last_error: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PhotoSnapshotItem:
    """Fast PhotosDB snapshot record."""

    uuid: str
    original_filename: str
    date: str
    albums: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    favorite: bool = False
    mod_ts: float = 0.0
    # One `(*folders, title)` per album. None means not recorded (snapshot from an earlier version),
    # while an empty tuple means the photo is in no album.
    album_paths: tuple[tuple[str, ...], ...] | None = None
    # Names of the people in the photo, without unnamed people. None means not recorded, while an
    # empty tuple means that nobody in the photo has a name.
    persons: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class MirrorAlbum:
    """One Photos album as the album mirror sees it."""

    album_id: str  # as osxphotos returns it, without the `/L0/040` suffix of a JXA id
    folders: tuple[str, ...]  # top-level folder first; a name may contain `/`
    title: str  # empty for an album without a title
    shared: bool = False  # iCloud Shared Album


@dataclass(frozen=True)
class MirrorPhoto:
    """One photo as the album mirror sees it."""

    uuid: str
    # None means that osxphotos gave no album details, while an empty tuple means "in no album".
    album_ids: tuple[str, ...] | None
    hidden: bool = False


@dataclass(frozen=True)
class MirrorSnapshot:
    """The album mirror's view of the Photos snapshot; `albums` has only albums with photos."""

    albums: tuple[MirrorAlbum, ...]
    photos: tuple[MirrorPhoto, ...]


@dataclass(frozen=True)
class WritebackOperation:
    """Collapsed, deterministic write-back instruction for one Apple UUID."""

    uuid: str
    op_hash: str
    albums_to_add: tuple[str, ...] = ()
    albums_to_remove: tuple[str, ...] = ()
    album_ids_to_remove: Mapping[str, str] = field(default_factory=dict)
    keywords_to_add: tuple[str, ...] = ()
    favorite: bool | None = None
    source_assets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "album_ids_to_remove", MappingProxyType(dict(self.album_ids_to_remove))
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "op_hash": self.op_hash,
            "albums_to_add": list(self.albums_to_add),
            "albums_to_remove": list(self.albums_to_remove),
            "album_ids_to_remove": dict(self.album_ids_to_remove),
            "keywords_to_add": list(self.keywords_to_add),
            "favorite": self.favorite,
            "source_assets": list(self.source_assets),
        }


@dataclass(frozen=True)
class LedgerEntry:
    """Append-only provenance entry in `bridge_writes.jsonl`."""

    uuid: str
    op_hash: str
    status: str
    timestamp: float
    albums_added: tuple[str, ...] = ()
    album_ids: dict[str, str] = field(default_factory=dict)
    keywords_added: tuple[str, ...] = ()
    favorite: bool | None = None
    watermark: float = 0.0
    missed_cycles: int = 0

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class TombstoneRecord:
    """User-confirmed removal preventing Immich from re-adding deleted metadata."""

    uuid: str
    field: str
    value: str
    recorded_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SpoolRunResult:
    """Outcome summary from Phase 1 local spool export."""

    status: str
    attempts: int = 0
    quarantined_uuids: tuple[str, ...] = ()
    skipped_count: int = 0
    problem_count: int = 0
    detail: str = ""
    # Photos that newly left Apple Photos and that came back; None if this run did not record them.
    photos_left: int | None = None
    photos_returned: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class TransferRunResult:
    """Outcome summary from Phase 2 NAS transfer & pruning."""

    status: str
    files_transferred: int = 0
    files_pruned: int = 0
    files_kept_changed: int = 0
    synced_uuids_updated: int = 0
    db_backup_status: str = "skipped"
    manifest_status: str = "skipped"
    warnings: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class BridgeRunResult:
    """Outcome summary from Phase 3 metadata reconciliation & write-back."""

    status: str
    ops_planned: int = 0
    ops_applied: int = 0
    ops_missing: int = 0
    albums_removed: int = 0
    tombstones_added: int = 0
    snapshot_refreshed: bool = False
    warnings: tuple[str, ...] = ()
    detail: str = ""
    immich_requests: int = 0
    immich_retries: int = 0
    immich_request_seconds: float = 0.0
    # "full" or "incremental" in `immich_api` mode; None in every other mode.
    sweep: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class HealthLayerStatus:
    """Status row for one of the four observability layers."""

    layer: str
    status: str
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


@dataclass(frozen=True)
class RemoteMarker:
    """Read-only view of the remote `.cas-library.json` marker.

    `state` is one of `present`, `missing`, `corrupt`, `unidentified`, or `unreadable`.
    """

    state: str
    library_uuid: str = ""
    detail: str = ""
    returncode: int = 0


DriftIssue = Literal["missing", "size_mismatch", "sidecar_changed"]


@dataclass(frozen=True)
class DriftExample:
    """One sampled file that differs on the NAS."""

    issue: DriftIssue
    relpath: str


@dataclass(frozen=True)
class SidecarCheckResult:
    """Outcome of hashing the sampled `.xmp` files that have a recorded SHA-256.

    `state` is `ok`, `changed`, `unknown` (none could be compared), or `not_available` (none
    has a recorded hash). `not_verified` counts those with a hash that were not compared.
    """

    state: str = "not_available"
    checked: int = 0
    changed: int = 0
    not_verified: int = 0


@dataclass(frozen=True)
class RemoteDriftResult:
    """Counts from comparing a bounded sample of synced files with the NAS.

    `state` is `ok`, `drift`, or `unknown` (nothing could be checked). `checked` counts files
    the NAS gave a definite answer for, so `checked + not_verified` is the sample size.
    A changed sidecar is counted in `sidecars` only, never in `size_mismatch`.
    """

    state: str
    checked: int = 0
    missing: int = 0
    size_mismatch: int = 0
    no_baseline: int = 0
    not_verified: int = 0
    examples: tuple[DriftExample, ...] = ()
    sidecars: SidecarCheckResult = SidecarCheckResult()

    @property
    def found_drift(self) -> bool:
        return self.missing > 0 or self.size_mismatch > 0 or self.sidecars.changed > 0


@dataclass(frozen=True)
class RemoteProbeResult:
    """Outcome of an opt-in NAS probe; never carries host, user, remote path, or raw stderr.

    `drift` is set only when a sample of synced files was due for comparison. Its examples are
    the only file names here.
    """

    state: str
    reachable: bool
    partial: bool = False
    free_bytes: int | None = None
    commands_run: int = 0
    drift: RemoteDriftResult | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = _jsonify_dict(asdict(self))
        if self.drift is None:
            del payload["drift"]
        return payload


@dataclass(frozen=True)
class HealthReport:
    """Aggregated four-layer status and diagnostic output."""

    overall: str
    generated_at: float
    layers: tuple[HealthLayerStatus, ...]
    checks: dict[str, Any] = field(default_factory=dict)
    sandbox: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _jsonify_dict(asdict(self))


def _jsonify_dict(value: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _jsonify(v) for k, v in value.items()}


def _jsonify(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return [_jsonify(item) for item in value]
    if isinstance(value, list):
        return [_jsonify(item) for item in value]
    if isinstance(value, Mapping):
        return _jsonify_dict(dict(value))
    return value
