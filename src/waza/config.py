"""waza's settings file, ~/.config/waza/config.json: model, effort, theme, and auto_learn.

    {"model": "magpie/claude/claude-opus-5-5", "effort": "high", "theme": "default", "auto_learn": false}

All keys are optional, and anything else in the file is left alone, so another program (magpie's Agents page) can
set the model by editing this one key and put back what was there. CLI flags and env vars come first.
"""

import json
import os
import threading
from pathlib import Path

FIELDS = ("model", "effort", "theme", "auto_learn")
_BOOL_FIELDS = frozenset({"auto_learn"})
_CACHE_LOCK = threading.Lock()
_CACHE: tuple[str, tuple[int, int, int], dict] | None = None


def find_home(path=None):
    """./.waza when the current directory has a real (non-symlink) one, else ~/.waza."""
    if path or os.environ.get("WAZA_HOME"):
        return Path(path or os.environ["WAZA_HOME"]).expanduser()
    local = Path.cwd() / ".waza"
    return local if (local.is_dir() and not local.is_symlink()) else Path.home() / ".waza"


def path():
    return Path.home() / ".config" / "waza" / "config.json"


def _load_cached():
    global _CACHE
    p = path()
    if p.is_symlink():
        with _CACHE_LOCK:
            _CACHE = None
        return {}
    try:
        st = os.lstat(p)
    except OSError:
        with _CACHE_LOCK:
            _CACHE = None
        return {}
    key = str(p)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    with _CACHE_LOCK:
        if _CACHE is not None and _CACHE[0] == key and _CACHE[1] == sig:
            return _CACHE[2]
    try:
        fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        with _CACHE_LOCK:
            _CACHE = None
        return {}
    if not isinstance(data, dict):
        with _CACHE_LOCK:
            _CACHE = None
        return {}
    with _CACHE_LOCK:
        _CACHE = (key, sig, data)
    return data


def get(name):
    value = _load_cached().get(name)
    if name in _BOOL_FIELDS:
        return value if isinstance(value, bool) else None
    return value if isinstance(value, str) and value else None


def update(**fields):
    """Set the fields given (None leaves one as it is), keeping the rest of the file under a lock."""
    global _CACHE
    fields = {k: v for k, v in fields.items() if v is not None and k in FIELDS}
    if not fields:
        return
    p = path()
    if p.is_symlink():
        raise OSError(f"refusing to overwrite symlink {p}")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = None
    try:
        import fcntl

        lock_fd = os.open(str(p.parent / ".config.lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if lock_fd is not None:
            os.close(lock_fd)
            lock_fd = None
    try:
        try:
            fd_r = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd_r, "r", encoding="utf-8", errors="replace") as f:
                existing = json.load(f)
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}
        data = {**existing, **fields}
        import tempfile

        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".config.", suffix=".tmp")  # a new name each time
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=2) + "\n")
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        with _CACHE_LOCK:
            _CACHE = None
    finally:
        if lock_fd is not None:
            try:
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(lock_fd)
