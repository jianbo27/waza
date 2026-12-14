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
    import tempfile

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


# `python -m <module>` that never imports waza from the working directory, which sandboxed code can write: `-m` and `-c`
# put it first on sys.path, so a planted waza/ there would run outside the sandbox. -P and PYTHONSAFEPATH only exist
# from Python 3.11; PYTHONSAFEPATH is set as well and taken out again, so the child's own children don't inherit it.
_BOOT = """\
import os, sys
{unset}try:
    _cwd = os.getcwd()
except OSError:
    _cwd = None
_real = os.path.realpath(_cwd) if _cwd else None
sys.path[:] = [p for p in sys.path if p not in ("", ".") and (_real is None or os.path.realpath(p) != _real)]
import runpy
_mod = sys.argv.pop(1)
{keep_cwd}runpy.run_module(_mod, run_name="__main__", alter_sys=True)
"""


def python_m(module, args, env, *, python=None, keep_cwd=False):
    """(argv, env) that run `python -m module *args` with the working directory off sys.path while the module's
    package is imported. keep_cwd puts it back afterwards, as -m would, for code the module goes on to run."""
    env = dict(env)
    unset = ""
    if "PYTHONSAFEPATH" not in env:
        env["PYTHONSAFEPATH"] = "1"
        unset = 'os.environ.pop("PYTHONSAFEPATH", None)\n'
    restore = '__import__(_mod.partition(".")[0])\nif _cwd:\n    sys.path.insert(0, _cwd)\n' if keep_cwd else ""
    code = _BOOT.format(unset=unset, keep_cwd=restore)
    return [python or sys.executable, "-c", code, module, *args], env


def restart_clean(argv):
    """Start waza again without credentials in its starting environment, handing them over an unlinked fd. Returns only
    when there is nothing to do: not macOS, or no credentials. A process started clean calls take() instead."""
    env, fd = hand_over(dict(os.environ))
    if fd is None:
        return
    cmd, env = python_m("waza", argv, env)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execve(cmd[0], cmd, env)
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
