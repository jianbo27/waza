"""Keys kept out of the environment waza's processes start with, on macOS.

There, code in the sandbox can read the environment any process of the same user started with (sysctl
KERN_PROCARGS2), waza's own included, and no Seatbelt rule stops it. What a process puts into its environment
after it starts can't be read that way. So when waza starts with variables that look like credentials (the same
names the worker's environment leaves out), it starts itself again without them and gets their values over a
pipe; sub-agents get theirs the same way. On Linux the worker has its own PID namespace and sees no other
process, so nothing is needed there.
"""

import json
import os
import re
import sys
import tempfile

SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH|COOKIE", re.I)  # environment variables left out
_NON_SECRET_ENV = frozenset({"SSH_AUTH_SOCK"})

FD = "WAZA_KEYS_FD"  # inherited file descriptor carrying the credentials payload


def needed():
    return sys.platform == "darwin"


def credentials(environ):
    return {k: v for k, v in environ.items() if k not in _NON_SECRET_ENV and SECRET.search(k)}


def hand_over(environ):
    """(the environment without its credentials, an inheritable fd holding them), or (environ, None) when there is
    nothing to hand over. The caller passes the fd on (pass_fds) and closes it."""
    found = credentials(environ)
    if not found or not needed():
        return environ, None
    payload = json.dumps(found).encode()
    fd = None
    try:
        with tempfile.TemporaryFile() as tmp:
            tmp.write(payload)
            tmp.flush()
            tmp.seek(0)
            fd = os.dup(tmp.fileno())
        os.set_inheritable(fd, True)
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        return environ, None
    env = {k: v for k, v in environ.items() if k not in found}
    env[FD] = str(fd)
    return env, fd


def restart_clean(argv):
    """Start waza again without credentials in its starting environment, handing them over an unlinked fd. Returns only
    when there is nothing to do: not macOS, or no credentials. A process started clean calls take() instead."""
    env, fd = hand_over(dict(os.environ))
    if fd is None:
        return
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execve(sys.executable, [sys.executable, "-m", "waza", *argv], env)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def take():
    """In a process started by restart_clean or a swarm: the credentials, back into os.environ, where only this
    process's memory holds them. Returns whether this process received a clean handoff."""
    fd = os.environ.pop(FD, None)
    if fd is None:
        return False
    try:
        with os.fdopen(int(fd), "rb") as f:
            data = json.loads(f.read() or b"{}")
        if not isinstance(data, dict):
            return False
        os.environ.update({str(k): str(v) for k, v in data.items()})
    except (OSError, ValueError):
        return False
    return True
