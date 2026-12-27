# Immich API Excerpts

Each JSON file describes the part of the Immich API that `cas` uses, as published for one release. `scripts/immich_api_fixture.py` generated them, and `tests/test_immich_api_corpus.py` checks `src/cloudalbumsync/immich_contract.py` against every file here. It picks up new files on its own.

A file lists the endpoints and fields in the contract, and the parents of those fields. For each it has the type, the allowed values, whether it may be null, is required or is deprecated, and for each endpoint the API key permission. A field of the contract that is not in a file is not in the API of that release. The files hold no text from Immich: no descriptions, examples or history notes. Immich is licensed under AGPL-3.0, so never add such text or a full API description to this repository.

## Sources

Each file comes from `open-api/immich-openapi-specs.json` in [immich-app/immich](https://github.com/immich-app/immich) at the tag of the release.

| File | Tag | Commit |
| --- | --- | --- |
| `3.0.0.json` | `v3.0.0` | `05d838b560d5e9316e6512af2af692975a82bb45` |
| `3.2.0.json` | `v3.2.0` | `1b6098c9dbfffe978bec2d414606ed7a4c8e019a` |
| `3.4.3.json` | `v3.4.3` | `3cda48cf1587ab1d7bece6a52418bc78b4f98789` |
| `4.0.1.json` | `v4.0.1` | `276e3c4d6ad2090ae82fbd530a3cef6912ecae1a` |

3.0.0 and 3.2.0 are the first releases of their shape, 3.4.3 is the last 3.x release, and 4.0.1 is the newest. [ADR-0009](../../../docs/adr/0009-supported-immich-versions.md) says which releases need a file.

## Adding a Release

1. Download the API description of the final release to a folder outside the repository, and look up the commit of the tag. If the second command prints two lines, use the commit of the line that ends in `^{}`.

   ```bash
   version=4.0.1   # the release to add
   curl -fsSL -o /tmp/immich-openapi-specs.json "https://raw.githubusercontent.com/immich-app/immich/v${version}/open-api/immich-openapi-specs.json"
   git ls-remote https://github.com/immich-app/immich "refs/tags/v${version}" "refs/tags/v${version}^{}"
   ```

2. Run `python scripts/immich_api_fixture.py /tmp/immich-openapi-specs.json`. The script makes no network request. It refuses pre-releases and anything it does not understand, and replaces an existing file only with `--force`.
3. Add a row to the table above. If the release is the newest, also raise `NEWEST_TESTED_VERSION` in `immich_contract.py`.
4. Run `pytest tests/test_immich_api_corpus.py tests/test_immich_shapes.py`. The second file runs the bridge against a server of each release here.

Never edit a file by hand. If a file fails the check, fix the client or the contract. After adding a field to the contract, generate every file again with `--force` from the tags above.
