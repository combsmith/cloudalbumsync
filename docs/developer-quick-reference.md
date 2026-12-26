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

## macOS-Specific Verification

On macOS runners (and `ci.yml`'s `macos-smoke` job):

```bash
swiftc -warnings-as-errors src/cloudalbumsync/templates/AlbumRemoveHelper.swift -o /tmp/cas-album-remove
swiftc -warnings-as-errors src/cloudalbumsync/templates/NetworkCostHelper.swift -o /tmp/cas-network-cost
/tmp/cas-network-cost   # prints {"expensive": bool, "constrained": bool}
swiftc -warnings-as-errors scripts/photokit_bench/PhotoKitBench.swift -o /tmp/cas-photokit-bench
bash -n src/cloudalbumsync/templates/swiftbar.15m.sh
```

## Release Note

`cloudalbumsync` `0.0.1` is reserved on PyPI; configure OIDC Trusted Publishing directly on the existing PyPI project pointing to `combsmith/cloudalbumsync` (`publish.yml`, environment `pypi`).
