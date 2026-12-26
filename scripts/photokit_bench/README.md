# PhotoKit benchmark

Runs the same album and favorite writes through the shipped JXA script and through PhotoKit, so
that others can reproduce the numbers. This is development tooling: it is not part of the wheel.

**It changes the System Photo Library.** Use a separate macOS user account or a virtual machine
with a disposable library, never an account that holds real photos.

## What protects a real library

`fill`, `run` and `check-errors` refuse to start unless both of these hold:

- the System Photo Library's file name starts with `CAS-Bench`, and
- `--confirm-disposable-library` is given.

The Python driver checks this first. The Swift program checks it again before every transaction,
and the driver asks it before every JXA batch. The Swift check also covers the library that Photos
has open, because that is the one JXA writes to. If a setting cannot be read, the tool refuses.

## Set up a separate account

1. In System Settings > Users & Groups, add a standard user and log in as that user.
2. Open Photos while holding Option, choose Create New, and name the library `CAS-Bench`.
3. In Photos > Settings > General, click Use as System Photo Library. Leave iCloud Photos off,
   unless you want to measure with it on.
4. Quit Photos and open it once more, so that macOS records the library.
5. Install the Xcode command line tools (`xcode-select --install`), clone this repository, and
   follow the install command in `AGENTS.md`.
6. In System Settings > Privacy & Security > Full Disk Access, allow Terminal and restart it. The
   tool reads `Photos.sqlite` and the Photos preferences.
7. Optional, for `check-errors`: create a smart album and a shared album by hand. Without a smart
   album the built-in Favorites album is used; without a shared album that case is skipped. The
   check may add a generated image to the shared album, so do not use one that other people see.

Run everything from the root of the repository. The examples use one work directory for the
compiled program and the ids of the imported images:

```bash
BENCH="python -m scripts.photokit_bench"
WORK="$HOME/cas-bench"
```

## Measure

```bash
# 1. Allow Photos access. Without --request this only prints the state and never prompts.
$BENCH permission --work-dir "$WORK" --request

# 2. Import both sets of generated images (500 and 5,000).
$BENCH fill --work-dir "$WORK" --set tuning --confirm-disposable-library
$BENCH fill --work-dir "$WORK" --set final --confirm-disposable-library

# 3. Run all four variants on the tuning set.
$BENCH run --work-dir "$WORK" --set tuning --output tuning.json --confirm-disposable-library

# 4. Print the PhotoKit variant that did best, then run JXA and that variant ONCE on the final
#    set. Replace photokit-25 below if another one was chosen.
$BENCH compare tuning.json
$BENCH run --work-dir "$WORK" --set final --variant jxa --variant photokit-25 \
  --output final.json --confirm-disposable-library

# 5. Judge that variant on the final result.
$BENCH compare tuning.json final.json

# 6. Compare album ids and visibility (read-only), then try writes that should fail.
$BENCH inspect --work-dir "$WORK" --output albums.json
$BENCH check-errors --work-dir "$WORK" --output errors.json --confirm-disposable-library
```

If the tool says that the System Photo Library could not be determined, do not work around it:
macOS did not record the library where the tool looks, so nothing protects the real one. macOS also
asks once whether Terminal may control Photos; allow it. Before posting
`albums.json`, check it for album names you do not want to share.

## What the numbers mean

- `workload.json` holds the operations, their order, the variants and the threshold. Every result
  contains its SHA-256, and `compare` refuses results from different workload files. Do not change
  the file after the first run.
- **Time per operation** is the transaction time divided by its operations. For PhotoKit this covers
  lookups, checks and the commit, without the library guard. For JXA it is `elapsed_ms` from the
  shipped script, which has a resolution of 1 ms. Percentiles cover successful operations only.
- **`total_s`** is the run time of all processes, including their start. JXA starts one process per
  50 operations, as the bridge does; PhotoKit uses one process per kind of operation.
- **`create_album`** includes adding the first photo, because the shipped script cannot create an
  empty album.
- **`visible_after_s`** is the time from the end of the last write process until all successful
  writes are in `Photos.sqlite`, or `null` after two minutes.
- **`errors`** counts failures by type, such as `crash:SIGABRT`, `timeout` or `jxa:-1728`.
- Each variant uses its own album names and starts with all favorites cleared. Albums of earlier
  variants stay, because deleting albums can prompt; JXA runs first and so sees the fewest.
- The verdict is `go` when p95 is at least 5 times lower than JXA for every kind of operation,
  `no-go` when it is not, and `inconclusive` when a write failed or did not become visible.

An interrupted run keeps the finished variants with `"complete": false`; `compare` refuses it.
Result files are never overwritten.

## Test permissions outside Terminal

Commands started from Terminal use Terminal's permissions, so test scheduled runs with a
LaunchAgent. This writes a plist and does not load it:

```bash
$BENCH launch-agent --output "$WORK/bench.plist" --log-dir "$WORK/logs" -- \
  "$(python -c 'import sys; print(sys.executable)')" -m scripts.photokit_bench \
  permission --work-dir "$WORK"

launchctl bootstrap "gui/$(id -u)" "$WORK/bench.plist"
launchctl kickstart "gui/$(id -u)/com.combsmith.cloudalbumsync.bench"
cat "$WORK"/logs/*.log
launchctl bootout "gui/$(id -u)/com.combsmith.cloudalbumsync.bench"
```

Add `--request` after `permission` to see what a prompt does. `tccutil reset Photos` returns the
account to the undecided state.

## Clean up

Log out of the account and delete it with its home folder in System Settings > Users & Groups.
