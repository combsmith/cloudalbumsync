# Photos Database Layouts

Each JSON file is the layout of `Photos.sqlite` on one macOS release, exactly as `cas doctor --schema-fingerprint` prints it and named after its Photos model version. The files hold table names, column names and declared types only: no rows, no row counts and no library name. `tests/test_photos_schema_corpus.py` checks the canary against every file here and picks up new files on its own.

## Sources

| File | macOS | Source |
| --- | --- | --- |
| `18508.json` | 15.4.1 | `tests/Test-15.4.1.photoslibrary` in osxphotos |
| `18600.json` | 15.7.2 | `tests/Test-Live-15.7.2.photoslibrary` in osxphotos |
| `19063.json` | 26.0 beta (named 16.0 at the time) | `tests/Test-16.0.0-beta.photoslibrary` in osxphotos |
| `19320.json` | 26.1 | `tests/Test-26.1.photoslibrary` in osxphotos |
| `270009700.json` | 27.0 beta 3 | `tests/Test-27.0.0-dev-beta-3photoslibrary.photoslibrary` in osxphotos |
| `270200900.json` | 27.2 | `tests/Test-27.2_with_ratings.photoslibrary` in osxphotos |

The sample libraries come from [RhetTbull/osxphotos](https://github.com/RhetTbull/osxphotos/tree/14a3962236571c999375d0440fc865d61e79cc48/tests) at commit `14a3962236571c999375d0440fc865d61e79cc48`. `macos_version` and `macos_build` are `null` in these files because they were not generated on the Mac that wrote the library. The tables of 18508 and 18600 are identical; only the model version differs.

There is no layout for the 27.3 beta (model version 270300000 and up) yet. It has to come from a tester's fingerprint.

## Adding a Layout

1. Save the pasted output of `cas doctor --schema-fingerprint` to a file outside the repository, or use a copy of a `Photos.sqlite` together with its `-wal` file.
2. Run `python scripts/photos_schema_fixture.py <file>` (`-` reads standard input). The script rejects unknown keys, names that are not plain identifiers and a digest that does not match. It replaces an existing file only with `--force`.
3. Add a row to the table above, then run `pytest tests/test_photos_schema_corpus.py`.

Never edit a layout by hand, and never put a database in this folder. If a layout fails the canary, fix `src/cloudalbumsync/photos_contract.py` or report it.

## License of the Sample Libraries

osxphotos is distributed under the MIT License:

```text
MIT License

Copyright (c) 2019-2026 Rhet Turnbull

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
