"""waza's settings file, ~/.config/waza/config.json: model, effort, theme, and auto_learn.

    {"model": "magpie/claude/claude-opus-5-5", "effort": "high", "theme": "default", "auto_learn": false}

All keys are optional, and anything else in the file is left alone, so another program (magpie's Agents page) can
set the model by editing this one key and put back what was there. CLI flags and env vars come first.
"""

import json
import os
from pathlib import Path

FIELDS = ("model", "effort", "theme", "auto_learn")
_CACHE: tuple[str, tuple[int, int, int], dict] | None = None


def find_home(path=None):
    """./.waza when the current directory has one (a project's shared tools), else ~/.waza."""
    if path or os.environ.get("WAZA_HOME"):
        return Path(path or os.environ["WAZA_HOME"]).expanduser()
    local = Path.cwd() / ".waza"
    return local if local.is_dir() else Path.home() / ".waza"


def path():
    return Path.home() / ".config" / "waza" / "config.json"


def _load_cached():
    global _CACHE
    p = path()
    try:
        st = os.stat(p)
    except OSError:
        _CACHE = None
        return {}
    key = str(p)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    if _CACHE is not None and _CACHE[0] == key and _CACHE[1] == sig:
        return _CACHE[2]
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        _CACHE = None
        return {}
    if not isinstance(data, dict):
        _CACHE = None
        return {}
    _CACHE = (key, sig, data)
    return data


def get(name):
    value = _load_cached().get(name)
    if isinstance(value, bool):
        return value
    return value if isinstance(value, str) and value else None


def update(**fields):
    """Set the fields given (None leaves one as it is), keeping the rest of the file under a lock."""
    global _CACHE
    fields = {k: v for k, v in fields.items() if v is not None and k in FIELDS}
    if not fields:
        return
    p = path()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_file = None
    try:
        import fcntl

        lock_file = open(p.parent / ".config.lock", "a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if lock_file is not None:
            lock_file.close()
            lock_file = None
    try:
        try:
            existing = json.loads(p.read_text())
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}
        data = {**existing, **fields}
        import tempfile

        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".config.", suffix=".tmp")  # a new name each time
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(data, indent=2) + "\n")
            os.chmod(tmp, 0o644)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        _CACHE = None
    finally:
        if lock_file is not None:
            lock_file.close()
