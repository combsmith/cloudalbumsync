# ADR-0008: Export, Archive and Display of Hidden Photos

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

Apple Photos keeps hidden photos in a locked album. `cas` exports them like any other photo, so Immich shows them in the timeline, among people and in memories, and to partners.

[Discussion #173](https://github.com/combsmith/cloudalbumsync/discussions/173) proposes a `photos.hidden_policy` setting. Its strongest objection is that `cas` is a backup tool: excluding hidden photos loses their backup, and a changed default affects users whose hidden photos are already in Immich. This ADR compares the options before any export code changes. Nothing described under Decision is implemented yet.

### Facts that limit the design

Read from the source of osxphotos v0.78.3 and Immich v4.0.1, not tested on a running server.

| Id | Fact | Source |
| --- | --- | --- |
| F1 | osxphotos leaves out hidden photos only when asked to, and `cas` does not ask. | [`photoquery.py`](https://github.com/RhetTbull/osxphotos/blob/v0.78.3/osxphotos/photoquery.py#L565-L568), [`spool.py`](https://github.com/combsmith/cloudalbumsync/blob/dd0764bf74c99c61cdeb6ffb6c99b119b2174a11/src/cloudalbumsync/spool.py) (`build_osxphotos_command`) |
| F2 | osxphotos applies `--hidden` and `--not-hidden` first and then adds all frames of each selected burst without checking them. The skip list is applied after that. | [`photoquery.py`](https://github.com/RhetTbull/osxphotos/blob/v0.78.3/osxphotos/photoquery.py#L863-L873), [`export.py`](https://github.com/RhetTbull/osxphotos/blob/v0.78.3/osxphotos/cli/export.py#L1971-L1976) |
| F3 | An API key with the `asset.update` permission can archive the assets of its own account and return them to the timeline. | [`asset.controller.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/controllers/asset.controller.ts#L56-L66), [`access.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/utils/access.ts#L235-L237) |
| F4 | An API key cannot find a locked asset or change it back, because that needs a session unlocked with a PIN. Locking also removes the asset from all albums. The update request itself does not check for an unlocked session, so a key could lock an asset but not undo it. | [`access.repository.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/repositories/access.repository.ts#L189-L202), [`search.service.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/services/search.service.ts#L85-L87), [`asset.service.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/services/asset.service.ts#L142-L193) |
| F5 | Archived assets are left out of the timeline, people and memories. | [timeline page](https://github.com/immich-app/immich/blob/v4.0.1/web/src/routes/(user)/photos/%5B%5BassetId=id%5D%5D/+page.svelte#L35), [`person.repository.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/repositories/person.repository.ts#L163-L167), [`memory.repository.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/repositories/memory.repository.ts#L89) |
| F6 | Archived assets still appear in search, which by default leaves out only locked ones. Search also covers partners shown in the user's timeline. | [`search.service.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/services/search.service.ts#L107-L117), [`getUserIdsToSearch`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/services/search.service.ts#L364-L375) |
| F7 | A partner cannot open an archived asset through partner sharing, but members of an album that contains it still can. | [`access.repository.ts`](https://github.com/immich-app/immich/blob/v4.0.1/server/src/repositories/access.repository.ts#L148-L229) |
| F8 | Immich scans import paths recursively. | [`libraries.md`](https://github.com/immich-app/immich/blob/v4.0.1/docs/docs/features/libraries.md#import-paths) |

Two earlier decisions also apply:

- The manifest reader refuses unknown fields ([ADR-0006](0006-archive-manifest-and-restore-check.md)). A new field needs a new `schema_version`; older releases refuse a newer version (`ArchiveManifestVersionError`), while newer releases keep reading earlier versions with their own fields.
- Hidden photos are not added to mirrored albums ([ADR-0007](0007-forward-album-mirror.md), D8). This is currently a proposed default pending confirmation in phase 2 measurement, so it may be revisable with the hidden photos policy.

## Decision

### Policies

`photos.hidden_policy` has three values:

| | `include` | `exclude` | `separate_folder` |
| --- | --- | --- | --- |
| Export | Like any other photo, as today | Not exported | Exported to a separate NAS folder |
| Backup | Complete | None for hidden photos, except files exported earlier | Complete, in two folders |
| What Immich shows | Hidden photos appear like any other | No newly exported hidden photos | No newly exported hidden photos, as long as no import path covers the separate folder |
| Existing installation | Nothing changes | Files already on the NAS stay there but are no longer updated. Their assets in Immich are archived (H4) | Files already in the main folder stay there, and the photo is also exported to the separate folder. Their assets in Immich are archived (H4) |

With `exclude` and `separate_folder`, the osxphotos filter is not enough because of bursts (F2). The skip list must also name the hidden photos, and for the export to the separate folder the visible ones.

### Defaults

H1 to H8 are defaults, to be confirmed or changed by the phase 2 measurement ([#187](https://github.com/combsmith/cloudalbumsync/issues/187)) before this ADR is accepted.

| Id | Question | Default (to be confirmed) |
| --- | --- | --- |
| H1 | Which policy applies by default? | New configurations from `cas init` and `cas setup` say `separate_folder`. An existing configuration without the setting keeps `include`, and `cas doctor` points to the setting. |
| H2 | Where do hidden photos go? | To a folder next to the main one, `<nas.remote_path>-hidden`. |
| H3 | How visible is the missing backup with `exclude`? | Every export reports the number of hidden photos without a copy on the NAS. |
| H4 | What about photos already in Immich? | `cas` archives them once in Immich, records their asset IDs locally, and reports it. It never deletes or moves a file. |
| H5 | What if a photo is unhidden? | `cas` returns it to the timeline only if that local record shows `cas` archived it (to be added in Phase 2 alongside H4 and H6, since Immich does not record who archived an asset). The copy in the hidden folder stays. |
| H6 | What if someone moves an archived photo back to the timeline in Immich? | Because H4 records handled asset IDs, `cas` leaves the photo alone instead of re-archiving it on the next run. |
| H7 | How does the archive record that a photo was hidden? | By the separate folder and its own manifest. The manifest gets no new field. |
| H8 | Where do counts of hidden photos appear? | Only in the user's own `cas doctor`, `export` and `sync` output, not in `cas status`, MCP or `cas doctor --redact`. |

### Answer to the objection

- **Lost backup:** the default for new configurations is `separate_folder`, which keeps the backup. Only a user who chooses `exclude` gives it up, and every export then reports how many hidden photos have no copy (H3).
- **Changed default:** an upgrade changes nothing, because an existing configuration keeps `include` (H1). Its hidden photos therefore stay visible in Immich until the user chooses another policy. `cas doctor` points to the setting so that this is a choice.
- **Photos already in Immich:** after the user changes the policy, `cas` archives them, which can be undone, and deletes nothing (H4).

## Consequences

- Archiving is weaker than never showing a photo. The owner still finds it through search (F6), members of a shared album can still open it (F7), and its file stays in the folder that Immich reads. By the source, a partner's search may list it although the partner cannot open it. Phase 2 checks what a partner really sees.
- H4 and H5 need an API key with `asset.update`. The bridge only reads from Immich today.
- `separate_folder` needs a NAS account that may create a folder next to `nas.remote_path`, or a user who creates it.
- An Immich import path that covers the parent folder also shows the separate folder (F8).
- The separate folder is not encrypted. Anyone who can read it on the NAS can see the photos.
- A photo that is hidden or unhidden after its export can be in both folders and use space twice.
- With `include` or `exclude`, the archive does not record that a photo was hidden (H7).

## Rejected Alternatives

- **Immich's locked folder.** `cas` could not check the result or return an unhidden photo to the timeline, and the photo would lose its albums (F4).
- **Deleting files or assets.** The NAS may hold the only other copy, and a photo hidden by mistake would lose its backup.
- **A hidden flag in the manifest.** It needs a new `schema_version`, which makes the manifest unreadable for the current release. For the `separate_folder` policy, the separate folder and its manifest already record which photos were hidden. For `include` or `exclude`, a manifest flag would be needed to record this fact, but the `schema_version` barrier applies equally.
- **A subfolder of `nas.remote_path`.** Immich would scan it with the main folder (F8), unless every user added an exclusion pattern.
