# Seven-Night Beta Soak Checklist

Run CloudAlbumSync for a week on a Mac setup you can throw away, then post the results form at the end. Plan about 30 minutes for night 1 and 5 to 15 minutes for each other night.

Paste the commands into Terminal as they are. `$HOME` is your own home folder, so you never need to type your user name.

## Before You Start

**Never test with your personal photos.** Use one of these, on the latest macOS:

- **A second macOS user account (recommended).** Create it in System Settings > Users & Groups. It gets its own Photos library, settings and scheduled jobs. A second Mac works too, in a new account.
- **A macOS virtual machine**, for example with [Tart](https://tart.run/).
- **A disposable Photos library in your own account.** Hold Option while you open Photos to create one, and leave your usual library as the System Photo Library. Set `photos.library_path` to the new library and `photos.writeback_enabled: false` before the first sync. If you already use CloudAlbumSync in this account, choose another option: the scheduled jobs support only one configuration.

In every case:

- Do not turn on iCloud Photos with your personal Apple Account. A change in the test library would reach your real photos.
- Add 10 to 20 pictures that you would not mind losing, such as screenshots or photos of a wall.
- Create a new, empty NAS folder just for this test. If you use Immich, give that folder its own External Library, mounted read-only.
- Keep the Mac plugged in, with Low Power Mode off. Otherwise exports wait and report `paused_power`.
- Stay logged in to the test account. You can switch to another account, but logging out stops the scheduled jobs.

If a step prints `Another CloudAlbumSync run is active`, a scheduled run is in progress. Wait a few minutes and repeat the step.

## Nightly Check

Do this each morning, starting with the morning after night 1. It takes about two minutes.

1. Check the overall health:

   ```bash
   cas status
   ```

   Expected: `Overall: OK`, then four lines that start with `[OK]`. A `[WARN]` line gives the reason. Less than 15 GiB of free disk space is a common one.

2. Look for photos that failed to export:

   ```bash
   cas problems list
   ```

   Expected: `[]`.

3. Check that the scheduled jobs are still installed:

   ```bash
   cas launchd status
   ```

   Expected: `true` for both the `sync` and the `flush` job.

4. Check that the 02:15 sync ran:

   ```bash
   ls -l "$HOME/Library/Application Support/CloudAlbumSync/logs"
   tail -n 40 "$HOME/Library/Application Support/CloudAlbumSync/logs/com.combsmith.cloudalbumsync.sync.out.log"
   ```

   Expected: `com.combsmith.cloudalbumsync.sync.out.log` changed at 02:15 or later. Its last lines show `spool` with the status `ok`, `transfer` with `ok` or `empty_spool`, and `bridge` with `ok` or `disabled`. `empty_spool` means that there was nothing new to send.

5. Add one or two new test pictures to Photos, so that the next night has work to do.

Write down anything that differs. These logs are not redacted, so do not post them as they are.

## Night 1: Setup

1. Install `osxphotos` and CloudAlbumSync as described in the [README Quick Start](../README.md#quick-start), then check the first one:

   ```bash
   osxphotos --version
   ```

   Expected: version 0.68.0 or later.

2. In System Settings > Privacy & Security > Full Disk Access, allow Terminal. Quit Terminal and open it again.

3. Create the configuration:

   ```bash
   cas setup
   ```

   Expected: it asks for each setting, checks the NAS and Immich, and ends with `Setup complete.` Enter the test library and the new NAS folder.

   If you do not use Immich, run `cas init` instead. Then edit `~/.config/cloudalbumsync/config.yaml`: enter your NAS settings and set `immich.mode` to `disabled`.

   `cas init` does not check the NAS host key, and syncs run with `StrictHostKeyChecking=yes` and `BatchMode=yes`, so an unknown key makes the first sync fail instead of asking. Enroll the key by hand, using the user and host from your config:

   ```bash
   ssh <nas-user>@<nas-host>
   ```

   Compare the fingerprint it shows with the one on the NAS (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` there), type `yes` only if they match, and log out. Then check that key login works without a prompt:

   ```bash
   ssh -o BatchMode=yes -o StrictHostKeyChecking=yes <nas-user>@<nas-host> true
   ```

   Expected: no output and exit code 0. Add `-p <port>` to both commands if your NAS uses a port other than 22.

4. Run the diagnostics:

   ```bash
   cas doctor --redact
   ```

   Expected: under `checks`, `osxphotos_version` shows a version and `photos_sqlite` shows `ok` with the number of test pictures. No value starts with `ERROR`. A `WARN` about ad-hoc signed Python is fine; mention it in the form.

5. Preview a sync, which copies nothing:

   ```bash
   cas sync --dry-run
   ```

   Expected: JSON for `spool`, `transfer` and `bridge`, and no line that starts with `ERROR`.

6. Run the first real sync. macOS may ask whether Terminal may control Photos; allow it.

   ```bash
   cas sync
   ```

   Expected: `spool` and `transfer` have the status `ok`, `files_transferred` is above 0, and your test pictures are in the NAS folder.

7. Schedule the nightly sync and the 30-minute flush:

   ```bash
   cas launchd install
   cas launchd status
   ```

   Expected: two `Installed` lines, then `true` for both jobs.

8. Start the scheduled sync once now, so that you can answer any permission request while you are at the Mac:

   ```bash
   launchctl kickstart "gui/$(id -u)/com.combsmith.cloudalbumsync.sync"
   ```

   Wait two minutes, then read its logs:

   ```bash
   tail -n 40 "$HOME/Library/Application Support/CloudAlbumSync/logs/com.combsmith.cloudalbumsync.sync.out.log"
   tail -n 5 "$HOME/Library/Application Support/CloudAlbumSync/logs/com.combsmith.cloudalbumsync.sync.err.log"
   ```

   Expected: the first log shows `spool`, `transfer` and `bridge`, and the second holds at most normal run-lock lines such as `run lock acquired by …` and `run lock released by …` (and possibly `Waiting for … to finish.`). It must not hold a traceback or any other error. If the second log says that Full Disk Access was denied, run `cas doctor`, allow the Python binaries listed under `tcc_identity`, and repeat this step.

Leave the Mac plugged in overnight.

## Night 2: An Ordinary Night

Change nothing this evening. In the morning, do the [nightly check](#nightly-check).

Expected: every step matches, and the pictures you added after night 1 are on the NAS.

## Night 3: Sleep and Wake

1. In the evening, add a test picture. Then choose Apple menu > Sleep before 02:15 and leave the Mac asleep until morning.

2. In the morning, wake the Mac, log in and wait 10 minutes. Confirm that it slept:

   ```bash
   pmset -g log | grep -E "Entering Sleep|Wake from" | tail -n 10
   ```

   Expected: at least one `Entering Sleep` line from the evening and one `Wake from` line.

3. Do the [nightly check](#nightly-check).

   Expected: the sync ran once the Mac woke up, or during a short wake in the night. The `freshness` line of `cas status` is `[OK]` and shows `stale=False`. If the NAS was not reachable right after waking, the sync log can end after `spool`; the next flush then sends the picture within 30 minutes.

## Night 4: Away From Home

This simulates travel: the internet works, but the NAS is out of reach.

1. Add a test picture, then export it to the local spool folder while still on your home network:

   ```bash
   cas export
   ```

   Expected: `spool` has the status `ok`.

2. Now connect the Mac to a phone hotspot, turn off any VPN that reaches your home network, and keep the Mac plugged in. (With `network.on_expensive: flush_only`, exporting after switching to a hotspot reports `paused_network`.)

3. Try to send it:

   ```bash
   cas flush; echo "exit code: $?"
   ```

   Expected: `ERROR: Remote NAS path unavailable or SSH failed: <remote_dir>`, `exit code: 1` and a notification. The picture stays in the spool folder.

4. The scheduled flush would repeat that notification every 30 minutes. Pause it while you are away:

   ```bash
   cas pause --hours 12 --reason "travel test"
   cas flush; echo "exit code: $?"
   ```

   Expected: `Paused until` with a time, then the status `paused_user` and `exit code: 0`, without a notification.

5. When you are back on your home network, the same evening or the next morning, resume and send the picture:

   ```bash
   cas resume
   cas flush
   ```

   Expected: `Resumed: no pause is active.`, then `transfer` with the status `ok` and `files_transferred` above 0. The picture is on the NAS.

If you stay paused overnight, the 02:15 sync also reports `paused_user`. That is correct.

## Night 5: Simulated Canary Trip

Before each sync, CloudAlbumSync checks that the Photos database still has the tables and columns it needs. This check is called the canary. Here you set it off on purpose, with a made-up database in which one column has the wrong name.

Everything happens in the new folder `~/cas-canary-trip`, which has its own configuration, state and spool folders. Neither your test library nor your real library is opened or changed. Do not double-click the fake library, and do not run `cas launchd install` with this configuration: it would replace your real schedule.

### 1. Create the folder

```bash
mkdir "$HOME/cas-canary-trip"
```

Expected: no output. If it says `File exists`, a folder from an earlier try is still there. Do step 7 first.

### 2. Create the fake library

The table `ZASSET` needs a column `ZFAVORITE`. Here it is named `ZFAVORITE_RENAMED`.

```bash
mkdir -p "$HOME/cas-canary-trip/Fake.photoslibrary/database"
sqlite3 "$HOME/cas-canary-trip/Fake.photoslibrary/database/Photos.sqlite" <<'EOF'
CREATE TABLE ZASSET (
  Z_PK INTEGER PRIMARY KEY, ZUUID TEXT, ZDATECREATED REAL, ZMODIFICATIONDATE REAL,
  ZADJUSTMENTTIMESTAMP REAL, ZHIDDEN INTEGER, ZTRASHEDSTATE INTEGER, ZVISIBILITYSTATE INTEGER,
  ZAVALANCHEUUID TEXT, ZAVALANCHEPICKTYPE INTEGER, ZKIND INTEGER, ZKINDSUBTYPE INTEGER,
  ZDIRECTORY TEXT, ZFILENAME TEXT, ZFAVORITE_RENAMED INTEGER
);
CREATE TABLE ZADDITIONALASSETATTRIBUTES (
  Z_PK INTEGER PRIMARY KEY, ZASSET INTEGER, ZORIGINALFILENAME TEXT, ZTIMEZONEOFFSET INTEGER
);
CREATE TABLE ZGENERICALBUM (
  Z_PK INTEGER PRIMARY KEY, ZUUID TEXT, ZTITLE TEXT, ZKIND INTEGER, ZTRASHEDSTATE INTEGER,
  ZPARENTFOLDER INTEGER
);
CREATE TABLE ZKEYWORD (Z_PK INTEGER PRIMARY KEY, ZTITLE TEXT);
CREATE TABLE ZINTERNALRESOURCE (
  Z_PK INTEGER PRIMARY KEY, ZASSET INTEGER, ZRESOURCETYPE INTEGER, ZDATASTORESUBTYPE INTEGER,
  ZLOCALAVAILABILITY INTEGER
);
CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY, Z_UUID TEXT, Z_PLIST BLOB);
CREATE TABLE Z_30ASSETS (Z_30ALBUMS INTEGER, Z_3ASSETS INTEGER);
CREATE TABLE Z_1KEYWORDS (Z_1ASSETATTRIBUTES INTEGER, Z_47KEYWORDS INTEGER);
INSERT INTO Z_METADATA (Z_VERSION, Z_UUID) VALUES (1, 'MADE-UP-LIBRARY');
INSERT INTO ZASSET (Z_PK, ZUUID, ZFILENAME) VALUES (1, 'MADE-UP-PHOTO', 'made-up.jpg');
EOF
```

Expected: no output.

### 3. Create a separate configuration

The first command creates a private file (mode `0600`). The second replaces its content.

```bash
cas init --output "$HOME/cas-canary-trip/config.yaml"
cat > "$HOME/cas-canary-trip/config.yaml" <<'EOF'
state_dir: "~/cas-canary-trip/state"
secrets_file: "~/cas-canary-trip/secrets.env"
spool:
  dir: "~/cas-canary-trip/spool"
nas:
  host: "nas.example.invalid"
  user: "canary-trip"
  remote_path: "/canary-trip"
immich:
  mode: "disabled"
photos:
  library_path: "~/cas-canary-trip/Fake.photoslibrary"
  writeback_enabled: false
EOF
```

Expected: `Initialized starter config at` with the path of the new file.

### 4. Check the configuration

```bash
grep library_path "$HOME/cas-canary-trip/config.yaml"
```

Expected: `library_path: "~/cas-canary-trip/Fake.photoslibrary"`. If you see anything else, stop and repeat step 3.

### 5. Run the sync

Turn off Focus so that you can see the notification. This is a real run, because `--dry-run` sends no notification. `--ignore-pause` makes it run even on battery.

```bash
cas --config "$HOME/cas-canary-trip/config.yaml" sync --ignore-pause; echo "exit code: $?"
```

Expected:

- Two normal run-lock lines (`run lock acquired by custom config (cas sync)` and `run lock released by custom config (cas sync)`), followed by this message, which names the missing column:

```text
ERROR: Photos.sqlite schema missing required columns: ZASSET.ZFAVORITE. A macOS update may have changed the Photos database; check for a newer cloudalbumsync release. If there is none, run `cas doctor --schema-fingerprint` (with the same --profile or --config that failed) and share the result at https://github.com/combsmith/cloudalbumsync/discussions (it holds no personal data).
```

- `exit code: 1`.
- A notification titled `CloudAlbumSync` that starts with `sync failed` and names the same column. If none appears, look in Notification Center and note it in the form.

If the message is about `osxphotos` instead, fix that installation and repeat this step.

### 6. Check that nothing was exported or transferred

```bash
ls "$HOME/cas-canary-trip"
```

Expected: only `Fake.photoslibrary`, `config.yaml` and `state`. There is no `spool` folder, so nothing was exported. The run stopped before it contacted a NAS, and `nas.example.invalid` is not a real one.

### 7. Clean up

This deletes only the throwaway folder:

```bash
rm -r "$HOME/cas-canary-trip"
ls "$HOME/cas-canary-trip"
cas status
```

Expected: `No such file or directory` from `ls`, then the same healthy status as in the nightly check.

Do the [nightly check](#nightly-check) in the morning.

## Night 6: Log Redaction

1. Save a redacted report and open it:

   ```bash
   cas doctor --redact > "$HOME/cas-doctor-redacted.txt"
   less "$HOME/cas-doctor-redacted.txt"
   ```

   Expected: JSON in which private values are replaced by placeholders such as `<USER>`, `<HOST>`, `<REMOTE_PATH>`, `<IP>`, `<EMAIL>`, `<UUID>` and `<REDACTED>`. You may see only some of them. Press `q` to close it.

2. Read every line. Redaction replaces API keys, email addresses, `user@host` pairs, IP addresses, UUIDs and the user name in home folder paths. It also replaces the NAS host, user and remote path, but only where they are spelled exactly as in your configuration. Look for what it can miss:

   - A NAS name on its own in another spelling, such as the full name when your configuration has the short one.
   - A remote path, or part of one.
   - The name of a Photos library, which often contains a person's name.
   - Names of external drives or folders, such as those after `/Volumes/`.
   - A pause reason that you typed, album names, and names of people or companies.

   Expected: you find none of these. If you do, replace them by hand in the file before you share it, and say in the form what kind of value was left, without the value itself.

3. Only `cas doctor --redact` redacts its output. Do not post output of `cas status`, `cas problems list` or `cas sync`, or the files in the `logs` folder, unless you have checked every line in the same way.

4. Do the [nightly check](#nightly-check) in the morning.

## Night 7: Wrap Up

1. Do the last [nightly check](#nightly-check) in the morning.

2. Compare the number of test pictures in Photos with the number in the NAS folder. Do not count `.xmp` files.

   Expected: every picture is on the NAS. A Live Photo or an edited photo has more than one file there.

3. Fill in the results form [below](#sharing-your-results).

4. Stop the scheduled jobs:

   ```bash
   cas launchd uninstall
   cas launchd status
   ```

   Expected: two `Removed` lines, then `false` for both jobs.

5. When you no longer need the setup, delete the test user account or virtual machine, and the test folder on the NAS.

## Sharing Your Results

Post in the repository's [Discussions](https://github.com/combsmith/cloudalbumsync/discussions), in the **General** category. Everything there is public.

**Never send a `Photos.sqlite` file**, to anyone, even if asked. It holds titles, file names, places and people from your library. The database layout is enough, and this command prints only that:

```bash
cas doctor --schema-fingerprint > "$HOME/cas-schema-fingerprint.txt"
wc -c "$HOME/cas-schema-fingerprint.txt"
less "$HOME/cas-schema-fingerprint.txt"
```

Expected: one JSON document that starts with `{` and has a `digest` line. `wc` shows its size in characters.

- **It includes:** names and declared types of the `Z*` tables and their columns (virtual tables by name only), the Photos model version, the SQLite `user_version`, the macOS version and build, a format version and a SHA-256 digest.
- **It leaves out:** everything stored in the tables (titles, file names, paths, UUIDs), the number of photos, the library name and location, SQL default values and index names.

Read it before you post it. If it does not fit in one post (GitHub allows about 65,000 characters), attach `cas-schema-fingerprint.txt` as a file instead of splitting it.

Then copy this form, fill it in and post it. Leave out names, addresses, paths and pictures of your library.

```markdown
### Seven-night soak results

- CloudAlbumSync version or commit:
- osxphotos version:
- macOS version and build:
- Mac (Apple silicon or Intel):
- Test setup (second account, second Mac, virtual machine or disposable library):
- NAS type and Immich version, or "no Immich":
- Number of test pictures in Photos and on the NAS:

| Night | As expected? (yes / no / skipped) | What differed |
| --- | --- | --- |
| 1 Setup | | |
| 2 Ordinary night | | |
| 3 Sleep and wake | | |
| 4 Away from home | | |
| 5 Simulated canary trip | | |
| 6 Log redaction | | |
| 7 Wrap up | | |

- Canary trip: exit code, column named in the message, notification seen (yes / no):
- Redaction: kinds of private values left in the report, without the values:
- Schema fingerprint digest (paste or attach the full output below):
- Anything confusing in this checklist:
```
