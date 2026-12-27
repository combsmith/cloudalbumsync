# iCloud Availability Values

Each JSON file lists the availability values that Photos used for originals in one real library, as written by `scripts/icloud_availability.py --fixture`. The files hold column values and versions only: no counts, sizes, names, UUIDs or paths. There are none yet.

## Sources

| File | macOS | Source |
| --- | --- | --- |

## File Format

| Key | Content |
| --- | --- |
| `format_version` | Version of this format, now `1` |
| `versions` | `photos_model_version` of the library, and `macos_version`, `macos_build` and `osxphotos` of the Mac that ran the script; `null` if unknown |
| `resources` | Each combination of `resource_type` (`ZRESOURCETYPE`), `data_store_subtype` (`ZDATASTORESUBTYPE`), `local_availability` (`ZLOCALAVAILABILITY`) and `remote_availability` (`ZREMOTEAVAILABILITY`) |
| `main_originals.files` | Each combination of `local_availability` and `file` for main originals (`data_store_subtype` 1) |
| `main_originals.outside_originals_folder` | Each combination of `local_availability` and `location` for main originals that Photos keeps elsewhere |

Values are written as they are in the database, and `null` is an empty column. Photos in Recently Deleted are left out.

`file` is the result of looking for the file in the `originals` folder:

- `present`: the file exists.
- `missing`: the file does not exist.
- `not_a_file`: something else has that name, such as a folder or a symbolic link.
- `unreadable`: the lookup failed for another reason.
- `unsafe_path`: the database has no usable folder and name, so nothing was looked up.

`location` is `referenced` (a file that was never copied into the library), `shared_with_you` (not saved to the library) or `shared_moment` (not in `originals`, so it can be in the folder for shared moments).

## Adding a File

1. On the Mac with the library, install osxphotos and run this from the repository, with the development install active:

   ```bash
   python scripts/icloud_availability.py --library <path> --fixture tests/fixtures/icloud_availability/<photos_model_version>.json
   ```

   The full report with counts appears on standard output. It is not meant to be committed. The script replaces an existing file only with `--force`.
2. Add a row to the table above.

Never edit a file by hand, and never put a database in this folder.

## Reading the Full Report

- Photos writes to its database with a delay. An original that was downloaded a moment ago can still be marked as not local, so a few differences are normal.
- osxphotos reads the same column as the script (`ZLOCALAVAILABILITY`). Agreement in `osxphotos_missing` shows only that both look at the same photos; the file on disk is the independent evidence.
- `osxphotos query` leaves out burst frames that were not selected. If such a frame is missing, it is counted under `database_only`.
- `without_main_original` counts photos that osxphotos calls missing but that have no main original entry, such as photos in shared albums.
