# Hash-locked workflow dependencies

GitHub Actions workflows install Python packages only from these lock files,
using `pip install --require-hashes`. This satisfies the OpenSSF Scorecard
Pinned-Dependencies check. The project itself is then installed with
`pip install --no-deps --no-build-isolation -e .`, so nothing outside the locks
gets fetched.

| Lock | Used by | Interpreter | Covers |
| --- | --- | --- | --- |
| `ci.txt` | `ci.yml` (`build-and-test`, `coverage`, `macos-smoke`), `sonarcloud.yml` | universal, 3.11+ | runtime + `mcp` + `test` + `keyring` + `build` + build backend |
| `copilot.txt` | `copilot-setup-steps.yml` | 3.12 (`linux`) | runtime + `all` + build backend |
| `build.txt` | `publish.yml` (`build` job), `ci.yml` (`macos-smoke`) | universal, 3.11+ | `build` extra (`build`, `twine`) + build backend |

`build-backend.in` mirrors `[build-system].requires` in `pyproject.toml`.
`publish.yml` runs `python -m build --no-isolation`, so its backend comes from `build.txt`.

## Regenerating

Each lock's header records the exact [uv](https://docs.astral.sh/uv/) command
that produced it. Run from the repository root, for example:

```bash
uv pip compile pyproject.toml requirements/build-backend.in --extra mcp --extra test --extra keyring --extra build \
  --universal --python-version 3.11 --generate-hashes --no-annotate -o requirements/ci.txt
```

Regenerate the affected locks whenever dependencies or extras change in
`pyproject.toml`. `tests/test_pinned_dependencies.py` enforces exact pins,
SHA-256 hashes, coverage of declared dependencies, and pinned workflow installs.

## Provenance

Regenerate locks only against the default PyPI index (`https://pypi.org/simple`).
Review the diff of each regenerated lock before committing.
