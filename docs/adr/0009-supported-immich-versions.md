# ADR-0009: Immich Versions That `cas` Is Tested With

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

`cas` uses nine endpoints of the Immich API. Nothing lists what it needs from them, so a change in a new Immich release is found by hand on a real server. [Discussion #215](https://github.com/combsmith/cloudalbumsync/discussions/215) proposes a contract in code, a corpus of API excerpts per release that CI checks it against, and a version check in `cas doctor --probe-immich`. All three need the same rule for which versions count as tested.

This ADR sets that rule. The contract (`immich_contract.py`), the corpus and the doctor check do not exist yet; they are planned in [epic #220](https://github.com/combsmith/cloudalbumsync/issues/220).

### Facts

Read from the published `open-api/immich-openapi-specs.json` of each release, not tested on a running server. "Same" means the same for the endpoints and fields `cas` uses.

| Id | Fact |
| --- | --- |
| F1 | 3.0.0 to 3.1.0 are the same, [3.2.0](https://github.com/immich-app/immich/blob/v3.2.0/open-api/immich-openapi-specs.json) to 3.4.3 are the same, and [4.0.0](https://github.com/immich-app/immich/releases/tag/v4.0.0) and 4.0.1 are the same. |
| F2 | 3.2.0 added the search fields `filter` and `cursor` and deprecated the flat search fields, such as `page` and `isOffline`. Immich has announced no date for their removal. |
| F3 | 4.0.0 made `name` of users and people nullable. The spec and the [migration guide](https://immich.app/blog/v4-migration) say that v5 will return null instead of an empty string. |
| F4 | The spec on Immich `main` (commit [`9fb8ce7`](https://github.com/immich-app/immich/blob/9fb8ce76f51f86d7d84e876dc7628e8fc3f00278/open-api/immich-openapi-specs.json), 2026-12-26) has the version `4.0.0-rc.0` and is the same as 4.0.1. There is no v5 spec. |
| F5 | `GET /api/server/version` returns `major`, `minor` and `patch` in every release from 3.0.0. `featureLevel`, which counts independently of the release, is in the spec only from 3.4.0, although its history note there says 4.0.0. |

## Decision

### Tested range

The tested range is Immich **3.0 to 4.0**, both included.

- **Tested means:** the contract holds against the published API of the releases in the corpus. Every endpoint and field `cas` needs is there, with a type, null and required flag that `cas` accepts.
- **Tested does not mean:** that `cas` was run against such a server, or that Immich behaves the same behind an unchanged API. For example, a job that moves assets to the trash instead of deleting them can have the same API. Checks on real servers remain separate work ([ADR-0004](0004-macos-testing-and-hardware-gating-strategy.md), tier 4).

The corpus does not need a file for every release in the range. It starts with 3.0.0, 3.2.0, 3.4.3 and 4.0.1: the first release of each of the two 3.x shapes, the last 3.x release, and the newest release (F1).

### Comparing a server with the range

Only **major and minor** are compared. When 4.0.1 is the newest tested release, 4.0.7 counts as tested and 4.1.0 is newer. At the lower end, every 3.0.x is in the range and 2.7.5 is older.

- **Reason:** no patch release compared so far changed anything `cas` uses (F1), and Immich often publishes several per month. A warning that appears for each of them, and is almost always wrong, would be ignored when it matters.
- **Alternative:** comparing the patch number too. This matches the Discussion's wording, "newer than anything `cas` was tested against", more literally, but would warn several times a month. A maintainer can still choose it when reviewing this ADR.
- **Accepted risk:** if a patch release does change the API, doctor still reports it as tested.
- The pre-release number is ignored, so 4.1.0-rc.1 counts as 4.1 and 4.0.0-rc.0 as 4.0.
- `featureLevel` is not used, because servers before 3.4 do not send it (F5).

### Outside the range

Doctor informs, and **no command refuses to run because of the range**. A newer server usually works, and stopping a backup over a version number would do more harm than a request that fails.

| Server | `cas doctor --probe-immich` | Other commands |
| --- | --- | --- |
| Newer than the range | State `newer`, with a hint that `cas` may still work and to update `cas` if something fails | Run as on the newest tested release |
| Older than 3.0 | State `older`, never `ok`, because `ok` would claim a test that never ran | Run. The existing code for 2.x stays, for example reading album members from `GET /api/albums/{id}`. It is **untested, not unsupported** |
| Version unknown | State `unreachable` or `error`, never `ok` | Run as today: the bridge uses the flat search and makes a full sweep |

None of these states changes a health layer or the exit code.

A command may still stop when the server lacks a function it needs, inside the range too. `cas bridge --plan-stacks` needs the structured search of 3.2.0 and also stops if the version is unknown. Such a limit belongs to that function, not to the tested range.

### Adding a release

A new minor or major release needs a corpus file, even if nothing `cas` uses has changed. A patch release needs one only if it changes something `cas` uses.

1. Wait for the final release. Pre-releases are not added.
2. Generate the file from the published spec at the release tag, and record the tag and commit in the README of the corpus.
3. Run the contract check. If it fails, fix the client or the contract, **never the file**.
4. If the release is the newest, raise the newest tested release in `immich_contract.py`. A later 3.x release is inside the range as soon as it appears, so it needs a file although doctor does not ask for one.
5. Update the tested range in this ADR and in the README, and add a CHANGELOG bullet.

### Dropping a release (proposal)

The Discussion gives no rule. This one is a proposal, to be confirmed in the review of this ADR:

- Only the oldest major version is dropped, as a whole, and only if at least two newer major versions stay in the range.
- The major version that becomes the oldest must have been out for at least six months, so that users had time to update.
- For example, 3.x may be dropped once 5.0 is tested, but not before 2027-06-18, six months after 4.0.0.

Dropping a version moves the lower end of the range and removes its files. Its servers then get the state `older`. Removing client code for them is a separate decision.

### No snapshot of Immich `main`

The Discussion asks for a snapshot of `main` as "v5". It would be a second copy of 4.0.1 under another name and prove nothing about v5 (F4). It would also change at any time and never be a release that a user runs.

Instead, tests derive a **"next major" shape** from the newest corpus file, using only what Immich has announced or marked in its spec:

- nullable fields contain null instead of an empty string (F3),
- deprecated request fields are rejected (F2),
- deprecated answer fields are left out.

This shape is a test aid, not a prediction of v5. It is not stored in the corpus and never counts as a tested release.

### Content of a corpus file

A file holds **names, types and flags only**, for the endpoints and fields in the contract:

- the release version and a digest of the content,
- methods, paths, and parameter and field names,
- types, allowed values, and the null, required and deprecated flags,
- the name of the API key permission.

It never holds descriptions, examples, history notes or any other text from Immich, and a full spec is never committed. Immich is licensed under AGPL-3.0 and this repository under MIT, so text written by Immich must not be copied here. The facts needed to talk to the API are enough for the check, and small files keep each diff readable.

## Consequences

- Until someone adds a file for a new minor release, its users see `newer`, even if nothing `cas` needs has changed. Nothing reports new Immich releases automatically.
- `ok` in doctor says that the API fits, not that everything works. The README has to say so when the check is added.
- With an unknown version, `cas` sends the deprecated flat search even to a new server. If Immich removes those fields, searches fail in that case.
- If the review changes a rule here, this ADR takes precedence over the text of the stories in the epic.
