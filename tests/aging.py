"""Push file mtimes into the past so a test's next change always gets a newer mtime.

Linux stamps files with a coarse clock (one kernel tick, about 4 ms in Docker Desktop's VM), so a directory changed
twice within one tick keeps its first mtime, and a cache keyed on mtimes can't see the second change. Real use leaves
far more than a tick between two changes; a test that sets files up and changes them within milliseconds ages the
setup first, as git's own tests do for racy timestamps.
"""

import os
import time


def _past_ns(seconds: float) -> int:
    return time.time_ns() - int(seconds * 1_000_000_000)


def age(*paths: str | os.PathLike[str], seconds: float = 10) -> None:
    """Set the access and modification times of each existing path (not what's inside) `seconds` into the past."""
    past = _past_ns(seconds)
    for p in paths:
        if os.path.lexists(p):
            os.utime(p, ns=(past, past), follow_symlinks=False)


def age_tree(root: str | os.PathLike[str], seconds: float = 10) -> None:
    """Like age(), for root and everything under it."""
    past = _past_ns(seconds)
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            os.utime(os.path.join(d, name), ns=(past, past), follow_symlinks=False)
    os.utime(root, ns=(past, past), follow_symlinks=False)
