# ADR-0006: Archive Manifest and Restore Check

- **Status:** Accepted
- **Date:** 2026-12-26 (version 2 with person names: 2026-12-27)

## Context

The NAS archive holds the photo files and, by default, XMP sidecars with keywords. It does not hold album membership or favorites: `build_osxphotos_command` passes `--sidecar XMP` without `--favorite-rating`, and Immich does not know the Apple albums. If the Mac is lost, both are lost, and nothing reports the gap.

The transfer and a restore check (`cas restore --verify`) need one definition of what the archive must contain. This ADR defines it. `src/cloudalbumsync/archive_manifest.py` implements the format; the upload and the check are separate changes (epic #128) and follow the rules below.

## Decision

### 1. File format

`cas-manifest.json` sits next to `.cas-library.json` in `nas.remote_path`. It is one compact JSON object with sorted keys, in ASCII with `\u` escapes.

| Field | Content |
| --- | --- |
| `schema_version` | `2` |
| `library_uuid` | UUID of the Photos library, as in `.cas-library.json` |
| `generated_at` | Unix time at which this content was written |
| `assets` | One entry per archived photo |

Each asset has these fields:

| Field | Content |
| --- | --- |
| `uuid` | Photos UUID in upper case, listed once |
| `relpaths` | Every file of the photo, relative to `nas.remote_path`, exactly as `rsync` sent it (no Unicode normalization) |
| `apple_mod_ts`, `metadata_sig` | The existing signature pair from `SyncedAssetRecord` |
| `in_library` | `false` once the photo is no longer in the Photos library |
| `metadata` | `null` when unknown, otherwise `albums`, `keywords`, `favorite` and `persons` |

- An album is `{"folders": ["Immich", "Travel"], "title": "2026-Alps"}`. It is never one joined string, because folder names and titles may contain `/`. Names keep their spelling; `normalize_album_name` is used only to compare them.
- Unknown metadata is `null`, never empty lists. Otherwise a photo that was never looked up would seem to have no albums.
- `persons` lists the names of the people in the photo as Photos spells them, without unnamed people. An empty list means that nobody in the photo has a name. `null` means that the names are unknown, or left out because `spool.xmp_person_names` is `false`.
- The writer sorts every list and drops duplicates, so the same content gives the same bytes apart from `generated_at`. The content digest is the SHA-256 of the same JSON without `generated_at`.
- Any change to the fields needs a new `schema_version`.

| Version | Change |
| --- | --- |
| 1 | First format, without `persons` |
| 2 | Adds `persons` to the metadata of each photo |

### 2. Strict reader

- The reader refuses invalid JSON, wrong types, missing or unknown fields, invalid or repeated UUIDs, absolute, empty or `..` paths, and files above 128 MiB. A library of 100,000 photos needs about 35 MB. The writer applies the same rules, so it never produces a file that cannot be read.
- Versions 1 and 2 are read, each with exactly its own fields: `persons` is required in version 2 and refused in version 1. The names in a version 1 file are unknown. The transfer always writes version 2.
- Unknown fields are refused because rewriting the file would silently drop them.
- File names with a backslash, a control character or invalid UTF-8 are accepted. One such photo must not make the whole manifest unreadable; the check reports its files as not verified if it cannot ask the NAS about them.
- An unsupported version is a different error (`ArchiveManifestVersionError`) from a damaged file (`ArchiveManifestFormatError`), because the fix differs: update CloudAlbumSync, or replace the file.
- Error messages name the position of the damaged field, for example `assets[12].relpaths[0]`, and never file content.

### 3. When it is written

- After each successful transfer, including one with an empty spool, and after the skip list, the file records and pruning (ADR-0001). A manifest problem never fails a transfer, blocks pruning or changes the skip list.
- Only when the content digest changed, or the file is missing or empty on the NAS. An old `generated_at` therefore means that nothing changed, not that the archive is out of date.
- It lists every asset in `synced_assets`. A photo that left the library stays listed with `in_library: false` and its last known metadata, because its files stay on the NAS.
- `schema_version` is part of the content digest, so the first transfer after the upgrade replaces a version 1 file once. It keeps every entry with its metadata, including photos that left the library.
- If the snapshot does not record names, for example because an earlier version saved it, the names from the previous manifest are kept. This differs from missing album folders, which skip the update. If the snapshot records that nobody is named, the earlier names are removed.
- With `spool.xmp_person_names: false`, every `persons` value is `null`, including names from an earlier manifest, so the next transfer replaces the file on the NAS. Names of photos that left the library are then gone from the manifest for good; the others return from the snapshot if the setting is turned on again.
- A run without a local copy of the last manifest, or without a record of an upload to this NAS folder, reads the manifest on the NAS first and keeps its entries. If that file is damaged, unreadable, from a newer version or from another library, it is not overwritten. Other runs only check that the file exists and is not empty, because reading it every time would be slow.
- A photo that is in neither the snapshot nor an earlier manifest has unknown metadata. It counts as still in the library only if it was archived after the snapshot was saved.

### 4. Where each field is recovered from

| Field | Source in the archive |
| --- | --- |
| Files | The NAS listing: each path in the manifest is looked up on the NAS |
| Albums | The manifest |
| Favorites | The manifest, their only copy on the NAS |
| Person names | The manifest, and the XMP sidecar for photos exported with names. The restore check does not compare them |
| Keywords | The XMP sidecar or the manifest; keywords found only in the manifest are also counted separately |

### 5. How percentages are calculated

- Percentage = recovered items / items the live library has, counted only for photos that are in the manifest.
- One item is: for files, one photo with all its recorded files; for keywords, one photo and keyword; for favorites, one photo that is a favorite in Photos; for albums, one photo and album, compared by folders and title.
- Percentages are rounded down, so 100% means that everything was recovered. A field without items has no percentage.
- An item that could not be checked is counted as not verified, never as recovered. Unknown metadata recovers nothing, so the albums and favorite of that photo are missing; its keywords can still come from the sidecar. A photo without recorded files is missing.
- A file that exists but is empty is missing.
- A photo is missing as soon as one of its files is, even if another file could not be checked.
- A keyword that was not found is missing if every sidecar of the photo was read or is known to be absent, and not verified otherwise.
- A keyword counts as found only in the manifest if no sidecar of the photo has it, including when a sidecar is missing or damaged. It is not counted there while a sidecar is not verified.
- Every listed sidecar is counted as read, unreadable (missing, damaged or refused) or not verified. These counts explain the keyword result and do not change a percentage.
- An album that Photos reports without its folders is not verified, because a title alone does not prove a match.
- Photos that are not archived yet are shown as a separate count and do not lower a percentage. Extra items in the archive do not lower one either; the files of photos that left the library are looked up too, and shown as a separate count.

### 6. Who can read it

The manifest holds album names, keywords, file names and the names of people. The local copy and the file on the NAS have mode `0600`: only the NAS account that CloudAlbumSync uses, and administrators of the NAS, can read it. It is not encrypted. An Immich container that runs as root and mounts the folder can read it too.

Person names are stored in the manifest on the NAS, its local copy, and `photos_snapshot.json` in `state_dir`, all with mode `0600`. The snapshot keeps them even with `spool.xmp_person_names: false`, because it never leaves the Mac. Names never appear in errors, warnings or command output. The README lists the places outside this ADR, such as sidecars and `export.db`.

## Not Covered

- Album order, empty albums, smart albums and shared album comments.
- Two albums with the same folders and title. They count as one.
- Importing the archive into a Photos library.
- File contents and sizes. `--probe-remote` compares a sample of them.

## Rejected Alternatives

- **`--favorite-rating` in the sidecars.** It stores favorites as star ratings, which other software shows as ratings, and does nothing for albums.
- **Album names as joined paths.** `Trips/Alps` could be a title or an album in a folder.
- **Skipping damaged entries while reading.** The check would report on a part of the archive as if it were all of it.

## Consequences

- Albums and favorites survive the loss of the Mac once the manifest is uploaded.
- An older release cannot read a manifest of a newer version. It stops with a clear message and leaves the file alone. This is intended: a release from before version 2 that finds a version 2 file does not replace it and says to update CloudAlbumSync.
