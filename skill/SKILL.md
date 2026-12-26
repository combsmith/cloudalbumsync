---
name: cloudalbumsync-setup
description: Guide a macOS user through configuring, verifying, and scheduling CloudAlbumSync (macOS Photos Library to NAS & Immich Sync) safely.
---

# CloudAlbumSync Onboarding Skill

Walk the user through each gate in order without asking them to paste API keys or private passwords into chat:

1. **Install prerequisites:**
   - `pipx install osxphotos` (minimum `0.68.0`)
   - `pip install "cloudalbumsync[mcp]"`
2. **Initialize config:**
   - Run `cas init && chmod 600 ~/.config/cloudalbumsync/config.yaml`.
   - Confirm `spool.dir` and `state_dir` are separate APFS directories.
   - Keep `spool.filename_template` set to `{original_name}_{uuid|slice(0:8)}`.
3. **Configure SSH key auth (`BatchMode=yes`):**
   - Verify the NAS host key is already recorded in `~/.ssh/known_hosts` (`StrictHostKeyChecking=yes` is mandatory).
   - Each configuration manages one macOS System Photo Library; for a secondary export-only library (write-back is off by default when `photos.writeback_enabled` is not set and the library is confirmed to differ from the System Photo Library, but stays on if that cannot be determined, so set `photos.writeback_enabled: false` explicitly; an explicit `true` makes the bridge step fail), use a separate config file, `state_dir`, `spool.dir`, and `nas.remote_path`. The built-in `cas launchd install` uses fixed agent labels and plist filenames, so it schedules only one configuration (a second install overwrites the first); run secondary libraries manually with `cas --config SECOND sync`.
4. **Configure Immich `:ro` External Library & credentials:**
   - Use one NAS folder per library, side by side (`<remote_root>/<name>/YYYY/MM/`, for example `/volume1/photos/archive/2026/12/`), and one Immich External Library per folder. Never nest one library's folder inside another's; `cas transfer` refuses to copy when it finds that.
   - Mount the NAS folder read-only (`:ro`) in Immich and set `immich.external_root` to the container mount path.
   - Have the user create `~/.config/cloudalbumsync/secrets.env` (mode `0600`) containing `CLOUDALBUMSYNC_IMMICH_API_KEY=<key>` for unattended `launchd` runs.
5. **Grant macOS TCC permissions:**
   - System Settings → Privacy & Security → Full Disk Access (grant to Terminal / Python wrapper).
   - System Settings → Privacy & Security → Automation → allow controlling `Photos.app`.
   - Note: Homebrew Python upgrades can invalidate TCC approvals (`cdhash` change).
6. **Verify before scheduling:**
   - Run `cas doctor --redact` and confirm zero errors.
   - Run `cas sync --dry-run` and review planned counts.
7. **Schedule LaunchAgents & SwiftBar:**
   - Run `cas launchd install` (`LimitLoadToSessionType=Aqua`).
   - Optionally symlink `swiftbar.15m.sh` from the installed package templates into the SwiftBar plugins folder.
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
