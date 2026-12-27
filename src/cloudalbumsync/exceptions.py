"""Domain exception hierarchy for CloudAlbumSync."""


class CloudAlbumSyncError(Exception):
    """Base error for all CloudAlbumSync failures."""


class ConfigError(CloudAlbumSyncError):
    """Configuration is missing, malformed, or violates safety constraints."""


class UnsafePathError(CloudAlbumSyncError):
    """A local or remote path, host, user, or binary failed validation."""


class CredentialError(CloudAlbumSyncError):
    """Required credentials could not be resolved safely."""


class PauseStateError(CloudAlbumSyncError):
    """A pause request is invalid, or `pause_state.json` cannot be read or changed."""


class MenuBarError(CloudAlbumSyncError):
    """The menu bar app could not be built, installed or removed."""


class LockHeldError(CloudAlbumSyncError):
    """Another live CloudAlbumSync process holds the run lock."""


class CanaryFailedError(CloudAlbumSyncError):
    """A required preflight check failed (database schema, tool, or version)."""


class TCCPermissionError(CanaryFailedError):
    """macOS TCC Full Disk Access or Automation permission was denied."""


class SystemLibraryMismatchError(CanaryFailedError):
    """Configured Photos library differs from the active macOS System Photo Library."""


class SpoolError(CloudAlbumSyncError):
    """Local APFS export spooling failed."""


class TransferError(CloudAlbumSyncError):
    """NAS SSH or rsync transfer failed."""


class SkipListAbortError(TransferError):
    """Dynamic skip-list or export.db verification failed; spool prune aborted."""


class RemoteLibraryMismatchError(TransferError):
    """Remote destination marker belongs to a different Photos library UUID."""


class RemoteCommandNotAllowedError(UnsafePathError):
    """A remote probe command is not on the fixed read-only program allow-list."""


class ImmichApiError(CloudAlbumSyncError):
    """An Immich REST API call failed; `status_code` is set when the server answered."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MetadataBridgeError(CloudAlbumSyncError):
    """Metadata reconciliation or Photos write-back failed."""


class ArchiveManifestError(CloudAlbumSyncError):
    """`cas-manifest.json` cannot be used; messages never contain file content."""


class ArchiveManifestFormatError(ArchiveManifestError):
    """The manifest is damaged, too large, or breaks a rule of its format."""


class ArchiveManifestVersionError(ArchiveManifestError):
    """The manifest has a format version that this release does not support."""
