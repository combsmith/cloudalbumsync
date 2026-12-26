# ADR-0005: Incremental Immich Polling with a Server-Side Watermark and Full-Sweep-Only Removals

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

The LaunchAgent runs a bridge tick every 30 minutes. Reading every album and asset of a 100k-asset library each time took about 1,500 requests in v0.1.0, although almost nothing changes between two ticks. Reading less is risky: the reconciler treats "not in the desired set" as "remove", so a partial view could undo albums, and a wrong removal can look like a user deletion and leave a tombstone (ADR-0002).

Facts about Immich that shape the design:

- Adding an asset to an album does not change the asset's `updatedAt`. Removing one does not change the album's `updatedAt` either.
- Trashed and deleted assets do not appear in search results, so their absence cannot be told apart from "did not change".
- `updatedAfter` (flat search) and `filter.updatedAt.gte` (structured search, 3.2.0 and later) are both inclusive.
- The sync stream (`/api/sync/stream`), which reports deletions, rejects API keys.

## Decision

1. **Two kinds of run.** A `full` sweep reads all albums and external assets. An `incremental` tick reads the album list, the albums whose change fields moved, and the assets updated since the watermark. A run is full when it is forced, when `immich.full_reconcile_interval_hours` has passed, when there is no usable saved state or watermark, when a setting in the fingerprint changed, or when the server version cannot be determined.
2. **Watermark rule.** The watermark is the newest `updatedAt` that the asset search returned, never the local clock, because the two clocks may differ. Incremental ticks ask from the watermark minus `WATERMARK_OVERLAP` (10 minutes), which covers transactions that commit late and assets edited during a long scan. The overlap repeats a few assets, which is harmless because reconciling is idempotent. The watermark is saved together with the album cache, only after write-back finished without an error, so changes seen by a failed run are requested again. Incremental ticks never move it back.
3. **Removal rule.** Only full sweeps plan removals. An incremental tick suppresses them for every album.
4. **Records of a tick.** A tick builds records from the changed assets and from assets newly listed in a changed album (members now, minus cached members). Album names come from the complete membership map, cache included. A record that is present only because of its album has no `favorite`: a newer RAW, JPEG or Live Photo sibling may be missing from the tick and would win in a full sweep.
5. **Mount canary.** Incremental ticks keep the live and matched counts of the last full sweep in `immich_canary.json`.

## Rejected Alternatives

- **Removals on incremental ticks for albums that were read completely.** One Apple photo can have several Immich assets, and a tick may see only some of them, so a complete album is not enough to prove a removal.
- **Local clock as watermark.** Clock skew between the Mac and the server would silently skip changes.

## Consequences

- A typical tick needs fewer than 10 requests. `tests/test_incremental_sync.py` asserts this on both benchmark libraries and checks the removal, tombstone and convergence rules on seeded random histories.
- Removals and album renames reach existing photos at the next full sweep, by default within about a day.
- If all Immich assets of a photo are deleted before a waiting removal was applied, the photo stays in that album in Photos. Assets missing from Immich never cause an operation, in either kind of run.
- A tick judges a change once, against the current Photos snapshot, which is reused for up to `photos.snapshot_max_age_hours`. If the bridge removed a photo from an album and it is added again in Immich while that snapshot still shows it there, a full sweep with a fresh snapshot adds it. The same applies to a parked write for a photo that was missing from Photos.
- After a bulk change that gives many assets the same newest `updatedAt`, ticks read all of them again until a later edit moves the watermark past the overlap.
- If the server clock was ahead and is then corrected, ticks miss edits until the server time passes the watermark again. Full sweeps still apply them.
