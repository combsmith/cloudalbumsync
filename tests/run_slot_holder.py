"""Helper that holds the shared run lock in a separate, real process."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_HOLD = """
import sys
from pathlib import Path
from cloudalbumsync.lock import RunSlot
slot = RunSlot(profile=sys.argv[2], command=sys.argv[3], path=Path(sys.argv[1]))
assert slot.acquire(wait=False)
print("held", flush=True)
sys.stdin.readline()
slot.release()
"""


@contextmanager
def holder_process(
    path: Path, *, profile: str = "archive", command: str = "sync"
) -> Iterator[subprocess.Popen[str]]:
    """Run a process that holds the lock until its stdin gets a line, or it is killed."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(path), profile, command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline() == "held\n"
        yield proc
    finally:
        proc.kill()
        proc.communicate(timeout=10)


def let_go(proc: subprocess.Popen[str]) -> None:
    """Tell the holder to release the lock normally."""
    assert proc.stdin is not None
    proc.stdin.write("\n")
    proc.stdin.flush()
