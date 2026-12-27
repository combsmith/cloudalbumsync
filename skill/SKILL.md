---
name: cloudalbumsync-setup
description: Guide a macOS user through configuring, verifying, and scheduling CloudAlbumSync (macOS Photos Library to NAS & Immich Sync) safely.
---

# CloudAlbumSync Onboarding Skill

Walk the user through each gate in order without asking them to paste API keys or private passwords into chat. The user runs `cas setup` in their own terminal and types the API key there.

1. **Install prerequisites:**
   - `pipx install osxphotos` (minimum `0.68.0`, or `0.74.2` with `spool.xmp_person_names: false`)
   - `pip install "cloudalbumsync[mcp]"`
2. **Prepare the NAS, Immich and macOS permissions:**
   - Set up SSH key login to the NAS (`BatchMode=yes`; `StrictHostKeyChecking=yes` is mandatory). `cas setup` shows the fingerprint of an unknown host key and adds it to `~/.ssh/known_hosts` only after the user types `yes`.
   - Mount the NAS folder read-only (`:ro`) in Immich as an External Library and note the container mount path (`immich.external_root`).
    - Use one NAS folder per library, side by side (`<remote_root>/<name>/YYYY/MM/`, for example `/volume1/photos/archive/2026/12/`), and one Immich External Library per folder. Never nest one library's folder inside another's; `cas transfer` refuses to copy when it finds that.
   - Explain both mount outcomes before the user decides. With `:rw`, Immich can rewrite the `.xmp` sidecars on the NAS. With `:ro`, edits to tags, ratings and descriptions in Immich may not be saved, with no error shown, so those tags never reach Photos ([Immich documentation](https://docs.immich.app/features/xmp-sidecars)). If the user chooses `:rw` on purpose, set `immich.expect_readonly_mount: false`.
   - System Settings → Privacy & Security → Full Disk Access: allow the terminal app.
3. **Run the guided setup:**
   - Ask the user to run `cas setup` in their own terminal. It asks for each setting, checks the NAS and Immich, and writes `config.yaml` and `secrets.env` (both mode `0600`).
   - It then runs the doctor checks and a dry run. macOS may ask whether the terminal may control Photos (Automation); the user should allow it.
   - If it reports an `ERROR` or a failed dry run, the files are kept. Follow the fix shown for each problem, then continue with step 5. A `WARN` does not fail setup.
   - After a successful dry run it offers the LaunchAgents and the SwiftBar plugin link. If the user accepts both, only the permission grants in step 6 remain.
   - Each configuration manages one macOS System Photo Library; for a secondary export-only library (write-back is off by default when `photos.writeback_enabled` is not set and the library is confirmed to differ from the System Photo Library, but stays on if that cannot be determined, so set `photos.writeback_enabled: false` explicitly; an explicit `true` makes the bridge step fail), use a named profile (`cas --profile archive init`) with its own `state_dir`, `spool.dir`, and `nas.remote_path`. Each profile gets its own schedule in step 6. If the user already has a second config file elsewhere, have them move it to `~/.config/cloudalbumsync/profiles/<name>.yaml`; installed with `--config`, it would replace the default schedule.
4. **Manual path (only if the user prefers to edit YAML):**
   - Run `cas init && chmod 600 ~/.config/cloudalbumsync/config.yaml`, then have the user edit the file.
   - Confirm `spool.dir` and `state_dir` are separate APFS directories.
   - Keep `spool.filename_template` set to `{original_name}_{uuid|slice(0:8)}`.
   - Verify the NAS host key is already recorded in `~/.ssh/known_hosts`.
   - Have the user create `~/.config/cloudalbumsync/secrets.env` (mode `0600`) containing `CLOUDALBUMSYNC_IMMICH_API_KEY=<key>` for unattended `launchd` runs.
5. **Verify before scheduling (manual path, or after fixing a setup problem):**
   - Run `cas doctor --redact` and confirm zero errors.
   - Run `cas sync --dry-run` and review planned counts.
   - Run `cas doctor --redact --probe-remote` to check the NAS over read-only SSH. Before the first transfer, `marker_missing` is expected. Follow the `hints` listed for any other finding.
   - Later, `cas doctor` and the MCP tool `cas_doctor_report` show the last saved probe as `last_nas_probe` without connecting to the NAS. Check its age, and ask the user to run the probe again if it is old.
6. **Schedule LaunchAgents & SwiftBar:**
   - Run `cas launchd install` (`LimitLoadToSessionType=Aqua`) if setup did not install them.
   - For a second profile, run `cas --profile archive launchd install` as well. Its agents are separate, and its daily sync runs at a fixed time between 02:30 and 05:59. Check all of them with `cas launchd status --all`.
   - A dry run in the terminal does not prove that scheduled runs have access. Have the user allow the Python binary that setup or `cas doctor` names under Full Disk Access, and allow it to control Photos under Automation.
   - Optionally symlink `swiftbar.15m.sh` from the installed package templates into the SwiftBar plugins folder. Its menu offers `Flush Now`, `Pause 4 Hours` (or `Resume` while a pause is active) and `Open Dashboard` for the default config. Do not grant SwiftBar Full Disk Access: `Flush Now` starts the installed LaunchAgent, which has its own grants.
   - Or run `cas menubar install` for the native menu bar app (macOS 14 or later, needs the Xcode Command Line Tools). It shows every profile and offers the same actions for the default config.
   - `cas launchd run-flush` starts the flush LaunchAgent now, or flushes directly if it is not loaded. It follows an active pause and the battery and hotspot settings.
   - `cas dashboard` writes `dashboard.html` to `state_dir` (mode `0600`) and opens it in the default browser.
7. **Clear a TCC drift warning after an upgrade:**
   - A Python or Homebrew upgrade can change the binary that holds the grants. `cas status`, `cas doctor` and SwiftBar then show a TCC drift warning, and scheduled runs may fail.
   - Run `cas doctor` to list the binaries, have the user grant Full Disk Access and Automation to each one again, then run `cas launchd install` to record the new binary. The warning stays until that last step.
8. **Pause and resume:**
   - `cas pause` holds `cas sync`, `cas export` and `cas flush` (including scheduled runs) for 4 hours; use `--hours N` or `--indefinite` for another length and `--reason TEXT` to add a note. Held runs report `paused_user` and exit 0.
   - `cas resume` ends the pause early; a timed pause ends by itself. `cas status` shows an active pause.
   - `--ignore-pause` on `sync`, `export` or `flush` runs that command once and keeps the pause.
9. **Battery and Low Power Mode:**
   - By default (`power.on_battery: flush_only`), `cas sync` on battery skips the export but still runs the transfer and bridge, and `cas export` does nothing. Use `pause` to hold `sync`, `export` and `flush` completely, or `full` to run as on AC power.
   - `power.respect_low_power_mode: true` (default) applies at least `flush_only` in Low Power Mode, even on AC power.
   - Held phases report `paused_power` and exit 0. For a first sync on battery, plug the Mac in or add `--ignore-pause`, which overrides the power settings for that run.
10. **Hotspots and Low Data Mode:**
    - By default (`network.on_expensive: flush_only`), exports also wait on a phone hotspot and on networks with Low Data Mode turned on, even on AC power. `pause` and `full` work as for `power.on_battery`; held phases report `paused_network` and exit 0, and `--ignore-pause` overrides the setting for one run.
    - Ordinary hotel Wi-Fi is not detected. Have the user turn on Low Data Mode for that network (System Settings → Wi-Fi → Details) to hold exports there.
    - This needs the Xcode Command Line Tools (`xcode-select --install`). If `cas doctor` shows `network_policy` as `not_available`, the setting is not active; the next `cas sync`, `cas export` or `cas flush` compiles the helper once the tools are installed.
11. **Test the archive after the first full sync:**
    - Run `cas restore --verify`. It only reads, and compares the files, keywords, albums and favorites on the NAS with the Photos library. It exits 0 only if everything was recovered and verified. `cas restore --verify --sandbox` shows an example with made-up data.
    - Keywords are read from the `.xmp` sidecars. If many are found only in the manifest, other software cannot see them: check whether Immich mounts the folder with `:rw`. Photos exported with `spool.sidecar_xmp: false` have no sidecar, which is not an error.
    - For missing albums, keywords or favorites, run `cas sync` and check again. For missing files or damaged sidecars, have the user restore them from a NAS snapshot or backup, because unchanged photos are not sent again.
    - The check does not open photos or compare their content.
12. **Heartbeat monitoring (optional, off by default):**
    - Offer this if the user wants an alert when the Mac stops syncing. Follow [Heartbeat Monitoring](https://github.com/combsmith/cloudalbumsync#heartbeat-monitoring) in the README for the period and grace times; a laptop needs a longer grace than a Mac that is always on.
    - The user creates one check for the sync and one for the flush, and adds the ping URLs to `~/.config/cloudalbumsync/secrets.env` (mode `0600`) as `CLOUDALBUMSYNC_HEARTBEAT_SYNC_URL` and `CLOUDALBUMSYNC_HEARTBEAT_FLUSH_URL`. The URLs are secrets: never ask for them in chat or put them in `config.yaml`.
    - Set `monitoring.provider` to `healthchecks`, `uptime_kuma` or `ntfy`. ntfy reports only failed runs and cannot notice that the Mac is off.
    - Test with `cas flush`, then check `heartbeat` in `cas doctor --redact`: `last_outcome` should be `sent` (`skipped` is normal for ntfy after a run that did not fail).
