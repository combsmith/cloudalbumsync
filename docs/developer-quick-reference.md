# Developer Quick Reference

## Regenerating Hash-Locked Dependencies

When changing `pyproject.toml` dependencies or optional extras, regenerate the affected locks against the default PyPI index only:

```bash
uv pip compile pyproject.toml requirements/build-backend.in --extra mcp --extra test --extra keyring --extra build \
  --universal --python-version 3.11 --generate-hashes --no-annotate -o requirements/ci.txt

uv pip compile pyproject.toml requirements/build-backend.in --extra all \
  --python-version 3.12 --python-platform x86_64-unknown-linux-gnu \
  --generate-hashes --no-annotate -o requirements/copilot.txt

uv pip compile pyproject.toml requirements/build-backend.in --extra build \
  --universal --python-version 3.11 \
  --generate-hashes --no-annotate -o requirements/build.txt
```

## Adding a Photos Database Layout

When a new macOS release changes the Photos database, turn a shared `cas doctor --schema-fingerprint` report into a test fixture and record its source in [the fixtures README](../tests/fixtures/photos_schemas/README.md):

```bash
python scripts/photos_schema_fixture.py <fingerprint.json or Photos.sqlite>
```

## Adding an Immich Release

When Immich publishes a new minor or major release, or after a field is added to `immich_contract.py`, generate the API excerpt from the published description and record its tag and commit in [the fixtures README](../tests/fixtures/immich_api/README.md), which lists all steps:

```bash
python scripts/immich_api_fixture.py <immich-openapi-specs.json>
```

## macOS-Specific Verification

On macOS runners (and `ci.yml`'s `macos-smoke` job):

```bash
swiftc -warnings-as-errors src/cloudalbumsync/templates/AlbumRemoveHelper.swift -o /tmp/cas-album-remove
swiftc -warnings-as-errors src/cloudalbumsync/templates/NetworkCostHelper.swift -o /tmp/cas-network-cost
/tmp/cas-network-cost   # prints {"expensive": bool, "constrained": bool}
swiftc -warnings-as-errors -parse-as-library -framework SwiftUI -framework AppKit \
  src/cloudalbumsync/templates/MenuBarApp.swift -o /tmp/cas-menubar
cas status --sandbox --json > /tmp/cas-status.json
/tmp/cas-menubar --self-test /tmp/cas-status.json   # prints {"ok": true, ...} without opening the menu
swiftc -warnings-as-errors scripts/photokit_bench/PhotoKitBench.swift -o /tmp/cas-photokit-bench
bash -n src/cloudalbumsync/templates/swiftbar.15m.sh
```

## Release Note

`cloudalbumsync` `0.0.1` is reserved on PyPI; configure OIDC Trusted Publishing directly on the existing PyPI project pointing to `combsmith/cloudalbumsync` (`publish.yml`, environment `pypi`).

## Release Flow

A release happens when the `version` in `pyproject.toml` changes on `main`. `publish.yml` then:

1. builds the distributions once,
2. uploads them to PyPI (`publish` job),
3. creates the GitHub release and tag (`release` job),
4. opens a pull request in `combsmith/homebrew-tap` with the updated formula (`homebrew-tap` job).

The `homebrew-tap` job copies `packaging/homebrew/cloudalbumsync.rb`, which stays the source, and updates the source URL, `sha256` and Python resources in the copy. The version comes from the source URL. The job stops if the `sha256` on PyPI differs from the file built in the same run, or if `brew audit --strict` fails. It pushes only to the branch `cloudalbumsync-<version>`, never to the tap's default branch, and a repeated run replaces that branch and updates its open pull request. Make changes to the rest of the formula in this repository, not in the tap.

A failure in this job does not affect the PyPI or GitHub release. To try again, use **Re-run failed jobs** on the same run. A new manual run builds a new source distribution, which does not match the file already on PyPI.

To preview the formula changes, run the workflow by hand with `dry_run` enabled. It needs no credential and opens no pull request. The source URL and `sha256` it prints belong to the file built in that run, so the real release will have different values.

### Tap Credential

The job reads the Actions secret `HOMEBREW_TAP_GITHUB_TOKEN`. Without it, the job shows a notice and skips the tap update. Use a fine-grained personal access token with the minimum scope:

- Repository access: only `combsmith/homebrew-tap`
- Contents: read and write
- Pull requests: read and write

### Updating the Tap by Hand

On a Mac, from a checkout of the released commit:

```bash
version=0.2.0   # the released version
git clone https://github.com/combsmith/homebrew-tap.git ../homebrew-tap
mkdir -p dist-pypi ../homebrew-tap/Formula
curl -fsSL "https://pypi.org/pypi/cloudalbumsync/${version}/json" |
  python3 -c 'import json, sys; print(next(f["url"] for f in json.load(sys.stdin)["urls"] if f["packagetype"] == "sdist"))' |
  xargs curl -fsSL -o "dist-pypi/cloudalbumsync-${version}.tar.gz"

# Update a copy in a temporary local tap, as the job does.
brew tap-new --no-git local/cas-release
formula="$(brew --repository local/cas-release)/Formula/cloudalbumsync.rb"
cp packaging/homebrew/cloudalbumsync.rb "${formula}"
brew trust --formula local/cas-release/cloudalbumsync
python3 -m scripts.update_homebrew_formula pin --formula "${formula}" --dist-dir dist-pypi --source local
brew update-python-resources local/cas-release/cloudalbumsync
python3 -m scripts.update_homebrew_formula pin --formula "${formula}" --dist-dir dist-pypi --source pypi
brew audit --strict --formula local/cas-release/cloudalbumsync

cp "${formula}" ../homebrew-tap/Formula/cloudalbumsync.rb
brew untap local/cas-release
rm -r dist-pypi
```

`scripts/update_homebrew_formula.py` needs Python 3.11 or later. Then commit the formula to a branch in `../homebrew-tap` and open a pull request.

### First Tap Release

The first tap release must be a version that contains `cas setup`, because the formula's caveats send users to it.

1. Create the public repository `combsmith/homebrew-tap` with a README. The job refuses a repository without commits, because the first branch pushed to it would become the default branch.
2. Add the `HOMEBREW_TAP_GITHUB_TOKEN` secret to `combsmith/cloudalbumsync`.
3. Release a new version, then review and merge the pull request in the tap.
4. On a Mac, check that `brew install combsmith/tap/cloudalbumsync` works.
5. Add the install command to the README and update its Homebrew row, which says "Not published yet". `tests/test_homebrew_formula.py` checks that the README has no `brew install` command, so change that test too.
