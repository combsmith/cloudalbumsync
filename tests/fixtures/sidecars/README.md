# Sidecar Fixtures

Made-up data in the two real layouts of an `.xmp` sidecar:

- `osxphotos.xmp`: rendered from the `xmp_sidecar.mako` template of `osxphotos` 0.78.3, with its blank lines removed as `osxphotos` does.
- `immich.xmp`: the same file rewritten by the ExifTool release that Immich bundles (13.69), with other tags. `Café` and `rock & roll` are lost, and `Alps` is new.

`osxphotos_xmp_sidecar.mako` is the template itself, copied from `osxphotos` 0.78.3 with its MIT notice added on top. `tests/test_xmp_person_names.py` compares the shipped `xmp_sidecar_no_persons.mako` with it.
