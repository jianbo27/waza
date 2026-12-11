"""The namespace in a separate process, inside the OS sandbox.

waza's own process keeps the model calls, the UI and the host tools. The worker holds the namespace and the made
tools and runs every block. They talk over the worker's stdin and stdout, one JSON message per line. Host tools
stay in waza's process: the worker calls them over the same pipe, with JSON arguments, and gets their results
pickled. Nothing the worker sends is unpickled, so code in the sandbox can't make waza's process run anything.

A block that doesn't stop at its time limit, or a worker that dies, costs the namespace but not the session:
waza starts a new worker, loads the made tools again and tells the model.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from concurrent.futures import ThreadPoolExecutor
    import subprocess
    from ._session import Session

GRACE = 15  # seconds past a block's own time limit before waza kills a worker that doesn't answer


def pack(value):
    import base64
    import pickle

    return base64.b64encode(pickle.dumps(value)).decode()


def unpack(text):
    import base64
    import pickle

    return pickle.loads(base64.b64decode(text))


_JSON_PRIMITIVES = (type(None), bool, int, str)


def jsonable(value):
    """value itself when it has a JSON form, else its repr."""
    t = type(value)
    if t in _JSON_PRIMITIVES:
        return value
    if t is float:
        import math

        return value if math.isfinite(value) else repr(value)
    try:
        json.dumps(value, allow_nan=False)
        return value
    except (TypeError, ValueError):
        return repr(value)


# --- the worker process ---------------------------------------------------------------------


class Worker:
    def __init__(self, rfile, wfile):
        import tempfile

        self.r, self.w = rfile, wfile
        self.session: Session = None  # ty: ignore[invalid-assignment]  made by op_init, always the first message
        self._cap = tempfile.TemporaryFile()
        self._saved_fds = (os.dup(1), os.dup(2))
        self._send_lock = threading.Lock()
        self._ops: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._cid = 0
        self._eof = False
        self._reader = threading.Thread(target=self._read_loop, name="waza-worker-rx", daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            while True:
                line = self.r.readline()
                if not line:
                    break
                msg = json.loads(line)
                if msg.get("interrupt"):
                    try:
                        if os.name != "nt":
                            os.kill(os.getpid(), signal.SIGINT)
                        else:
                            import _thread

                            _thread.interrupt_main()
                    except OSError:
                        pass
                elif "cid" in msg:
                    cid = msg["cid"]
                    with self._pending_lock:
                        pair = self._pending.pop(cid, None)
                    if pair is not None:
                        ev, box = pair
                        box.append(msg)
                        ev.set()
                else:
                    self._ops.put(msg)
        except Exception:
            pass
        finally:
            self._eof = True
            with self._pending_lock:
                for ev, box in self._pending.values():
                    box.append(None)
                    ev.set()
                self._pending.clear()
            self._ops.put(None)

    def send(self, msg):
        raw = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        with self._send_lock:
            self.w.write(raw)
            self.w.flush()

    def recv(self):
        msg = self._ops.get()
        if msg is None:
            raise EOFError
        return msg

    def remote(self, name, doc):
        """A stand-in for a host tool: calls it in waza's process (thread-safe & concurrently multiplexed via cid)."""

        def call(*args, **kwargs):
            with self._pending_lock:
                if self._eof:
                    raise EOFError("host pipe closed")
                self._cid += 1
                cid = self._cid
                ev = threading.Event()
                box: list[Any] = []
                self._pending[cid] = (ev, box)
            try:
                msg = {"call": name, "cid": cid, "args": args, "kwargs": kwargs}
                raw = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
            except (TypeError, ValueError) as e:
                with self._pending_lock:
                    self._pending.pop(cid, None)
                raise TypeError(f"{name}() runs outside the sandbox, so its arguments must be JSON values ({e})") from None
            can_timer = hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
            paused = signal.setitimer(signal.ITIMER_REAL, 0) if can_timer else (0.0, 0.0)
            try:
                with self._send_lock:
                    self.w.write(raw)
                    self.w.flush()
                ev.wait()
            except BaseException:
                with self._pending_lock:
                    self._pending.pop(cid, None)
                raise
            finally:
                if can_timer and paused[0]:
                    signal.setitimer(signal.ITIMER_REAL, *paused)
            reply = box[0] if box else None
            if reply is None:
                raise EOFError("host pipe closed")
            if "error" in reply:
                raise unpack(reply["error"])
            return unpack(reply["value"])

        call.__name__ = call.__qualname__ = name
        call.__doc__ = doc
        return call

    def guarded(self, fn):
        """fn() with Ctrl-C enabled and everything written to fds 1 and 2 captured. Returns (result, captured)."""
        cap = self._cap
        cap_fd = cap.fileno()
        cap.seek(0)
        cap.truncate(0)
        saved_1, saved_2 = self._saved_fds
        os.dup2(cap_fd, 1)
        os.dup2(cap_fd, 2)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            result = fn()
        except KeyboardInterrupt:
            result = KeyboardInterrupt
        finally:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            os.dup2(saved_1, 1)
            os.dup2(saved_2, 2)
        st_size = os.fstat(cap_fd).st_size
        if st_size == 0:
            return result, ""
        max_bytes = 64_000
        if st_size <= max_bytes:
            cap.seek(0)
            raw = cap.read()
        else:
            half = max_bytes // 2
            cap.seek(0)
            head = cap.read(half)
            cap.seek(st_size - half)
            tail = cap.read(half)
            raw = head + f"\n… [{st_size - max_bytes} bytes clipped] …\n".encode() + tail
        return result, raw.decode(errors="replace").strip()

    # --- operations: each returns the reply ---

    def op_init(self, home, native, remote, timeout):
        from ._session import BUILTIN, Session

        host = {name: BUILTIN[name] for name in native}
        host.update({name: self.remote(name, doc) for name, doc in remote.items()})
        self.session = Session(home, host, timeout)
        self.session.on_make = lambda name: self.send({"made": name})
        return {"made": list(self.session.made), "listing": self.session.listing()}

    def op_run(self, code):
        from .repl import clip

        s = self.session
        result, captured = self.guarded(lambda: s.run(code))
        if result is KeyboardInterrupt:
            return {"out": f"{captured}\nKeyboardInterrupt".strip(), "submitted": False, "value": None, "error": True}
        out, submitted, value = result
        if captured:  # os.system, subprocesses and C code write to the fds directly
            out = clip(captured if out == "(no output)" else f"{captured}\n{out}", s.repl.limit)
        return {"out": out, "submitted": submitted, "value": jsonable(value), "error": s.repl.error is not None}

    def op_call_tool(self, name, args):
        from .repl import clip

        result, captured = self.guarded(lambda: self.session.call_tool(name, args))
        if result is KeyboardInterrupt:
            return {"out": f"{captured}\nKeyboardInterrupt".strip(), "failed": True}
        out, failed = result
        text = f"{captured}\n{out}" if captured else out
        return {"out": clip(text, self.session.repl.limit), "failed": failed}

    def op_listing(self):
        return self.session.listing()

    def op_inventory(self):
        return self.session.inventory()

    def op_archive(self, items):
        self.session.archive(items)

    def op_end_task(self):
        return self.session.end_task()

    def op_schemas(self):
        return self.session.tool_schemas()

    def op_check_all(self):
        return self.session.check_all()

    def op_snapshot(self):
        return self.session.snapshot()

    def op_restore(self, blob):
        return self.session.restore(blob)

    def serve(self):
        try:
            while True:
                try:
                    msg = self.recv()
                except EOFError:
                    return
                op = msg.pop("op")
                try:
                    self.send({"reply": getattr(self, f"op_{op}")(**msg)})
                except Exception as e:
                    self.send({"fail": f"{type(e).__name__}: {e}"})
        finally:
            if self.session is not None:
                with contextlib.suppress(Exception):
                    self.session.close()
            self._cap.close()
            for fd in self._saved_fds:
                with contextlib.suppress(OSError):
                    os.close(fd)


def main():
    # The protocol gets private copies of fds 0 and 1. Code that reads stdin sees /dev/null, and anything written
    # to fd 1 between blocks goes to stderr, so neither can disturb the protocol.
    rfile, wfile = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    sys.stdin = open(os.devnull)  # noqa: SIM115
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # only while a block runs does Ctrl-C reach the code
    Worker(rfile, wfile).serve()


# --- waza's side ---------------------------------------------------------------------------


class Died(Exception):
    pass


class Hung(Exception):
    pass


_SPAWNER_LOCK = threading.Lock()
_SPAWNER_PID = 0
_SPAWNER_Q: queue.Queue[Any] | None = None
_SPAWNER_THREAD: threading.Thread | None = None


def _spawn_on_persistent_thread(fn):
    """Run `fn()` on a process-lifetime daemon thread so Linux `bwrap --die-with-parent`
    (which binds PR_SET_PDEATHSIG to the spawning OS thread) is never killed when a
    short-lived boot or speculative-execution thread exits."""
    global _SPAWNER_PID, _SPAWNER_Q, _SPAWNER_THREAD
    pid = os.getpid()
    with _SPAWNER_LOCK:
        if _SPAWNER_PID != pid or _SPAWNER_Q is None or _SPAWNER_THREAD is None or not _SPAWNER_THREAD.is_alive():
            q: queue.Queue[Any] = queue.Queue()

            def _loop(work_q=q):
                while True:
                    job, done, box = work_q.get()
                    try:
                        box.append((True, job()))
                    except BaseException as exc:
                        box.append((False, exc))
                    finally:
                        done.set()

            t = threading.Thread(target=_loop, name="waza-linux-spawner", daemon=True)
            t.start()
            _SPAWNER_PID = pid
            _SPAWNER_Q = q
            _SPAWNER_THREAD = t
        work_q = _SPAWNER_Q
    done = threading.Event()
    box: list[tuple[bool, Any]] = []
    work_q.put((fn, done, box))
    done.wait()
    ok, res = box[0]
    if ok:
        return res
    raise res


class WorkerSession:
    """The interface of agent.Session, with the namespace in a worker process inside the sandbox."""

    thread_safe_run = True  # WorkerSession.run() uses pipes to a worker subprocess (safe for speculative exec thread)

    def __init__(self, home=None, tools=None, timeout=600, policy=None, python=None, defer_start=False):
        import tempfile
        from pathlib import Path

        from ._session import BUILTIN
        from .config import find_home

        self.home = find_home(home)
        self.host = dict(BUILTIN) if tools is None else dict(tools)
        self.timeout, self.policy = timeout, policy
        self.python = python or sys.executable  # the interpreter code runs under, such as the project's own
        self.made, self.new, self.transcript = {}, [], []
        self.on_make = None
        self.error = None
        self.proc: subprocess.Popen[bytes] | None = None
        self.errlog = None
        self._lifecycle_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._tool_pool: ThreadPoolExecutor | None = None
        self._remote: dict[str, Any] = {}
        self._listing_cache: str | None = None
        self._ready_ev = threading.Event()
        self._start_error: BaseException | None = None
        self._closed = False
        self._restart_lock = threading.Lock()
        self._boot_thread: threading.Thread | None = None
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="waza-")))  # the worker's own temporary directory
        if defer_start:
            # Read tool names from disk statically (0.05ms, never execs untrusted tool code on host) while worker boots in parallel.
            tools_dir = self.home / "tools"
            names: list[str] = []
            try:
                if tools_dir.is_dir():
                    with os.scandir(tools_dir) as it:
                        names = [
                            e.name[:-3]
                            for e in it
                            if e.name.endswith(".py") and not e.name.startswith(".") and e.is_file(follow_symlinks=False)
                        ]
            except OSError:
                names = []
            self.made = dict.fromkeys(names)
            if not names:
                self._listing_cache = ""

            def _boot():
                try:
                    self._start(preserve_empty_cache=not names)
                except BaseException as e:
                    with self._lifecycle_lock:
                        closed = self._closed
                    if not closed:
                        self._start_error = e
                finally:
                    self._ready_ev.set()

            self._boot_thread = threading.Thread(target=_boot, name="waza-worker-boot", daemon=True)
            self._boot_thread.start()
        else:
            try:
                self._start()
                self._ready_ev.set()
            except BaseException:
                self._ready_ev.set()
                self.close()
                raise

    def _ensure_ready(self):
        if not self._ready_ev.is_set():
            self._ready_ev.wait()
        if self._closed:
            raise Died("The Python worker has been closed.")
        if self._start_error is not None:
            raise self._start_error

    # --- the worker's lifecycle ---

    def _start(self, *, preserve_empty_cache: bool = False):
        import subprocess
        import tempfile
        from ._session import BUILTIN

        with self._lifecycle_lock:
            if self._closed:
                return
        argv = [self.python, "-m", "waza.worker"]
        env = dict(os.environ)
        if self.policy is not None:
            argv, env = self.policy.wrap(argv, self.tmp), self.policy.environment(self.tmp)
        if self.python != sys.executable:  # put waza itself, and nothing else from waza's environment, on its path
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [self._shim(), env.get("PYTHONPATH")]))
        with self._lifecycle_lock:
            if self._closed:
                return
            errlog = tempfile.TemporaryFile()
            def _do_spawn():
                return subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog, env=env, start_new_session=True
                )

            try:
                if sys.platform == "linux" and self.policy is not None and threading.current_thread() is not threading.main_thread():
                    proc = _spawn_on_persistent_thread(_do_spawn)
                else:
                    proc = _do_spawn()
            except BaseException:
                errlog.close()
                raise
            self.errlog = errlog
            self.proc = proc
            self.buf = bytearray()
            self._scan = 0
            if not preserve_empty_cache:
                self._listing_cache = None
        try:
            native = [n for n, f in self.host.items() if BUILTIN.get(n) is f]  # waza's own tools run inside, sandboxed
            native_set = set(native)
            self._remote = {n: f for n, f in self.host.items() if n not in native_set}
            remote = {n: f.__doc__ or "" for n, f in self._remote.items()}
            init_limit = min(self.timeout, 30) if self.timeout else 30
            init_res = self._ask("init", limit=init_limit, home=str(self.home), native=native, remote=remote, timeout=self.timeout)
            self.made = dict.fromkeys(init_res["made"])
            with self._lifecycle_lock:
                self._listing_cache = init_res.get("listing")
            if self.transcript:
                self._ask("archive", limit=init_limit, items=self.transcript)
        except BaseException:
            self._kill()
            raise

    def _shim(self):
        """A directory holding only a link to this waza package, for another interpreter's path. One per
        installation, made atomically, so sessions starting at once or other waza installs can't collide."""
        import hashlib
        from pathlib import Path

        target = Path(__file__).resolve().parent
        shim = self.home / ".import" / hashlib.sha256(str(target).encode()).hexdigest()[:16]
        link = shim / "waza"
        if not (link.is_symlink() and link.resolve() == target):
            shim.mkdir(parents=True, exist_ok=True)
            tmp = shim / f".waza.{os.getpid()}.{time.monotonic_ns()}"
            tmp.symlink_to(target, target_is_directory=True)
            os.replace(tmp, link)
        return str(shim)

    def _restart(self, why):
        with self._restart_lock:
            self._cancel_remote()
            self._kill()
            self._start()
        return f"{why}\nwaza started a new Python process: variables are gone; made tools are loaded again."

    def _kill(self):
        with self._lifecycle_lock:
            proc, self.proc = self.proc, None
            errlog, self.errlog = self.errlog, None
        if proc is not None:
            if proc.poll() is None:
                try:
                    if os.name != "nt":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
            for f in (proc.stdin, proc.stdout):
                if f:
                    try:
                        f.close()
                    except OSError:
                        pass
        if errlog is not None:
            try:
                errlog.close()
            except OSError:
                pass

    def _cancel_remote(self):
        for fn in list(self._remote.values()):
            cancel = getattr(fn, "_cancel_all", None)
            if callable(cancel):
                with contextlib.suppress(Exception):
                    cancel()

    def close(self):
        with self._lifecycle_lock:
            self._closed = True
        self._cancel_remote()
        # Kill any already-spawned worker first so a blocked _boot() init returns immediately.
        self._kill()
        bt = self._boot_thread
        if bt is not None and bt.is_alive() and bt is not threading.current_thread():
            bt.join(timeout=2.0)
        self._kill()
        if self._tool_pool is not None:
            self._tool_pool.shutdown(wait=False, cancel_futures=True)
            self._tool_pool = None
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- messages ---

    def _pipes(self):
        """The running worker's process, and the pipes to and from it."""
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise Died("The Python worker isn't running.")
        return proc, proc.stdin, proc.stdout

    def _send(self, msg, expected_proc=None):
        raw = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        try:
            with self._send_lock:
                proc = self.proc
                if expected_proc is not None and proc is not expected_proc:
                    return
                if proc is None or proc.stdin is None:
                    raise Died("The Python worker isn't running.")
                proc.stdin.write(raw)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            if expected_proc is not None and self.proc is not expected_proc:
                return
            raise Died(self._death(expected_proc)) from None

    def _recv(self, deadline=None):
        import select

        proc, _, stdout = self._pipes()
        try:
            fd = stdout.fileno()
        except (OSError, ValueError):
            raise Died(self._death(proc)) from None
        while True:
            nl = self.buf.find(b"\n", self._scan)
            if nl != -1:
                line = bytes(self.buf[:nl])
                del self.buf[: nl + 1]
                self._scan = 0
                return json.loads(line)
            self._scan = len(self.buf)
            wait = None if deadline is None else max(0, deadline - time.monotonic())
            try:
                ready = select.select([fd], [], [], wait)[0]
            except (OSError, ValueError):
                raise Died(self._death(proc)) from None
            if not ready:
                raise Hung
            try:
                chunk = os.read(fd, 1 << 16)
            except (OSError, ValueError):
                raise Died(self._death(proc)) from None
            if not chunk:
                raise Died(self._death(proc))
            self.buf.extend(chunk)

    def _death(self, proc=None):
        import subprocess

        with self._lifecycle_lock:
            proc = proc or self.proc
            errlog = self.errlog
        if proc is None:
            return "The Python process exited."
        try:
            code = proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            code = proc.wait()
        tail = []
        if errlog is not None:
            try:
                errlog.seek(0)
                tail = errlog.read().decode(errors="replace").strip().splitlines()[-5:]
            except (OSError, ValueError):
                tail = []
        return f"The Python process exited (code {code})." + ("\n" + "\n".join(tail) if tail else "")

    def _ask(self, op, limit=None, **args):
        """Send an operation; serve concurrent host-tool calls and made-tool events until its reply comes."""
        proc = self.proc
        self._send({"op": op, **args}, expected_proc=proc)
        deadline = (time.monotonic() + limit) if limit else None
        active = 0
        active_lock = threading.Lock()

        def _dispatch(call_msg):
            nonlocal active
            with active_lock:
                active += 1
            if self._tool_pool is None:
                from concurrent.futures import ThreadPoolExecutor

                self._tool_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="waza-host-tool")

            def _run():
                nonlocal active
                try:
                    self._serve(call_msg, expected_proc=proc)
                finally:
                    with active_lock:
                        active -= 1

            self._tool_pool.submit(_run)

        while True:
            t_before = time.monotonic()
            with active_lock:
                in_flight = active
            # Pause the worker block's deadline while host tools run, polling so deadline resumes once they finish.
            try:
                msg = self._recv(t_before + 0.25 if in_flight > 0 else deadline)
            except Hung:
                if in_flight > 0:
                    if deadline is not None:
                        deadline += time.monotonic() - t_before
                    continue
                raise
            if deadline is not None and in_flight > 0:
                deadline += time.monotonic() - t_before
            if "call" in msg:
                _dispatch(msg)
            elif "made" in msg:
                self.made[msg["made"]] = None
                self.new.append(msg["made"])
                with self._lifecycle_lock:
                    self._listing_cache = None
                if self.on_make:
                    self.on_make(msg["made"])
            elif "fail" in msg:
                raise RuntimeError(f"worker: {msg['fail']}")
            else:
                return msg["reply"]

    def _serve(self, msg, expected_proc=None):
        cid = msg.get("cid")
        try:
            name = msg.get("call")
            fn = self._remote.get(name)
            if fn is None:
                raise PermissionError(f"tool {name!r} is not available via host RPC")
            value = fn(*msg["args"], **msg["kwargs"])
            reply = {"value": pack(value)}
        except Exception as e:
            try:
                reply = {"error": pack(e)}
            except Exception:
                reply = {"error": pack(RuntimeError(f"{type(e).__name__}: {e}"))}
        except KeyboardInterrupt:
            reply = {"error": pack(KeyboardInterrupt())}
            if cid is not None:
                reply["cid"] = cid
            with contextlib.suppress(Died):
                self._send(reply) if expected_proc is None else self._send(reply, expected_proc=expected_proc)
            raise
        if cid is not None:
            reply["cid"] = cid
        with contextlib.suppress(Died):
            self._send(reply) if expected_proc is None else self._send(reply, expected_proc=expected_proc)

    def _guarded(self, op, **args):
        """Run an operation that runs model code: with the time limit, Ctrl-C and restarts."""
        try:
            return self._ask(op, limit=self.timeout + GRACE if self.timeout else None, **args)
        except KeyboardInterrupt:
            self._interrupt()
            raise
        except Hung:
            raise Died(self._restart(f"The block didn't stop at the {self.timeout}s time limit, so waza ended it.")) from None
        except Died as e:
            raise Died(self._restart(str(e))) from None

    def _signal_interrupt(self):
        """Signal the worker to interrupt its active block without touching its reply pipe."""
        self._cancel_remote()
        try:
            self._send({"interrupt": True})
        except (Died, OSError):
            pass
        # On Linux bwrap (--unshare-pid --new-session), proc.pid is bwrap rather than the Python worker,
        # so rely on the in-band interrupt frame above instead of killing bwrap directly.
        if self.policy is None or sys.platform == "darwin":
            try:
                os.kill(self._pipes()[0].pid, signal.SIGINT)
            except (Died, OSError):
                pass

    def _interrupt(self):
        """Pass Ctrl-C on to the block and wait for it to wind down; restart the worker if it won't."""
        self._signal_interrupt()
        try:
            self._recv_reply(time.monotonic() + 5)
        except KeyboardInterrupt:
            self._restart("interrupted")
            raise
        except (Hung, Died, OSError):
            self._restart("interrupted")

    def _recv_reply(self, deadline):
        while True:
            msg = self._recv(deadline)
            if "call" in msg:
                reply: dict[str, Any] = {"error": pack(KeyboardInterrupt())}
                if msg.get("cid") is not None:
                    reply["cid"] = msg["cid"]
                self._send(reply)
            elif "reply" in msg or "fail" in msg:
                return

    def _meta_ask(self, op, limit=30, **args):
        """Bounded RPC for non-block metadata operations, restarting cleanly if the worker died or hung."""
        self._ensure_ready()
        try:
            return self._ask(op, limit=limit, **args)
        except KeyboardInterrupt:
            self._interrupt()
            raise
        except Hung:
            raise Died(self._restart(f"Worker operation {op!r} timed out after {limit}s.")) from None
        except Died as e:
            raise Died(self._restart(str(e))) from None

    # --- the Session interface ---

    def run(self, code):
        """Run a block. Returns (output, submitted, value)."""
        try:
            self._ensure_ready()
            with self._lifecycle_lock:
                self._listing_cache = None
            r = self._guarded("run", code=code)
        except Died as e:
            self.error = e
            return str(e), False, None
        self.error = r["error"] or None
        out = r["out"]
        if self.policy is not None:
            from .sandbox import BLOCKED

            if BLOCKED.search(out):
                out += f"\n[waza: the sandbox may have blocked this. {self.policy.describe()}]"
        return out, r["submitted"], r["value"]

    def call_tool(self, name, args):
        try:
            self._ensure_ready()
            with self._lifecycle_lock:
                self._listing_cache = None
            r = self._guarded("call_tool", name=name, args=args)
        except Died as e:
            return str(e), True
        return r["out"], r["failed"]

    def tools_text(self):
        from .toolbox import describe

        lines = [f"- {describe(n, f)}" for n, f in self.host.items()]
        made = self.listing()
        return "\n".join(lines + ([made] if made else [])) or "(none yet)"

    def listing(self):
        with self._lifecycle_lock:
            cached = self._listing_cache
            self._listing_cache = None
        if cached is not None:
            return cached
        self._ensure_ready()
        with self._lifecycle_lock:
            cached = self._listing_cache
            self._listing_cache = None
        if cached is not None:
            return cached
        return self._meta_ask("listing")

    def inventory(self):
        return self._meta_ask("inventory")

    def archive(self, items):
        self.transcript.extend(items)
        self._meta_ask("archive", items=items)

    def end_task(self):
        if not self._ready_ev.is_set():
            return [], []
        with self._lifecycle_lock:
            self._listing_cache = None
        used, retired = self._meta_ask("end_task")
        for name in retired:
            self.made.pop(name, None)
        return used, retired

    def tool_schemas(self):
        return self._meta_ask("schemas")

    def check_all(self):
        lim = (self.timeout + GRACE) if self.timeout else 120
        return self._meta_ask("check_all", limit=lim)

    def snapshot(self):
        return self._meta_ask("snapshot")

    def restore(self, blob):
        return self._meta_ask("restore", blob=blob)


if __name__ == "__main__":
    main()
