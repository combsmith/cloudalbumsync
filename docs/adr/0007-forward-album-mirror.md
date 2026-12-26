# ADR-0007: Forward Album Mirror from Photos to Immich and Album Ownership by Prefix

- **Status:** Proposed
- **Date:** 2026-12-26

## Context

The bridge copies albums from Immich to Photos (ADR-0002). A planned forward mirror copies the user's own Photos albums the other way, to Immich. If both directions could write to the same album, each would see the other's writes as user edits: albums would echo back and forth, and a removal on one side could undo an addition on the other.

This ADR fixes which direction owns which albums before any mirror code exists. The discussion that proposed the mirror calls this document ADR-0004; that number, 0005 and 0006 are taken.

## Decision

### Ownership

- The **bridge** (Immich to Photos) owns the albums under `photos.managed_album_prefixes`, by default `Immich/`.
- The **mirror** (Photos to Immich) owns the Immich albums under `forward_mirror.album_prefix`, by default `Photos/`.

### Anti-loop rule

1. The bridge acts only on managed prefixes.
2. The mirror writes only under its own prefix.
3. The two never overlap: neither prefix may start with the other, compared after NFC normalization and case folding.
4. The mirror skips every Photos album that is managed, judged by its full folder path, and every Photos album whose id the ledger recorded as created by the bridge, even if the managed prefix has changed since.

### Enforcement in the configuration and the bridge

- Loading a config with a `forward_mirror` section fails when the prefixes overlap, when the prefix is not a non-empty string ending in `/`, or when the section has an unknown key. A misspelled safety setting must not be ignored.
- Without the section nothing is checked. A user may already use `Photos/` as a managed prefix, and failing that config on upgrade would stop their syncs.
- With the section, the bridge does not read the membership of Immich albums under the forward prefix. Otherwise each mirror write would make the bridge read that album again, and one unverified mirror album would keep a full sweep from being saved (ADR-0005). The prefix is not part of the bridge's config fingerprint, because it does not change what the bridge plans.

### Mirror behavior

D1 to D8 are defaults, to be confirmed by the measurement story before this ADR is accepted.

| Id | Default (to be confirmed) |
| --- | --- |
| D1 | The Immich album name is the prefix, the Photos folder names and the album title, joined with `/`. |
| D2 | Only regular albums are mirrored: no iCloud Shared Albums, managed albums or names in `photos.protected_albums`. |
| D3 | Two Photos albums that result in the same Immich name are both skipped and reported. |
| D4 | An existing Immich album with that name is used only if the API key's account owns it and it is the only one with that name. |
| D5 | Photos wins inside the prefix: what is deleted in Immich is added again. |
| D6 | All visible Immich files of a photo are added. |
| D7 | Renaming an album in Photos fills a new Immich album. The old one stays, and no album is ever deleted. |
| D8 | Hidden photos are never added. |

- By default the mirror only adds photos and removes nothing.
- It fails closed: when too few photos can be matched to Immich assets, it writes nothing.
- The API key needs the permissions `album.create` and `albumAsset.create`, plus `albumAsset.delete` if removals are turned on.

## Consequences

- An Immich album that a user names under the forward prefix is never copied to Photos while the section is present.
- Changing `photos.managed_album_prefixes` does not hand albums the bridge created over to the mirror, because their ids stay in the ledger.
- After a rename in Photos, the user deletes the old Immich album by hand.
- The mirror needs more API key permissions than the bridge, which only reads from Immich.
