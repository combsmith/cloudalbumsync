# CloudAlbumSync — macOS Photos Library to NAS & Immich Sync

**CloudAlbumSync** (`cloudalbumsync` / `cas`) syncs a local macOS Photos library — including libraries synced via the iCloud service — to a NAS and self-hosted [Immich](https://immich.app/) External Library using a two-phase local APFS travel spool, `openrsync`-compatible transfers, and provenance-ledgered metadata write-back.

> [!NOTE]
> Unreleased preview / waitlist: [cloudalbumsync.combsmith.com](https://cloudalbumsync.combsmith.com/).

## Architecture

```text
  macOS Photos Library (Photos.sqlite, read-only WAL canary)
          │
          ▼
  ┌────────────────────────────────────────────────────────┐
  │ Phase 1: Local APFS Spool (spool.py + osxphotos)       │
  │  • Disk circuit-breaker (free_min_gb / max_gb)         │
  │  • Collision-proof {original_name}_{uuid8} filenames   │
  │  • Signature-aware dynamic skip_uuids.txt              │
  │  • Adaptive stall watchdog + offline pause             │
  └──────────────────────────┬─────────────────────────────┘
                             ▼
  ┌────────────────────────────────────────────────────────┐
  │ Phase 2: NAS Transfer (transfer.py + openrsync/SSH)    │
  │  • BatchMode + StrictHostKeyChecking + .cas-library.json │
  │  • Skip-list-before-prune invariant + pre-manifest     │
  │  • Post-prune sqlite3.backup() DR snapshot             │
  │  • cas-manifest.json: albums, keywords, favorites      │
  └──────────────────────────┬─────────────────────────────┘
                             ▼
  ┌────────────────────────────────────────────────────────┐
  │ Phase 3: Metadata Bridge (immich.py / reconciler.py)   │
  │  • immich_api (default, NFC path index) or jsonl_queue │
  │  • Two-phase WAL-lag confirmation + tombstones.json    │
  │  • JXA argv batch applier + PhotoKit removal helper    │
  └──────────────────────────┬─────────────────────────────┘
                             ▼
  Observability: `cas status`, `cas doctor --redact`,
                 SwiftBar, static CSP HTML, stdio MCP
```

## Quick Start

1. Install Python `>= 3.11`, then install CloudAlbumSync and the external `osxphotos` CLI with [pipx](https://pipx.pypa.io/) or [uv](https://docs.astral.sh/uv/):

   ```bash
   pipx install osxphotos
   pipx install "cloudalbumsync[mcp]"
   # Or with uv:
   uv tool install osxphotos
   uv tool install "cloudalbumsync[mcp]"
   # Or, from a local source checkout:
   pip install -e ".[mcp]"
   ```

   See [Install, Upgrade and Uninstall](#install-upgrade-and-uninstall) for the Homebrew formula and for upgrades.

2. Run the guided setup in your own terminal. It asks for each setting, checks every answer, and writes `~/.config/cloudalbumsync/config.yaml` and the API key file `secrets.env` (both mode `0600`). It then tests the result and offers scheduling. The API key is typed with echo off and is never accepted as a command-line option:

   ```bash
   cas setup
   ```

   Before writing, setup checks your answers live. If the NAS host key is unknown, it shows the SHA256 fingerprint and adds the key to `known_hosts` only after you type `yes`. It then checks SSH access, the remote path, and that Immich asset paths are under `external_root`, without changing anything on the NAS. If a check fails you can edit, retry, save anyway, or cancel. Reading the Photos library needs Full Disk Access for your terminal.

   After writing, setup runs the `cas doctor --redact` checks and the equivalent of `cas sync --dry-run`, and shows a short result for each. macOS may ask whether your terminal may control Photos (Automation). A doctor `ERROR` or a failed dry run exits non-zero and shows a fix for each problem; the files stay in place. A `WARN` does not fail setup.

   When both pass, setup offers two optional steps:

   - **LaunchAgents:** the same as `cas launchd install`. Scheduled runs need their own Full Disk Access and Automation grants, so setup names the Python binary to allow.
   - **SwiftBar plugin:** a link in a plugin folder you choose. An existing file or link is replaced only after you say yes.

   For unattended setup, put the settings in a YAML answers file (same section layout as `config.yaml`: `state_dir`, `spool.dir`, `photos.library_path`, `nas.{host,user,port,remote_path}`, `immich.{url,external_root}`, plus the optional keys below). The API key comes from `CLOUDALBUMSYNC_IMMICH_API_KEY` or an existing secrets file, never from the answers file:

   ```bash
   cas setup --answers answers.yaml
   ```

   With `--answers`, the NAS host key must already be in `known_hosts`. An unknown host key, a failed check, or an Immich path mismatch exits non-zero and writes nothing. These optional keys are all off by default:

   | Key | Effect |
   | --- | --- |
   | `replace_existing: true` | Replace an existing `config.yaml` or stored API key |
   | `immich_readonly_mount_confirmed: true` | Confirm the `:ro` mount and skip the warning |
   | `install_launch_agents: true` | Install the LaunchAgents after a successful dry run |
   | `swiftbar_plugin_dir: PATH` | Link the SwiftBar plugin into this existing folder |
   | `swiftbar_replace_existing: true` | Let that link replace an existing file or link |

   **Manual path:** `cas init` writes the documented starter file (mode `0600`) with placeholder values for you to edit. Then store the API key as described in step 3.

3. `cas setup` stores the Immich API key for you. On the manual path, configure it via environment variable (`CLOUDALBUMSYNC_IMMICH_API_KEY`), `~/.config/cloudalbumsync/secrets.env` (mode `0600`), or macOS Keychain (`security add-generic-password -s cloudalbumsync -a immich -w`). For unattended `launchd` jobs, prefer the `0600` secrets file so locked keychains never stall background runs.

4. Mount your NAS export directory inside Immich **read-only (`:ro`)** as an External Library so Immich never mutates exported media or `.xmp` sidecars, then set `immich.external_root` to that container path. See [Read-Only or Read-Write Mount](#read-only-or-read-write-mount) for what each choice costs.

   When several Photos libraries share a NAS, give each one its own folder, side by side, and create one Immich External Library per folder:

   ```text
   <remote_root>/<name>/YYYY/MM/
   /volume1/photos/main/2026/12/      → Immich External Library "main"
   /volume1/photos/archive/2026/12/   → Immich External Library "archive"
   ```

   Never put one library's folder inside another's: Immich scans import paths recursively, so the inner library's photos would also appear in the outer one. `cas transfer` checks the NAS for this and stops before copying anything.

5. Repeat the health check and dry run at any time, and always on the manual path before you schedule:

   ```bash
   cas doctor --redact
   cas sync --dry-run
   cas launchd install
   ```

   To see the status output without configuring anything, try the sandbox demo:

   ```bash
   cas status --sandbox
   ```

## CLI Commands

| Command | Purpose |
| --- | --- |
| `cas setup [--answers FILE]` | Ask for each setting, check the NAS and Immich, write `config.yaml` plus the `secrets.env` API key (both mode `0600`), run the doctor checks and a dry run, and offer scheduling |
| `cas migrate [--dry-run] [--export-db PATH] [--dedup-uuids PATH] [--problem-uuids PATH] [--snapshot-jsonl PATH] [--bridge-writes-jsonl PATH]` | Import the state of an existing `osxphotos` export and metadata bridge, so that nothing is exported again (see [below](#moving-from-your-own-osxphotos-scripts)) |
| `cas init` | Write starter `~/.config/cloudalbumsync/config.yaml` (mode `0600`) |
| `cas --profile NAME <command>` | Run a command for a [named profile](#several-photos-libraries-profiles) |
| `cas sync [--dry-run] [--ignore-pause] [--full-reconcile]` | Run Phase 1 spool → Phase 2 transfer → Phase 3 metadata bridge |
| `cas export [--dry-run] [--ignore-pause]` | Run Phase 1 local APFS spool export only |
| `cas transfer [--dry-run]` | Run Phase 2 `openrsync` NAS transfer and TOCTOU-safe prune |
| `cas flush [--dry-run] [--ignore-pause] [--full-reconcile]` | Run one reconnect drain tick and opportune bridge tick (scheduled every 30 minutes by the LaunchAgent) |
| `cas bridge [--dry-run] [--full-reconcile]` | Run Phase 3 metadata reconciliation and Photos write-back |
| `cas bridge --plan-stacks [--sandbox]` | Count the photos that Immich shows more than once, without changing anything (see [below](#counting-duplicates-in-immich)) |
| `cas bridge --plan-people` | Count the named people in Apple Photos and Immich, without changing anything (see [below](#counting-named-people-in-immich)) |
| `cas bridge --forward-albums --dry-run` | Show which Immich albums a mirror of your Photos albums would create and fill, without writing to Immich (see [below](#previewing-the-album-mirror)) |
| `cas pause [--hours N \| --indefinite] [--reason TEXT]` | Hold `sync`, `export` and `flush`, including scheduled runs, for 4 hours, `N` hours, or until `cas resume` |
| `cas resume` | Clear the saved pause |
| `cas problems {list,retry}` | Inspect or reset cooling-down / quarantined UUIDs |
| `cas status [--json \| --swiftbar \| --html PATH] [--sandbox] [--probe-remote]` | Render four-layer health status |
| `cas dashboard` | Write the HTML dashboard to `dashboard.html` in `state_dir` (mode `0600`) and open it in the default browser; off macOS, print its path |
| `cas status --all [--json \| --swiftbar]` | Show the status of the default configuration and every [named profile](#several-photos-libraries-profiles) |
| `cas doctor [--redact] [--json] [--probe-remote]` | Run preflight checks (`osxphotos`, `Photos.sqlite`, lock, Python binary identity, profiles that share paths) and show a fix for each NAS or Immich finding |
| `cas doctor --probe-immich` | Also ask Immich which account the API key belongs to and show its name and email as `immich_account` (`--redact` leaves both out). The key needs the `user.read` permission for this check only. The `immich_api` check says whether your Immich version was tested with `cas` (see [below](#tested-immich-versions)). `hidden_exposure` counts the photos hidden in Apple Photos that are in the Immich timeline (`exposed`) or archived there, as of the last saved Photos snapshot; it changes nothing, and `--redact` leaves out the counts. `deleted_exposure` counts, in the same way, the photos that are archived on the NAS but no longer in Apple Photos; `cas` keeps those on purpose. It needs the `cas-manifest.json` that `cas sync` saves in `state_dir`. With `immich.scan_after_transfer` on, `immich_scan_key` tests the scan key (see [below](#checking-the-scan-key)) |
| `cas doctor --schema-fingerprint` | Print only the layout of your Photos database as JSON, safe to post in public (see [below](#sharing-your-photos-database-layout)) |
| `cas restore --verify [--json]` | Check how much of your files, keywords, albums and favorites the archive on the NAS could restore, without changing anything (see [below](#checking-what-the-archive-can-restore)) |
| `cas restore --verify --sandbox [--json]` | Show an example of this check with made-up data |
| `cas launchd {render,install,uninstall,status}` | Manage the `Aqua` LaunchAgents of the default configuration, or of one profile with `--profile`; `install` also records the Python binary that holds your privacy grants |
| `cas launchd {uninstall,status} --all` | Do this for the default configuration and every named profile, including profiles whose file was deleted |
| `cas launchd run-flush` | Start the installed flush LaunchAgent now, or run `cas flush` directly if that agent is not loaded |
| `cas menubar install [--app-dir PATH] [--no-login-agent]` | Build the native [menu bar app](#menu-bar-app) on your Mac and start it now and at each login |
| `cas menubar uninstall [--app-dir PATH]` | Remove the menu bar app and its login agent |
| `cas menubar status [--app-dir PATH] [--json]` | Show whether the menu bar app is installed, signed and started at login, without changing anything |

### Moving from your own osxphotos scripts

If you already export with `osxphotos` and your own scripts, `cas migrate` takes over their state, so the first `cas sync` does not export the whole library again. Stop your scripts, write the config with `cas setup`, and start with a dry run, which changes nothing in `state_dir`:

```bash
cas migrate --dry-run --export-db ~/old/export.db --snapshot-jsonl ~/old/snapshot.jsonl
```

Give at least one of these files. Symlinks are refused:

| Flag | File |
| --- | --- |
| `--export-db` | The `osxphotos` export database. Its photos count as archived, and it is copied to `state_dir` |
| `--snapshot-jsonl` | One JSON object per photo: `uuid`, `original_filename`, `date`, `albums`, `keywords`, `favorite` and optionally `mod_ts` |
| `--dedup-uuids` | Photos never to export because their content is already archived, one UUID per line |
| `--problem-uuids` | Photos that stall the export, one UUID per line. Each new one gets one strike |
| `--bridge-writes-jsonl` | Log of what your bridge wrote: `uuid`, `albums_added`, `albums_removed`, `keywords_added`, `applied_at` and optionally `op_hash` and `status`. An album that a later row removes is not imported |

- `cas` keeps the state it already has: a repeated import adds only what is missing. It stops if `state_dir` has an `export.db` with files that yours does not list.
- A photo is skipped only while its file name, date and modification time match. They come from `--snapshot-jsonl`, then from a snapshot `cas` already saved, then from `export.db`. With only a snapshot newer than your last export, an edit made between the two is not noticed, so export once more with your scripts first.
- `skip_uuids_total` counts matches with a Photos snapshot. Without one it counts only the duplicates; the next `cas sync` reads Photos and works out the rest.

### TCC drift warning after an upgrade

macOS ties the Full Disk Access and Automation grants to the Python binary. When an upgrade changes that binary, scheduled runs may fail, and `cas status`, `cas doctor` and SwiftBar show a TCC drift warning. To clear it:

1. Run `cas doctor` to list the binaries to grant again.
2. In System Settings → Privacy & Security, allow each one under Full Disk Access, and allow it to control Photos under Automation.
3. Run `cas launchd install` again to record the new binary. Only this step clears the warning.
4. For a named profile, run `cas --profile NAME launchd install` instead.

## SwiftBar Menu

With the bundled `swiftbar.15m.sh` plugin, the menu shows the four health layers and these actions:

| Action | Runs | Shown |
| --- | --- | --- |
| Flush Now | `cas launchd run-flush` | When no `cas pause` is active |
| Pause 4 Hours | `cas pause --hours 4` | When no `cas pause` is active |
| Resume | `cas resume` | While a `cas pause` is active |
| Open Dashboard | `cas dashboard` | Always |

- **Flush Now** starts the flush LaunchAgent, which has its own privacy grants, so SwiftBar itself needs no Full Disk Access. Run `cas launchd install` first: without the agent, the flush runs under SwiftBar and macOS can refuse it access to Photos. The action only starts the flush; the menu does not show when it finishes.
- Flush Now follows the [battery](#battery-and-low-power-mode) and [hotspot](#hotspots-and-low-data-mode) rules. With `power.on_battery: pause`, for example, it does nothing on battery.
- The plugin and its actions use the default config file. `cas status --swiftbar` shows no actions with `--config`, `--profile` or `--sandbox`.
- If the path of the `cas` program contains anything other than letters, digits and `. _ / + @ -`, the menu shows a one-line explanation instead of the actions.

## Menu Bar App

`CloudAlbumSync.app` is a small native alternative to SwiftBar for macOS 14 or later. `cas menubar install` compiles it from the bundled source and signs it for your Mac only, so it needs the Xcode Command Line Tools (`xcode-select --install`) but no Apple developer account.

```bash
cas menubar install     # builds ~/Applications/CloudAlbumSync.app and starts it
cas menubar status
cas menubar uninstall
```

- The app runs `cas status --all --json` every 60 seconds and shows the health layers of the default configuration and every named profile. The `menubar` commands therefore refuse `--profile`.
- The icon shows the combined state: a check mark (`ok`), a pause sign (`ok`, with a pause active), an exclamation mark (`warn`), or a cross when the status cannot be read.
- The menu offers Flush Now, Pause 4 Hours, Pause Indefinitely, Resume, Open Dashboard, Refresh Status and Quit. The first five act on the default configuration only, and Flush Now is off while that configuration is paused. As with SwiftBar, run `cas launchd install` first, so that a flush has its own privacy grants.
- After you quit the app, it starts again at your next login. With `--no-login-agent` the command only builds the app, and a login agent from an earlier install stays as it is.
- Run `cas menubar install` again after an upgrade to rebuild the app.
- `uninstall` removes only an app that `cas menubar install` built. If you used `--app-dir`, pass the same folder again.

## Full Sweeps and Incremental Ticks

In `immich_api` mode, each bridge run is one of two kinds, shown as `sweep` in its JSON output:

- A `full` sweep reads every Immich album and also removes photos from Photos albums when they left the Immich album.
- An `incremental` tick asks Immich only for assets updated since the last successful run, plus the albums that changed. It adds photos to albums and sets favorites, but never removes photos from albums.

**A removal made in Immich therefore reaches Photos at the next full sweep, by default up to about a day later.** The same goes for a renamed album: photos already in it get the new album name at the next full sweep. Anything you delete in Photos is noticed on every run with a fresh snapshot and is not added back; if deleted during a snapshot reuse window, it is noticed when the snapshot is refreshed.

```yaml
immich:
  full_reconcile_interval_hours: 24   # 0 makes every run a full sweep
```

A full sweep also runs when there is no usable saved state, when the Immich server version cannot be read, or when the Immich URL, `external_root`, managed prefixes, `protected_albums`, `conflict_policy` or `nested_album_folders` changed. To apply removals now, run `cas bridge --full-reconcile`; add `--dry-run` to only count the planned changes. A scheduled full sweep that fails is tried again on the next run. If a run you forced with `--full-reconcile` fails, pass the flag again. [ADR-0005](docs/adr/0005-incremental-immich-polling.md) explains the design.

`jsonl_queue` mode has no sweeps: removals requested through the queue are applied on every run.

## Queue Files on the NAS

In `jsonl_queue` mode, `cas` reads its metadata changes from the local file `immich.queue_path`. If the pipeline that writes this queue runs on the NAS, let the bridge exchange the files over the same SSH connection as the photos:

```yaml
immich:
  mode: "jsonl_queue"
  queue_path: "~/Library/Application Support/CloudAlbumSync/queue.jsonl"
  remote_sync_dir: "/volume1/pipeline/sync"   # empty (default): only the local file is used
```

The folder must already exist on the NAS. Each bridge run first copies `<remote_sync_dir>/queue.jsonl` (the file name of `queue_path`) over the local file. If the NAS cannot be reached, or the queue there is missing or damaged, the run uses the local copy and shows a warning. With `--dry-run`, the queue is only read, and no file is changed on the Mac or the NAS.

After the write-back, the bridge sends these files to the same folder:

| File | Content |
| --- | --- |
| `mac_bridge_writes.jsonl` | What the bridge wrote to Photos: `uuid`, `op_hash`, `albums_added`, `keywords_added` and `applied_at` per write. Rows with `albums_removed` list albums the bridge removed a photo from; such a row disappears once a later Photos snapshot confirms the removal |
| `mac_writeback_ack.json` | `acked_at`, the number of different photos in this queue (`queue_uuids`), and the totals over all runs of photos written (`applied_total`) and of photos that are waiting because Photos does not have them (`missing_total`) |
| `mac_photos_snapshot.jsonl` | One row per photo: `uuid`, `original_filename`, `date`, `albums`, `keywords` and `favorite`. Sent only when the snapshot changed; it never contains person names |
| `mac_snapshot_meta.json` | `snapshot_sha256`, `snapshot_at` and `photo_count` of that snapshot |

The files have mode `0600`, so the pipeline must run as the user in `nas.user` or as root. A failed transfer only adds a warning, and the next bridge run tries again.

## How Long New Photos Take to Appear in Immich

Immich shows a new photo only after it has scanned the external library, by default once a day at midnight. With `immich.mode: immich_api` and write-back on, the `bridge` line of `cas status` shows how long that takes for you:

```text
new photos visible in Immich after 22.4 h; new photos not seen in Immich yet: 3 (oldest sent 5.2 h ago)
```

- The first number is the median time between sending a photo to the NAS and the first bridge run that saw it in Immich, for photos first seen in the last 7 days. It is an upper limit: the bridge only looks when it runs, every 30 minutes with the default schedule, so the photo may have appeared earlier.
- The second part counts sent photos that no bridge run has seen yet. Some may never appear, for example because of an exclusion pattern in Immich. They stay in this count until their record expires, 30 days after they were sent.
- Neither number changes a health status, and showing them sends no request to Immich. The exact values are under `new_photo_delay` in `cas status --json`, `cas doctor` and MCP `cas_health_status`.

### Scanning every hour

When the median is above 2 hours, `cas doctor` suggests an hourly scan, unless `immich.scan_after_transfer` is on. `cas` needs no additional key for this. Set it in Immich in one of two ways:

- As an administrator, open **Administration > Settings > External Library** and change the cron expression of the periodic scan from `0 0 * * *` to `0 * * * *`.
- On Immich 4 and later, you can instead set this environment variable for the Immich server and restart it. The setting is then locked in the web interface.

  ```bash
  IMMICH_CONFIG_LIBRARY_SCAN_CRON_EXPRESSION="0 * * * *"
  ```

Immich measured scans of unchanged libraries in 4.0.0 as up to 14 times faster than in 3.4.2. Older versions can also scan every hour, but each scan of a large library takes longer.

## Tested Immich Versions

`cas` is tested with Immich 3.0 to 4.0. Tested means that everything `cas` needs is in the published API of these versions. It does not mean that `cas` was run against each of them, or that nothing else can go wrong.

To compare your server with this range, run:

```bash
cas doctor --probe-immich
```

The `immich_api` check asks Immich for its version, without using your API key. This is the name of a check; the setting `immich.mode` also has a value `immich_api`, and the check needs that mode. It shows `server_version`, `oldest_tested` and `newest_tested`, also with `--redact`. Its `state` is one of these:

| State | Meaning |
| --- | --- |
| `ok` | The version is in the tested range. Only the first two numbers count, so a newer patch release of the newest tested version is `ok` too |
| `newer` | The version is newer than the tested range. `cas` may still work; if something fails, update `cas` and read its release notes |
| `older` | The version is older than the tested range. `cas` may still work; if something fails, update Immich |
| `unreachable` | No connection to Immich, or no answer in time |
| `error` | The version could not be read for another reason, for example an unexpected answer |
| `not_applicable` | `immich.mode` is not `immich_api`, so no request is sent |

No state changes the health status or the exit code, and no command refuses to run because of the range. [ADR-0009](docs/adr/0009-supported-immich-versions.md) explains the rule.

## Counting Duplicates in Immich

An edited or RAW photo is exported as several files, and Immich shows each file as its own timeline item. To see how many photos this affects, run:

```bash
cas bridge --plan-stacks             # your library
cas bridge --plan-stacks --sandbox   # synthetic data, no config file or network
```

The command only reads: it changes nothing in Immich, Photos or `state_dir`, does not open the Photos library, and also works with `photos.writeback_enabled: false`. It needs `immich.mode: immich_api` and the `export.db` of an earlier export. It reads the whole external library twice, with about one request per 1,000 assets each time. The output holds counts only, never file names, paths or IDs:

| Field in `stack_plan` | Meaning |
| --- | --- |
| `matched_assets` | Immich assets that belong to a photo in `export.db` |
| `distinct_photos` | Apple photos these assets belong to |
| `multi_asset_photos` | Photos with more than one Immich asset, including Live Photos, whose video needs no stack |
| `stacks_to_create` | Photos whose files could be grouped into one Immich stack, by kind: `edited_original` (edited copy plus original or RAW), `raw_jpeg`, `edited_raw_jpeg` (all three) and `other` |
| `extra_timeline_items` | Timeline items that would disappear if all these stacks were created |
| `skipped_photos` | Photos left out, by reason (next table) |
| `immich_requests` | Requests sent to Immich, including retries |
| `sandbox` | `true` for synthetic data |
| `warnings` | For example, that no asset matched, so `immich.external_root` may be wrong |

| Skip reason | Meaning |
| --- | --- |
| `already_stacked` | At least one of the files is already in an Immich stack |
| `mixed_owner` | The files belong to different Immich users |
| `mixed_favorite` | Only some of the files are favorites in Immich |

Each skipped photo is counted under one reason, the first that applies in this order. `cas` does not create stacks. `--plan-stacks` cannot be combined with `--dry-run` or `--full-reconcile`.

## Counting Named People in Immich

To see whether the names you gave people in Apple Photos arrived in Immich, and whether Immich has duplicates, run:

```bash
cas bridge --plan-people
```

The command only reads: it changes nothing in Immich, Photos or `state_dir`, does not open the Photos library, and also works with `photos.writeback_enabled: false`. It needs `immich.mode: immich_api`, and the `export.db` and saved Photos snapshot of an earlier `cas sync`. The Immich API key needs the `person.read` permission, which only this command uses. The output holds counts only, never names, file names, paths or IDs:

| Field in `people_plan` | Meaning |
| --- | --- |
| `archived_photos_with_names` | Photos in `export.db` with at least one named person |
| `distinct_names` | Different names on these photos |
| `names_in_immich` | How many of these names a person in Immich has |
| `names_missing_in_immich` | How many of these names nobody in Immich has |
| `immich_named_people` | People with a name in Immich, including hidden people |
| `immich_unnamed_people` | People without a name that Immich lists, including hidden people |
| `duplicate_names_in_immich` | Names that more than one person in Immich has; each name counts once |
| `snapshot_age_seconds` | Age of the saved Photos snapshot, which the command does not refresh. Names you changed later are not counted |
| `immich_requests` | Requests sent to Immich, including retries |

- Names are compared as Immich does when it imports faces: upper and lower case are the same, and nothing else is changed. A name whose accents are encoded differently counts as missing, because Immich would create a second person for it.
- Photos can name a person without knowing where the face is. The sidecar then has the name but no face region, so Immich cannot import it, and the name counts as missing unless it is on a person in Immich for another reason.
- Immich lists only the people of the account that the API key belongs to, and leaves out unnamed people with few faces. `immich_unnamed_people` is therefore what you can see in Immich, not every group of faces it found.
- `--plan-people` cannot be combined with `--dry-run`, `--full-reconcile`, `--plan-stacks`, `--forward-albums` or `--sandbox`.

## Previewing the Album Mirror

A planned mirror will copy your own Photos albums to Immich. Writing is not available yet, but you can see what it would do:

```bash
cas bridge --forward-albums --dry-run
```

This needs `immich.mode: immich_api` and a Photos snapshot, which `cas sync` and `cas export` save. It works even when `photos.writeback_enabled` is `false`. It sends only read requests to Immich and prints one JSON result:

- `albums` lists each album to mirror: its Immich name (`Photos/`, then the folder names and title), whether it exists, and its `photos` counts. Every photo is counted once: `already_there`, `to_add`, `hidden`, `not_exported` (not exported yet) or `not_in_immich` (exported, but not found in Immich).
- `membership_verified: false` means that Immich either did not return a valid photo count for that album, or returned fewer photos than counted, so `to_add` may be too high.
- `skipped_albums` counts albums that would not be mirrored: made by the bridge, in `photos.protected_albums`, iCloud Shared Albums, without a title, with an empty folder name or a `/` in a folder name or title, with the same resulting name as another album, or matching more than one Immich album of your own or an album whose owner or id is unclear (`ambiguous_in_immich`; a name with no matching Immich album is planned with `exists: false`).
- `state` is `blocked`, with a `reason` and a `hint` but no plan, when Immich has no assets under `immich.external_root` or fewer than 90% of them match your exported files.
- `snapshot_age_seconds` is the age of the Photos snapshot. The preview does not refresh it.

To use another prefix than `Photos/`, set `forward_mirror.album_prefix`. It must end in `/` and must not overlap `photos.managed_album_prefixes`. The counts of the last result, without album names, paths or ids, are saved to `forward_mirror.json` in `state_dir` (mode `0600`). [ADR-0007](docs/adr/0007-forward-album-mirror.md) explains the design.

## Several Photos Libraries (Profiles)

Keep one named profile per extra library and select it with `--profile`, before the command:

```bash
cas --profile archive init      # writes ~/.config/cloudalbumsync/profiles/archive.yaml (mode 0600)
cas --profile archive doctor    # after you edit that file
cas --profile archive sync --dry-run
```

Names use 1 to 32 lowercase letters, digits and hyphens, and `default` is reserved. In the new file, set at least `photos.library_path`, `nas`, and `immich`. Unless the file sets them, a profile named `archive` uses:

| Setting | Default for the profile `archive` |
| --- | --- |
| `state_dir` | `~/Library/Application Support/CloudAlbumSync-profiles/archive` |
| `spool.dir` | `~/Library/Caches/CloudAlbumSync-profiles/archive/spool` |
| `secrets_file` | `~/.config/cloudalbumsync/secrets.archive.env` |
| `immich.keychain_account` | `immich-archive` |

- Store the profile's Immich key in its own secrets file (mode `0600`, same `CLOUDALBUMSYNC_IMMICH_API_KEY=<key>` line) or Keychain account. A named profile never uses the `CLOUDALBUMSYNC_IMMICH_API_KEY` environment variable, so it cannot pick up another person's key by accident.
- Run `cas --profile archive doctor --probe-immich` to see which Immich account the profile's key belongs to before the first sync.
- To share one key between two of your own libraries, name the same `secrets_file` or `keychain_account` in both files.
- Every profile, including the default configuration, needs its own `state_dir`, `spool.dir`, Photos library and NAS path, and none may be inside another's. Otherwise `sync`, `export`, `transfer`, `flush`, `bridge` and `launchd install` stop before doing anything and name the settings to change; `cas doctor` shows the same result as `profile_isolation`. A profile that cannot be loaded is skipped with a warning.
- `--profile` cannot be combined with `--config`. Passing the profile's file with `--config` does the same as `--profile`.
- `cas setup` does not support named profiles yet. The MCP tool `cas_list_profiles` returns the name and overall state of every profile; the other MCP tools report only the default configuration.
- `cas status --all` shows every profile under its name, and SwiftBar does the same once you have a named profile. The combined state is `ok` only when every profile is `ok`. A profile that cannot be read is shown as an error with a short reason, and the command still exits 0; run `cas --profile archive status` for the full message. NAS host, user and paths are left out. `--all` cannot be combined with `--profile`, `--config`, `--html`, `--sandbox` or `--probe-remote`.
- Only one profile works at a time for each macOS user. While another profile is running, `cas flush` is skipped (status `skipped_busy`, exit code 0), and `sync`, `export`, `transfer` and `bridge` wait up to 6 hours before they fail. `--dry-run` does not wait.

### Scheduling a second profile

Each profile has its own pair of LaunchAgents, so installing or removing one never affects another:

```bash
cas --profile archive launchd install     # schedules only this profile
cas --profile archive launchd status
cas --profile archive launchd uninstall   # also works after you delete the profile's file
cas launchd status --all                  # the default configuration and every profile
```

- The labels are `com.combsmith.cloudalbumsync.archive.sync` and `com.combsmith.cloudalbumsync.archive.flush`, and the logs are in `logs` inside the profile's `state_dir`.
- The default configuration syncs daily at 02:15. A named profile syncs at a fixed time between 02:30 and 05:59 that is computed from its name; `cas --profile archive launchd render` shows it. Every profile flushes every 30 minutes.
- `cas launchd uninstall --all` removes only LaunchAgents that CloudAlbumSync wrote. `--all` cannot be combined with `--profile` or `--config`.
- Installing again reloads the agents, which stops a scheduled run of that profile that is in progress.
- A second configuration kept elsewhere and selected with `--config` shares the default configuration's labels, so installing it replaces the default schedule. Move its file to `~/.config/cloudalbumsync/profiles/<name>.yaml` to schedule both. Any setting the file leaves out then uses the profile's defaults above.

## Sharing Your Photos Database Layout

If `cas doctor` reports missing tables or columns after a macOS update, run `cas doctor --schema-fingerprint` and paste the output into a [discussion](https://github.com/combsmith/cloudalbumsync/discussions).

- **Included:** names and declared types of the `Z*` tables and their columns (virtual tables by name only), the Photos model version, the SQLite `user_version`, the macOS version and build, a format version, and a SHA-256 digest. Two Macs with the same layout, model version and `user_version` get the same digest, even on different macOS builds.
- **Left out:** everything stored in the tables (titles, filenames, paths, UUIDs), the number of photos, the library name and location, SQL default values, and index names.

The command only reads the database, makes no network call, and ignores the other `cas doctor` options. If it fails, its error message contains no path; plain `cas doctor` gives the details, which can contain private paths.

## Install, Upgrade and Uninstall

There are two install methods. Use only one, because both provide the `cas` command.

| Method | Availability | Privacy grants after an upgrade |
| --- | --- | --- |
| `pipx` or `uv tool` (recommended) | Available now | Needed again only when the Python it uses changes |
| Homebrew formula | Not published yet; the source is [`packaging/homebrew/cloudalbumsync.rb`](packaging/homebrew/cloudalbumsync.rb) | Can be needed after each upgrade of CloudAlbumSync or Homebrew's Python |

`pipx` or `uv tool` needs fewer re-grants than Homebrew, because macOS ties privacy grants to the Python binary and a Homebrew upgrade can change that binary's path and signature. The formula does not include `osxphotos` or the MCP packages, so install `osxphotos` separately and use `pipx` or `uv tool` if you need `cloudalbumsync-mcp`. This section will give the Homebrew install command once the tap is published.

**After an upgrade** of CloudAlbumSync or Python, run `cas doctor`. If it reports a changed Python binary, grant access again to every binary it lists, then run `cas launchd install`.

**To uninstall**, remove the LaunchAgents and the menu bar app first, while `cas` still exists:

```bash
cas launchd uninstall
cas menubar uninstall
# Then the command that matches your install method:
pipx uninstall cloudalbumsync
uv tool uninstall cloudalbumsync
brew uninstall cloudalbumsync
```

These folders remain. The spool can hold photos that are not on your NAS yet, so check it before you delete anything. If you changed `state_dir` or `spool.dir`, look there instead.

- Config and API key file: `~/.config/cloudalbumsync`
- State: `~/Library/Application Support/CloudAlbumSync`
- Spool: `~/Library/Caches/CloudAlbumSync/spool`

## Checking the NAS Copy

`cas doctor --probe-remote` and `cas status --probe-remote` also check the NAS over SSH. The probe only reads. It reports whether the NAS is reachable, whether the folder belongs to this library, and the free space, and it compares a sample of synced files and `.xmp` sidecars with what was sent.

- `cas doctor` lists a fix under `hints` for each problem the probe or the Immich check found.
- Each probe saves its states, counts and check time in `remote_probe.json` in `state_dir` (mode `0600`). The file holds no file names, host, user or remote path.
- Without the flag, `cas doctor` and the MCP tool `cas_doctor_report` start no SSH. They show the last saved result and its age as `last_nas_probe`. It is history, so it never changes a layer status.

## Album List on the NAS

After each successful `cas sync`, `cas transfer` or `cas flush`, CloudAlbumSync keeps `cas-manifest.json` up to date in `nas.remote_path`, next to `.cas-library.json`. It lists every archived photo with its files, albums (with their folders), keywords, favorite flag and the names of the people in it, so this organization is not lost with your Mac and Immich. No command restores it to a Photos library yet; the [format](docs/adr/0006-archive-manifest-and-restore-check.md) is documented JSON.

- The file is uploaded only when its content changed, or when it is missing or empty on the NAS. Changes made in Photos appear after the next `cas sync` or snapshot refresh.
- A photo you delete from Photos stays listed with its last known albums, keywords, favorite flag and person names, and is marked as no longer in the library.
- It holds album names, keywords, file names and person names and is not encrypted. To leave out the person names, see [Person names](#person-names). The file on the NAS and the local copy in `state_dir` have mode `0600`.
- The first transfer after an upgrade from a version without person names replaces the file once and keeps all its entries. An older CloudAlbumSync version cannot read the new file; it leaves it alone and asks you to update.
- The `transfer` result shows `manifest_status`: `ok` (uploaded), `unchanged`, `dry_run`, or one of these:

| `manifest_status` | Meaning |
| --- | --- |
| `failed` | The update failed. The photos were still transferred, and the next run tries again. |
| `skipped_no_snapshot` | There is no usable Photos snapshot yet. `cas sync` creates one. |
| `skipped_outdated_snapshot` | The snapshot does not hold album folders, usually because an older version saved it. `cas sync` replaces it. |
| `skipped_untrusted_remote` | There was no matching local copy, and the file on the NAS is damaged, unreadable, from a newer version or from another library. It was not replaced. Follow the warning: update CloudAlbumSync, or delete the file on the NAS and sync again. |

## Checking What the Archive Can Restore

`cas restore --verify` compares the archive on the NAS with your Photos library, so that you find gaps before you need the backup. It works with `--profile` and `--config`, only reads, and restores nothing. A large library can take several minutes.

- **Files:** every file listed in `cas-manifest.json` is looked up on the NAS. It counts as recovered if it exists and is not empty. Its content is not compared.
- **Albums and favorites:** what Photos has now is compared with `cas-manifest.json`. Changes made since the last sync show as missing, so run `cas sync` first.
- **Keywords:** the check reads every `.xmp` sidecar on the NAS, so you know that other photo software can find your keywords without CloudAlbumSync. A keyword counts as recovered if a sidecar or `cas-manifest.json` has it. The report also shows how many were found only in the manifest. Changes made since the last sync show as missing here too.
- **Sidecars:** a sidecar is counted as unreadable if it is missing, empty, damaged or larger than 1 MiB, if its permissions prevent reading, or if it contains a document type or entity declaration. This never stops the check. Photos exported without a sidecar (`spool.sidecar_xmp: false`) are counted separately and are not an error.
- **Not verified:** the NAS gave no clear answer, or the check reached its limit of 30 minutes. An album is also not verified if Photos does not report its folders.
- **Shown separately:** photos that are not archived yet, and archived photos that are no longer in your library. Neither changes a percentage or the exit code.

The report shows when `cas-manifest.json` last changed. An old date is normal if nothing changed since. `--json` lists every missing item; the text report shows up to five per field.

The exit code is 0 only if files, keywords, albums and favorites were fully recovered and verified, and 1 otherwise. It is also 1, with a message, if the check cannot run: for example, the NAS cannot be reached, the folder belongs to another library, or the manifest is missing, damaged or from a newer version. With `--sandbox`, it is always 0.

### What Is Not Checked

- Whether a photo or video opens, or still has the content that was sent. `cas doctor --probe-remote` compares the size of a sample of files.
- Titles, descriptions, people, places, album order and smart albums.
- An actual restore. To test one, copy a few photos and their `.xmp` files from the NAS to another folder and open them in the photo software you would use.

### What to Do About Gaps

| Gap | What to do |
| --- | --- |
| Album, keyword or favorite missing | Run `cas sync`, then check again. |
| File or sidecar missing | Look for moved or deleted files, or restore them from a NAS snapshot or backup. Unchanged photos are not sent again. |
| Sidecar unreadable, but its file exists | Restore the `.xmp` file from a NAS snapshot or backup. Until then, its keywords are only in the manifest. |
| Many keywords found only in the manifest | Immich or other software may have rewritten the sidecars; see [Read-Only or Read-Write Mount](#read-only-or-read-write-mount). It is also normal for photos exported without a sidecar. |
| Not verified | Run `cas doctor --probe-remote` to check the connection, then try again when the NAS is less busy. |

## Read-Only or Read-Write Mount

How you mount the NAS folder in Immich decides what happens when you edit tags, ratings or descriptions there:

| Mount | What Immich does | Effect |
| --- | --- | --- |
| `:ro` (recommended) | Cannot write the `.xmp` sidecar | Exported files stay as sent, but edits to tags, ratings and descriptions in Immich may not be saved, and Immich shows no error. The bridge copies Immich tags to Photos as keywords, so a tag that was not saved never reaches Photos. |
| `:rw` | Can rewrite the `.xmp` sidecar | Edits are saved, but sidecars on the NAS no longer match what CloudAlbumSync sent, and `--probe-remote` reports them as changed. |

Immich describes this in its [XMP sidecars documentation](https://docs.immich.app/features/xmp-sidecars).

Each bridge run reminds you to use `:ro`. If the last saved probe found changed sidecars, the warning cites that result instead. If you chose `:rw` on purpose, set `immich.expect_readonly_mount: false` to silence both. The probe still reports changed sidecars.

## Scanning New Photos Right Away

Immich shows new photos on the NAS only after it has scanned the external library, by default once a night. There are two ways to see them sooner:

- **Scan every hour, without a key.** In Immich, open Administration → Settings → External Library and change the scan schedule to hourly (cron expression `0 * * * *`). CloudAlbumSync needs no change.
- **Scan after each transfer.** `cas sync`, `cas flush` and `cas transfer` ask Immich for a scan as soon as a transfer has completed at least one photo. This is off by default and needs a second API key.

To scan after each transfer:

1. Sign in to Immich **as an administrator**, open Account Settings → API Keys and create a key with only the permissions `library.read` and `library.update`. A key of another user does not work, because Immich lets only administrators manage external libraries.

   > **What this key can do:** Immich has no permission for scanning alone. `library.update` also allows changing the import paths and exclusion patterns of your external libraries, so protect this key like a password. Do not add these permissions to your everyday key.

2. Add the key to `~/.config/cloudalbumsync/secrets.env`, next to the everyday key, and keep the file at mode `0600`:

   ```text
   CLOUDALBUMSYNC_IMMICH_SCAN_API_KEY=replace-with-immich-scan-api-key
   ```

   The macOS Keychain also works (service `cloudalbumsync`, account `library-scan`). An environment variable with this name does not reach scheduled runs. A [named profile](#several-photos-libraries-profiles) needs the key in its own `secrets.<name>.env` or in the Keychain account `library-scan-<name>`.

3. Turn the setting on in `config.yaml`:

   ```yaml
   immich:
     scan_after_transfer: true
   ```

CloudAlbumSync scans the library whose import path is `immich.external_root` or a folder above it. If several match, it takes the one with the longest import path. If none matches, or two share that path, it requests no scan.

The metadata bridge does not wait for the scan, so it usually sees the new photos at the next `cas flush`. A failed request prints one `WARN: library scan` line and never changes the result of a run. The time and outcome of the last attempt are in `immich_scan.json` in `state_dir`:

| Outcome | Meaning |
| --- | --- |
| `queued` | Immich accepted the request |
| `no_key` | No scan key is stored, or it could not be read |
| `rejected` | Immich does not accept the key (HTTP 401) |
| `not_permitted` | The key is not from an administrator or lacks a permission (HTTP 403) |
| `no_library` | No import path contains `immich.external_root` |
| `several_libraries` | Two or more libraries share the longest matching import path |
| `unreachable` | No connection to Immich, or no answer in time |
| `failed` | Any other problem, for example an unexpected answer |

The `bridge` line of `cas status` shows this outcome and its age, for example `scan request: queued, 5 min ago`. All outcomes except `queued`, `unreachable` and `failed` set the `bridge` layer to `warn`, because you have to fix something. The warning stays until the next request, which follows the next transfer that completes a photo. `cas doctor` adds a fix to the outcome, under `last_scan_request`.

### Checking the scan key

After you store the key or change it, test it:

```bash
cas doctor --probe-immich
```

The `immich_scan_key` check asks Immich for the permissions of the key and for the list of libraries. It never requests a scan. Its `state` is one of these, and `hints` says how to fix a problem:

| State | Meaning |
| --- | --- |
| `ok` | The key works and one library matches. A hint appears if the key allows more than it needs |
| `not_applicable` | `immich.scan_after_transfer` is off |
| `no_key` | No scan key is stored, or it could not be read |
| `rejected` | Immich does not accept the key (HTTP 401) |
| `missing_permission` | The key lacks the permissions listed under `missing` |
| `not_admin` | The key has both permissions but is not from an administrator |
| `no_library`, `several_libraries` | As in the table above |
| `unreachable` | No connection to Immich, or no answer in time |
| `error` | Any other problem, for example an unexpected answer |

## Nested Photos Folders (Experimental)

By default, an Immich album named `Immich/Travel/2026-Alps` becomes one flat Photos album with that full title. To create new albums inside Photos folders instead (`Immich` > `Travel` > `2026-Alps`), opt in:

```yaml
photos:
  nested_album_folders: true
```

- Existing flat albums are reused where they are. They are not moved or duplicated.
- With the setting on, `protected_albums` also protects parent folder paths (`Immich/Travel`) and leaf titles (`2026-Alps`).
- The bridge removes photos from a nested album only when it recorded that album's id.
- If you turn the setting off again, existing nested albums stay in use and new albums are created flat.
- If Photos cannot create a folder or album, the bridge reports an error and does not create a flat album instead.

This setting is experimental and has not yet been verified against Photos on a real Mac.

### Pausing scheduled runs

While a pause is active, `cas sync`, `cas export` and `cas flush` do nothing: they print the status `paused_user` with the end time, exit 0 and send no notification. A timed pause ends by itself. Add `--ignore-pause` to run one of them anyway; the saved pause stays in place. `cas transfer`, `cas bridge` and every `--dry-run` are not affected.

A pause that starts during an export stops it at the next check, within about 30 seconds. Assets that finished exporting are kept and are not downloaded again; an asset still in progress is exported again later. A pause does not interrupt a transfer or metadata bridge phase that is already running, and if the export finishes before the check, `cas sync` continues with those phases.

### Battery and Low Power Mode

By default, exports wait while the Mac runs on battery or in Low Power Mode, and photos that are already exported still go to the NAS. Change this in `config.yaml`:

```yaml
power:
  on_battery: flush_only
  respect_low_power_mode: true
```

| `on_battery` | `cas sync` on battery | `cas export` on battery | `cas flush` on battery |
| --- | --- | --- | --- |
| `flush_only` (default) | Skips the export, runs the transfer and bridge | Does nothing | Runs as normal |
| `pause` | Does nothing | Does nothing | Does nothing |
| `full` | Runs as normal | Runs as normal | Runs as normal |

With `respect_low_power_mode: true`, Low Power Mode applies at least `flush_only`, on AC power too. If several rules apply, the strictest wins, and an active `cas pause` is reported first. A power source or Low Power Mode that cannot be read holds nothing.

A held phase prints the status `paused_power`, and the command exits 0 with no notification. If you unplug the Mac or turn on Low Power Mode during an export, the export stops within about 30 seconds and finished assets are kept; `cas sync` then continues with the transfer under `flush_only` or stops under `pause`. `--ignore-pause` overrides these settings too. `cas transfer`, `cas bridge` and every `--dry-run` are never held.

`cas launchd install` schedules the export once a day, so a laptop that is always unplugged at that hour would stop backing up new photos. After a hold, `cas status`, SwiftBar, the HTML dashboard and MCP `cas_health_status` therefore start the spool line with a notice such as `exports held since 2026-12-25 (on battery or in Low Power Mode)`, dated in UTC. Once the first held export is 7 days old, the spool layer changes to `warn`. The notice goes away when an export finishes or reaches its runtime limit: run `cas export` on AC power with Low Power Mode off, or `cas export --ignore-pause` at any time.

### Hotspots and Low Data Mode

Exports also wait while macOS marks the current connection as metered, even when the Mac is plugged in, so a scheduled sync does not use up your data plan:

```yaml
network:
  on_expensive: flush_only
```

`on_expensive` takes the same values as `on_battery` above and holds the same phases: `flush_only` (default) downloads nothing but still sends already exported photos to the NAS, `pause` does nothing, and `full` turns the rule off.

| Connection | Held? |
| --- | --- |
| Phone hotspot that macOS marks as expensive | Yes |
| Any network with Low Data Mode turned on | Yes |
| Ordinary hotel, café or other Wi-Fi | Only if you turn on Low Data Mode for that network |

macOS cannot tell that hotel Wi-Fi is slow or limited. To hold exports there, open System Settings → Wi-Fi, click **Details** next to the network, and turn on **Low Data Mode**.

A held phase prints the status `paused_network` and exits 0 with no notification. Moving to such a connection during an export stops the export within about 30 seconds. If battery and network rules both apply, the strictest wins. `--ignore-pause` overrides this setting too, and `cas transfer`, `cas bridge` and every `--dry-run` are never held. `cas status` shows the same notice as for a power hold, with the reason `on a hotspot or in Low Data Mode`, and warns after 7 days.

The check uses a small Swift helper that `cas sync`, `cas export` or `cas flush` compiles once, so it needs the Xcode Command Line Tools (`xcode-select --install`). Without them, or if the helper fails, exports are not held on metered connections; this check never opens Apple's install dialog. The `network_policy` check in `cas doctor` says when there is no compiled helper. The helper reports only whether the connection is expensive or constrained, never network names or addresses.

## Heartbeat Monitoring

A Mac that is off, asleep or broken cannot tell you that it stopped syncing. With heartbeats, each `cas sync` and `cas flush` pings a monitoring service, which alerts you when the pings stop or a run fails. **Heartbeats are off by default**, and nothing is sent until you set them up.

| `monitoring.provider` | Service | A run failed | The Mac went silent |
| --- | --- | --- | --- |
| `disabled` (default) | None | No alert | No alert |
| `healthchecks` | [Healthchecks.io](https://healthchecks.io/) or your own Healthchecks server | Alert | Alert |
| `uptime_kuma` | Your own [Uptime Kuma](https://github.com/louislam/uptime-kuma) server | Alert | Alert |
| `ntfy` | An [ntfy](https://ntfy.sh/) topic | Message | **No alert** |

### Setting it up

1. In the monitoring service, create two checks, one for the sync and one for the flush, with the times from a recipe below. Set up how the service should notify you.
2. Add both ping URLs to `~/.config/cloudalbumsync/secrets.env`, next to the Immich key, and keep the file at mode `0600`. Treat the URLs like passwords: anyone who has one can fake a healthy status. `cas` refuses a ping URL in `config.yaml`.

   ```text
   CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL=https://monitor.example.invalid/your-sync-check
   CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL=https://monitor.example.invalid/your-flush-check
   ```

   The macOS Keychain also works (service `cloudalbumsync`, accounts `heartbeat-sync` and `heartbeat-flush`). Environment variables with these names do not reach scheduled runs.
3. Choose the provider in `config.yaml`:

   ```yaml
   monitoring:
     provider: healthchecks   # or uptime_kuma, ntfy
   ```

4. Test it. The first command is a real flush and pings the flush check; the second sends nothing and shows the result:

   ```bash
   cas flush
   cas doctor
   ```

5. Run `cas sync` once, or wait for the next scheduled sync, to test the sync check too. Healthchecks does not watch a new check until its first ping, so a wrong sync URL would otherwise go unnoticed.

In the `cas doctor` output, look for `heartbeat`. It has these fields for `sync` and for `flush`, and `hints` with a fix for common problems:

| Field | Meaning |
| --- | --- |
| `url` | `stored`, `missing` or `unreadable`. The URL itself is never shown. |
| `last_outcome` | How the last final ping ended. `sent`: delivered. `unsent`: not delivered, for example because the Mac was offline; it is sent with the next run of the other command, for up to 24 hours. `rejected`: the service refused it, so check the URL. `skipped`: the provider does not take this result, which is normal for `ntfy` after a run that did not fail. `null`: no ping recorded yet. |
| `last_detail`, `last_time` | A short reason, such as `timeout`, and the time |

A failed ping never changes the result of a run. Dry runs and other commands send no pings.

### Healthchecks: a Mac that is always on

Use the **Simple** schedule for both checks:

| Check | Period | Grace |
| --- | --- | --- |
| Flush | 30 minutes | 30 minutes |
| Sync | 1 day | 8 hours |

- **Flush** runs every 30 minutes, so you get an alert after about an hour of silence. A long sync does not disturb it: a flush that finds a sync running reports `held`, which counts as alive.
- **Sync** runs once a day. Its grace must be longer than your longest sync. By default: the export may take 4 hours (`spool.max_runtime_seconds: 14400`), the main `rsync` transfer up to 2 hours (`nas.transfer_timeout_seconds: 7200`), then the manifest upload and database backup each have up to 2 hours for their own `rsync` operations (run sequentially after the transfer completes), and finally the metadata bridge may need a few minutes. In a typical run where these operations finish quickly, 8 hours is sufficient; but add extra grace if you raise the max runtime limits or expect slow manifest or backup uploads — either way, the grace should exceed: export time + 2×transfer_timeout_seconds + bridge time.

### Healthchecks: a laptop

A sleeping Mac runs nothing, so a closed laptop looks the same as a broken one. Only the grace time tells them apart. Make it longer than the longest time your Mac is normally asleep or off. For a laptop that stays closed over the weekend:

| Check | Period | Grace |
| --- | --- | --- |
| Flush | 30 minutes | 3 days |
| Sync | 1 day | 4 days |

- **In exchange, alerts for silence come later:** here, about 3 days after the last flush and 5 days after the last sync. A run that fails still alerts at once.
- The sync check gets an extra day because a sync missed during sleep runs when the Mac wakes, but one missed while the Mac was shut down waits for the next night.

### Long first uploads

In Healthchecks, grace also limits the time between the `start` ping of a run and its final ping. A run that takes longer is reported as down **while it is still working**, and the check recovers when the run ends well. This can happen when you first upload a large library:

- A sync can exceed its grace if you raised the limits above, or if the bridge, manifest upload or database backup runs slowly after a long export and transfer.
- A flush that sends many waiting photos can take up to the 2-hour transfer limit, which is longer than the 30-minute grace.

Ignore such an alert if `cas status` shows a run in progress, or raise the grace of both checks until the first upload is done.

### Uptime Kuma

Uptime Kuma has one time setting, the heartbeat interval, instead of period and grace. Use the sum of both:

1. Add a monitor with the type **Push** for the flush, and a second one for the sync.
2. Set **Heartbeat Interval**, in seconds:

   | Monitor | Always on | Laptop |
   | --- | --- | --- |
   | Flush | `3600` (1 hour) | `261000` (3 days and 30 minutes) |
   | Sync | `115200` (1 day and 8 hours) | `432000` (5 days) |

3. Set **Retries** to `0`. With retries, Uptime Kuma can hold back the alert for a failed run.
4. Choose a notification, save, and copy each **Push URL** into `secrets.env` as it is, including `?status=up&msg=OK&ping=`. `cas` fills in these values itself.
5. Set `provider: uptime_kuma` and test as above.

A monitor goes down if no ping arrives within the interval, even if none ever arrived. `cas` sends Uptime Kuma no `start` ping, so only the time between two final pings counts. These steps were checked against the source of Uptime Kuma 2.5.13.

### ntfy

Set `provider: ntfy` and store the topic URL under both names; it can be the same topic. You get a short message when a run fails. **ntfy cannot notice silence**, so you get no message when the Mac is off, asleep or no longer runs `cas`. Anyone who knows the name of an unprotected topic can read it, so choose one that is hard to guess.

### What is sent

A Healthchecks ping has exactly these fields:

| Field | Content |
| --- | --- |
| `schema` | Format version, `1` |
| `status` | `start`, `ok`, `warn` (finished, but a health layer needs attention), `held` (paused or skipped) or `fail` |
| `command` | `sync` or `flush` |
| `layer` | Where a run failed: `preflight`, `spool`, `transfer`, `bridge` or `null` |
| `reason` | A fixed code from the next table, or `null` |
| `warn_layers` | Health layers that are not `ok`: `spool`, `transfer`, `bridge`, `freshness` |
| `finished_at` | End of the run in UTC, `null` for `start` |
| `cas_version` | CloudAlbumSync version |

| Result | Possible `reason` codes |
| --- | --- |
| `held` | `paused_user`, `paused_power`, `paused_network`, `skipped_busy`, `run_lock_held` |
| `warn` | `health_unavailable`, or none |
| `fail` in `preflight` | `tcc_denied`, `system_library_mismatch`, `photos_canary_failed`, `run_lock_held`, `config_invalid`, `unsafe_path` |
| `fail` in `spool` | `export_failed`, `export_attempts_exhausted` |
| `fail` in `transfer` | `skip_list_abort`, `nas_library_mismatch`, `nas_transfer_failed`, `manifest_version_unsupported`, `manifest_format_invalid`, `manifest_failed` |
| `fail` in `bridge` | `immich_api_failed`, `photos_writeback_failed`, `credentials_unavailable` |
| `fail` without a layer | `unexpected_error` |

Any other reason or health layer name would be sent as `unknown`. Uptime Kuma gets only `up` or `down`, plus a message made of the status and the codes from `layer`, `reason` and `warn_layers`. ntfy gets a fixed title and a message with the command and the same codes. Every request also names the CloudAlbumSync version in its `User-Agent` header, and the service sees the IP address it comes from, as with any web request.

**Never sent:** photos, file names, album names, keywords, paths, photo counts or IDs, error messages, log lines, the names of your Mac, NAS, user or profile, and your API key.

### Pauses and trips

- **`cas pause`:** the checks stay green, because held runs still ping. The monitor therefore does not remind you of a pause you forgot; `cas status` shows it.
- **Away from the NAS:** if the Mac cannot reach the NAS, every flush and sync fails. The checks go down with `nas_transfer_failed` and stay down until you are back. ntfy sends a message for each failed run, so up to one every 30 minutes.
- **Before a trip**, pause for as long as you are away, for example `cas pause --hours 72`, and run `cas resume` when you are back. If the Mac is asleep or off for longer than the grace, you still get an alert.
- **`warn` stays green** too. Its details are in the ping and in `cas status`.

### Heartbeats for named profiles

Each [profile](#several-photos-libraries-profiles) needs its own pair of checks; if two profiles shared one, the pings of one would hide the silence of the other. For a profile named `archive`:

- Set `monitoring.provider` in `~/.config/cloudalbumsync/profiles/archive.yaml`.
- Store its URLs under the same two names in `~/.config/cloudalbumsync/secrets.archive.env` (in general `secrets.<name>.env`, mode `0600`), or in the Keychain accounts `heartbeat-sync-archive` and `heartbeat-flush-archive`. A named profile never uses the environment variables.
- Test with `cas --profile archive flush` and `cas --profile archive doctor`.
- A sync can wait up to 6 hours for another profile to finish, so add 6 hours to the grace of every sync check, including the one of the default configuration: 14 hours on a Mac that is always on (`136800` seconds in Uptime Kuma). A flush does not wait; it reports `held`.

## Read-Only MCP Server

Start the `stdio`-only MCP server (no HTTP listener exposed):

```bash
CLOUDALBUMSYNC_SANDBOX=1 cloudalbumsync-mcp
```

Exposed read-only tools: `cas_health_status`, `cas_doctor_report`, `cas_spool_summary`, `cas_problem_assets`, `cas_recent_ledger_entries`, and `cas_list_profiles`. All dynamic strings are sanitized and redacted before returning. `cas_doctor_report` includes the last saved NAS probe; the server never connects to the NAS itself.

## Privacy & Security

- Secrets, local spool directories, and state databases stay on your machine and are excluded by `.gitignore`.
- `sync_state.db` in `state_dir` also records which photos are in your Photos library, when a photo left it, and whether it was in an iCloud Shared Library. It holds the ids of the library and the photos, but no names and not who shared a photo. `cas sync` and `cas export` update it and show in their `spool` result how many photos left (`photos_left`) and came back (`photos_returned`) since the last record; `null` means that nothing was recorded.
- `cas doctor --redact` scrubs API keys, emails, IP addresses, usernames, and UUIDs before sharing logs.
- Heartbeats to a monitoring service are off by default. If you turn them on, they send only fixed status codes, times and the version; see [What is sent](#what-is-sent) and [Heartbeat Monitoring](#heartbeat-monitoring).
- The names of people in your photos are written to the NAS by default; see [Person names](#person-names).
- Report vulnerabilities via the org-wide [Security Policy](https://github.com/combsmith/.github/blob/main/SECURITY.md).

### Person names

If you named people in Photos, their names are stored in these places:

- **Sidecars:** each `.xmp` file on the NAS holds the names of the people in the photo and the position of their faces. Immich and other photo software can read them.
- **`cas-manifest.json` on the NAS:** the [list of archived photos](#album-list-on-the-nas) holds the names of the people in each photo.
- **The `export.db` copy on the NAS:** the database backup in `.cas-dr/<library id>/` under `nas.remote_path` holds the details of each photo, with its people and faces, and the history of changes to them.
- **Local files:** `export.db`, `photos_snapshot.json` and the local copy of `cas-manifest.json` in `state_dir`, and the sidecars in the spool until they are transferred.

To keep person names and face regions out of new sidecars, `cas-manifest.json` and database backups, set this in `config.yaml`:

```yaml
spool:
  xmp_person_names: false
```

Title, description, keywords, dates, rating and location are still written. The setting needs `osxphotos` 0.74.2 or later; with an older version, `cas sync` and `cas export` stop before exporting and `cas doctor` shows an error. With `spool.sidecar_xmp: false`, no sidecar is written at all.

The next transfer replaces `cas-manifest.json` on the NAS with one without names. This also removes the names of photos that are no longer in your library, and turning the setting on again does not bring those back.

The `export.db` copy is then sent without the photo details and the export history that `osxphotos` keeps. The list of exported files, which `osxphotos` uses to decide what to export again, stays in the copy. If the names cannot be removed, no copy is sent: the transfer still succeeds, reports `db_backup_status: failed_name_removal`, and the next transfer tries again.

What the setting does not do:

- An `export.db` copy with names that is already on the NAS stays there until the next backup replaces it, by default up to 7 days after the last one (`nas.db_backup_interval_days`).
- The local `export.db` in `state_dir` and the local `photos_snapshot.json` still hold the names.
- Sidecars that are already on the NAS and people that are already in Immich stay as they are.
- Names that you use in keywords, titles, captions or album names are still sent.

## Commercial Support

CloudAlbumSync is open source under the MIT license and free for the community. For enterprise deployments, priority SLA support, and custom open-source software integrations, contact **support@combsmith.com** or visit [CombSmith LLC](https://combsmith.com).

## Trademarks & Non-Affiliation

Apple, macOS, Photos, and iCloud are trademarks or service marks of Apple Inc., registered in the U.S. and other countries and regions. CloudAlbumSync is an independent open-source software project by CombSmith LLC and is not affiliated with, endorsed by, or sponsored by Apple Inc.

## Beta Testing

Help test CloudAlbumSync on a second Mac or a disposable setup: the [seven-night beta soak checklist](docs/beta-soak-checklist.md) gives the exact commands, the expected results, and how to report back without sharing private data.

## Contributing

See the [Contributing Guide](https://github.com/combsmith/.github/blob/main/CONTRIBUTING.md), [Security Policy](https://github.com/combsmith/.github/blob/main/SECURITY.md), and [Architecture Decision Records](docs/adr/README.md).

## License

[MIT](LICENSE) © CombSmith.
