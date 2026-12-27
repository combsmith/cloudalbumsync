"""Compile the bundled Swift helpers into a cache keyed by the hash of their source."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from ._safe_io import PinnedDir, verify_owner_only_file
from .exceptions import MetadataBridgeError, UnsafePathError

COMPILE_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class SwiftHelper:
    """A Swift template, the name of its compiled binary, and optional build settings.

    `info_plist` is embedded in the binary; `compiler_args` are passed to `swiftc`.
    """

    template: str
    binary_prefix: str
    info_plist: str = ""
    compiler_args: tuple[str, ...] = ()

    def source(self) -> str:
        template = files("cloudalbumsync.templates").joinpath(f"{self.template}.swift")
        return template.read_text(encoding="utf-8")

    def binary_name(self) -> str:
        text = f"{self.source()}\n{self.info_plist}"
        return f"{self.binary_prefix}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"


def _bin_dir(state_dir: Path) -> Path:
    return state_dir.resolve() / "bin"


def find_swift_helper(state_dir: Path, helper: SwiftHelper) -> Path | None:
    """Return the compiled helper if it is cached and private to this user; writes nothing."""
    try:
        return verify_owner_only_file(
            _bin_dir(state_dir) / helper.binary_name(), require_private=True
        )
    except (OSError, UnsafePathError):
        return None


def compile_swift_helper(
    state_dir: Path, helper: SwiftHelper, *, find_swiftc: Callable[[], str]
) -> Path:
    """Return the cached helper, compiling it first if needed (`find_swiftc` runs only then).

    The build happens in a private temporary folder and is moved into place when complete, so
    a parallel run never starts a partly written binary. The output already has its final name
    there because the linker includes that name in the code signature.
    """
    cached = find_swift_helper(state_dir, helper)
    if cached is not None:
        return cached
    swiftc = find_swiftc()
    bin_dir = _bin_dir(state_dir)
    with PinnedDir(bin_dir, create=True):
        os.chmod(bin_dir, 0o700)
    name = helper.binary_name()
    with tempfile.TemporaryDirectory(prefix=".build-", dir=bin_dir) as build:
        output = Path(build) / name
        _run_swiftc(swiftc, helper, output)
        os.chmod(output, 0o700)
        os.replace(output, bin_dir / name)
    return bin_dir / name


def _run_swiftc(swiftc: str, helper: SwiftHelper, output: Path) -> None:
    with PinnedDir(output.parent) as pinned:
        source = pinned.write_atomic(f"{helper.template}.swift", helper.source(), mode=0o600)
        cmd = [swiftc, "-warnings-as-errors", *helper.compiler_args, str(source)]
        if helper.info_plist and sys.platform == "darwin":
            plist = pinned.write_atomic("Info.plist", helper.info_plist, mode=0o600)
            for option in ("-sectcreate", "__TEXT", "__info_plist", str(plist)):
                cmd.extend(["-Xlinker", option])
    cmd.extend(["-o", str(output)])
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=COMPILE_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0:
        raise MetadataBridgeError(
            f"swiftc failed compiling {helper.template}: {proc.stderr.strip()[:400]}"
        )
