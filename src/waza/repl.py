"""A persistent Python namespace with native top-level await, thread-safe capture, and concurrent/background jobs."""

from __future__ import annotations

import ast
from collections import deque
import contextlib
import contextvars
import io
import linecache
import os
import signal
import sys
import threading
import time
import traceback
import types
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncio
    from concurrent.futures import Future, ThreadPoolExecutor

_WAZA_PKG = os.path.dirname(os.path.realpath(__file__)) + os.sep
_LAST_EXPR_VAR = "__waza_last_expr__"
_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_SINK: contextvars.ContextVar["_LockedBuffer | None"] = contextvars.ContextVar("_waza_repl_sink", default=None)


class Submit(BaseException):
    """Raised by submit(value). A BaseException, so `except Exception` in model code can't swallow it."""

    def __init__(self, value):
        self.value = value


class Timeout(BaseException):
    pass


class Text(str):
    """A string that echoes as itself, not as a quoted repr."""

    __repr__ = str.__str__


def clip(text, limit):
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    half = limit // 2
    return f"{text[:half]}\n… [{len(text) - limit} chars clipped] …\n{text[-half:]}"


def register(filename, code):
    """Let tracebacks show source lines for code that never lived in a file."""
    linecache.cache[filename] = (len(code), None, code.splitlines(True), filename)


class _LockedBuffer(io.TextIOBase):
    """Thread-safe in-memory text sink for concurrent print() output."""

    def __init__(self, cap=2_000_000):
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self._size = 0
        self._cap = cap

    def write(self, s):
        if not s:
            return 0
        text = str(s)
        with self._lock:
            if self._size < self._cap:
                rem = self._cap - self._size
                part = text if len(text) <= rem else text[:rem]
                self._chunks.append(part)
                self._size += len(part)
        return len(text)

    def flush(self):
        return None

    def getvalue(self):
        with self._lock:
            return "".join(self._chunks)


class _ContextStream:
    """Routes stdout/stderr writes to the active context's _LockedBuffer (isolating bg() jobs from active blocks)."""

    def __init__(self, fallback):
        self._fallback = fallback
        self.encoding = getattr(fallback, "encoding", "utf-8")

    def write(self, s):
        sink = _SINK.get()
        target = sink if sink is not None else self._fallback
        return target.write(s)

    def flush(self):
        sink = _SINK.get()
        target = sink if sink is not None else self._fallback
        return target.flush()

    def isatty(self):
        sink = _SINK.get()
        return False if sink is not None else self._fallback.isatty()

    def __getattr__(self, name):
        return getattr(self._fallback, name)


def _has_top_level_async(tree: ast.Module) -> bool:
    """Return True if tree contains await / async for / async with at top level (outside nested def/class bodies)."""

    class _Scan(ast.NodeVisitor):
        found = False

        def _visit_args_outer(self, args: ast.arguments):
            for node in (*args.defaults, *(d for d in args.kw_defaults if d is not None)):
                self.visit(node)
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                if arg is not None and arg.annotation is not None:
                    self.visit(arg.annotation)

        def visit_FunctionDef(self, node):
            for dec in node.decorator_list:
                self.visit(dec)
            self._visit_args_outer(node.args)
            if node.returns is not None:
                self.visit(node.returns)

        def visit_AsyncFunctionDef(self, node):
            for dec in node.decorator_list:
                self.visit(dec)
            self._visit_args_outer(node.args)
            if node.returns is not None:
                self.visit(node.returns)

        def visit_ClassDef(self, node):
            for dec in node.decorator_list:
                self.visit(dec)
            for base in node.bases:
                self.visit(base)
            for kw in node.keywords:
                self.visit(kw.value)

        def visit_Lambda(self, node):
            self._visit_args_outer(node.args)

        def visit_Await(self, node):
            self.found = True

        def visit_AsyncFor(self, node):
            self.found = True

        def visit_AsyncWith(self, node):
            self.found = True

        def visit_comprehension(self, node):
            if node.is_async:
                self.found = True
            self.generic_visit(node)

    sc = _Scan()
    for stmt in tree.body:
        sc.visit(stmt)
        if sc.found:
            return True
    return False


class Job:
    """Handle to a persistent background job started with bg()."""

    def __init__(self, job_id: int, name: str, future: Future, buffer: _LockedBuffer):
        self.id = job_id
        self.name = name
        self._future = future
        self._buf = buffer
        self.started_at = time.monotonic()
        self.finished_at: float | None = None

        def _mark_done(_f):
            self.finished_at = time.monotonic()

        future.add_done_callback(_mark_done)

    @property
    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def done(self) -> bool:
        return self._future.done()

    @property
    def status(self) -> str:
        if not self._future.done():
            return "running"
        if self._future.cancelled():
            return "cancelled"
        return "error" if self._future.exception() is not None else "done"

    @property
    def output(self) -> str:
        return self._buf.getvalue().strip()

    def result(self, timeout=None):
        return self._future.result(timeout=timeout)

    def cancel(self) -> bool:
        return self._future.cancel()

    def __await__(self):
        import asyncio

        return asyncio.wrap_future(self._future).__await__()

    def __repr__(self) -> str:
        return f"<Job #{self.id} {self.name!r} [{self.status} {self.elapsed:.1f}s]>"


class Repl:
    def __init__(self, ns=None, timeout=300, limit=10_000):
        self.ns = {} if ns is None else ns
        self.ns.setdefault("__name__", "__waza__")
        self.ns["submit"] = self._submit
        self.ns["parallel"] = self.parallel
        self.ns["bg"] = self.bg
        self.ns["jobs"] = self.jobs
        self.ns["wait"] = self.wait
        self.ns["cancel_job"] = self.cancel_job
        self.ns["read_output"] = self.read_output
        self.sources = {}  # name -> source of the latest top-level def
        self.timeout, self.limit = timeout, limit
        self.error = None  # the exception the last block raised, if any
        self.blocks = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._jobs: dict[int, Job] = {}
        self._job_seq = 0
        self._clipped: dict[int, str] = {}
        self._clipped_seq = 0
        self._clipped_total_chars = 0
        self._last_clipped_id: int | None = None
        self._lock = threading.Lock()
        self._bg_streams_wanted = False
        self._orig_streams: tuple[Any, Any] | None = None
        self._installed_streams: tuple[_ContextStream | None, _ContextStream | None] | None = None
        self._cached_out: tuple[Any, _ContextStream] | None = None
        self._cached_err: tuple[Any, _ContextStream] | None = None
        self._linecache_keys: deque[tuple[str, Any]] = deque(maxlen=256)

    def _format_clipped(self, text: str, oid: int, stored: str) -> str:
        head = max(1, self.limit // 2)
        tail = self.limit - head
        total_lines = stored.count("\n") + 1
        trunc = "+" if len(text) > len(stored) else ""
        note = f"\n… [{len(text) - self.limit} chars clipped; output #{oid} ({total_lines}{trunc}L) — read_output({oid})] …\n"
        return text[:head] + note + (text[-tail:] if tail else "")

    def save_clipped(self, text: str) -> str:
        """Return text clipped to self.limit, retaining the full unclipped output in a bounded ring buffer."""
        if not self.limit or self.limit <= 0 or len(text) <= self.limit:
            return text
        stored = text[:2_000_000]
        with self._lock:
            self._clipped_seq += 1
            oid = self._clipped_seq
            self._clipped[oid] = stored
            self._clipped_total_chars += len(stored)
            while len(self._clipped) > 16 or (len(self._clipped) > 1 and self._clipped_total_chars > 8_000_000):
                oldest_id = next(iter(self._clipped))
                removed = self._clipped.pop(oldest_id)
                self._clipped_total_chars = max(0, self._clipped_total_chars - len(removed))
            self._last_clipped_id = oid
        return self._format_clipped(text, oid, stored)

    def combine_captured(self, captured: str, out: str) -> str:
        """Merge raw fd-captured output with the last block's Python output without double-clipping."""
        with self._lock:
            oid = self._last_clipped_id
            prev_raw = self._clipped.get(oid) if oid is not None else None
        if oid is not None and prev_raw is not None:
            merged = f"{captured}\n{prev_raw}"
            stored = merged[:2_000_000]
            with self._lock:
                old_len = len(self._clipped.get(oid, ""))
                self._clipped[oid] = stored
                self._clipped_total_chars = max(0, self._clipped_total_chars - old_len) + len(stored)
                while len(self._clipped) > 16 or (len(self._clipped) > 1 and self._clipped_total_chars > 8_000_000):
                    oldest_id = next(iter(self._clipped))
                    if oldest_id == oid:
                        break
                    removed = self._clipped.pop(oldest_id)
                    self._clipped_total_chars = max(0, self._clipped_total_chars - len(removed))
            if not self.limit or self.limit <= 0 or len(merged) <= self.limit:
                return merged
            return self._format_clipped(merged, oid, stored)
        return self.save_clipped(captured if out == "(no output)" else f"{captured}\n{out}")

    def read_output(self, id=None, start=1, lines=200, grep=None) -> Text:
        """Inspect or regex-search a retained clipped block output by ID (default: latest) without re-running commands."""
        import re

        with self._lock:
            if not self._clipped:
                return Text("(no clipped outputs retained)")
            oid = max(self._clipped) if id is None else int(id)
            raw = self._clipped.get(oid)
            avail = sorted(self._clipped)
        if raw is None:
            raise KeyError(f"no retained output #{oid} (available: {avail})")
        all_lines = raw.splitlines()
        total = len(all_lines)
        if grep:
            try:
                pat = re.compile(str(grep), re.IGNORECASE)
            except re.error:
                pat = re.compile(re.escape(str(grep)), re.IGNORECASE)
            hits: list[str] = []
            extra = 0
            cap = max(1, int(lines))
            for idx, ln in enumerate(all_lines, 1):
                if pat.search(ln):
                    if len(hits) < cap:
                        hits.append(f"{idx}: {ln}")
                    else:
                        extra += 1
            if not hits:
                return Text(f"(output #{oid}: no lines matching {grep!r} across {total} lines)")
            tail = f"\n… (+{extra} more matches in output #{oid})" if extra else ""
            return Text("\n".join(hits) + tail)
        st = max(1, int(start))
        want = max(0, int(lines))
        shown = all_lines[st - 1 : st - 1 + want]
        width = len(str(st + len(shown)))
        body = "\n".join(f"{n:>{width}}  {ln}" for n, ln in enumerate(shown, st))
        more = total - (st - 1 + len(shown))
        suffix = f"\n[{more} more lines; read_output({oid}, {st + len(shown)}) for the next ones]" if more > 0 else ""
        return Text(body + suffix)

    def _register_block(self, filename: str, code: str) -> None:
        if len(self._linecache_keys) == self._linecache_keys.maxlen:
            old_key, old_entry = self._linecache_keys.popleft()
            if linecache.cache.get(old_key) is old_entry:
                linecache.cache.pop(old_key, None)
        register(filename, code)
        self._linecache_keys.append((filename, linecache.cache.get(filename)))

    def _install_context_streams(self):
        with self._lock:
            if self._orig_streams is not None:
                return
            if not isinstance(sys.stdout, _ContextStream) or not isinstance(sys.stderr, _ContextStream):
                self._orig_streams = (sys.stdout, sys.stderr)
                out_cs: _ContextStream | None = None
                err_cs: _ContextStream | None = None
                if not isinstance(sys.stdout, _ContextStream):
                    out_cs = _ContextStream(sys.stdout)
                    sys.stdout = out_cs
                if not isinstance(sys.stderr, _ContextStream):
                    err_cs = _ContextStream(sys.stderr)
                    sys.stderr = err_cs
                self._installed_streams = (out_cs, err_cs)

    @staticmethod
    def _submit(value=None):
        """End the task and hand back value."""
        raise Submit(value)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        import asyncio

        with self._lock:
            if self._loop is None or self._loop.is_closed():
                self._loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
            return self._loop

    def _ensure_pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                from concurrent.futures import ThreadPoolExecutor

                workers = min(32, max(8, (os.cpu_count() or 4) * 4))
                self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="waza-repl")
            return self._pool

    def _ensure_bg_loop(self) -> asyncio.AbstractEventLoop:
        import asyncio

        with self._lock:
            if self._bg_loop is not None and not self._bg_loop.is_closed():
                return self._bg_loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _runner():
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            t = threading.Thread(target=_runner, name="waza-repl-async", daemon=True)
            t.start()
            ready.wait(timeout=2.0)
            self._bg_loop = loop
            self._bg_thread = t
            return loop

    def _run_coro(self, coro):
        """Run a coroutine on the persistent main-thread loop, or safely off-thread when called from an active loop or worker thread."""
        import asyncio

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        on_main = threading.current_thread() is threading.main_thread()
        if running is not None or not on_main:
            bg_loop = self._ensure_bg_loop()
            if running is bg_loop:
                # Already on _bg_loop's thread (e.g. bg(async_fn) calling parallel(async_fn2)):
                # run on an isolated short-lived thread + event loop instead of deadlocking _bg_loop on itself.
                box: list[Any] = []
                err_box: list[BaseException] = []
                ctx = contextvars.copy_context()

                def _nested():
                    try:
                        box.append(ctx.run(asyncio.run, coro))
                    except BaseException as exc:
                        err_box.append(exc)

                t = threading.Thread(target=_nested, name="waza-repl-nested-async", daemon=True)
                t.start()
                t.join()
                if err_box:
                    raise err_box[0]
                return box[0] if box else None
            fut = asyncio.run_coroutine_threadsafe(coro, bg_loop)
            try:
                return fut.result()
            except BaseException:
                fut.cancel()
                raise
        loop = self._ensure_loop()
        task = loop.create_task(coro)
        try:
            return loop.run_until_complete(task)
        except BaseException:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
            raise

    # --- Concurrency primitives exposed in the namespace ---

    def parallel(self, fn_or_tasks, items=None, *, max_workers=None, timeout=None, return_exceptions=False):
        """Run sync functions, async coroutines, or mixed callables concurrently in input order.

        Forms:
            parallel(fn, items)       — map sync/async `fn` over `items` concurrently
            parallel([task1, task2])  — run heterogeneous callables, coroutines, or Jobs concurrently
        """
        import inspect

        if items is not None:
            seq = list(items)
            if not seq:
                return []
            if inspect.iscoroutinefunction(fn_or_tasks):
                import asyncio

                limit = max(1, int(max_workers or 64))

                async def _run_async_map():
                    sem = asyncio.Semaphore(limit)

                    async def _one(x):
                        async with sem:
                            return await fn_or_tasks(x)

                    tlist = [asyncio.create_task(_one(x)) for x in seq]
                    try:
                        coro = asyncio.gather(*tlist, return_exceptions=return_exceptions)
                        return await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
                    except BaseException:
                        for t in tlist:
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(*tlist, return_exceptions=True)
                        raise

                return self._run_coro(_run_async_map())

            return self._run_sync_parallel(
                [(fn_or_tasks, (x,)) for x in seq],
                max_workers=max_workers,
                timeout=timeout,
                return_exceptions=return_exceptions,
            )

        tasks = list(fn_or_tasks)
        if not tasks:
            return []
        has_async = any(inspect.iscoroutine(t) or inspect.isawaitable(t) or inspect.iscoroutinefunction(t) for t in tasks)
        if has_async:
            import asyncio

            pool = self._ensure_pool()
            limit = max(1, int(max_workers or 64))

            async def _run_mixed():
                loop = asyncio.get_running_loop()
                sem = asyncio.Semaphore(limit)

                async def _one(t):
                    async with sem:
                        if isinstance(t, Job):
                            return await t
                        if inspect.iscoroutine(t) or inspect.isawaitable(t):
                            return await t
                        if inspect.iscoroutinefunction(t):
                            return await t()
                        if callable(t):
                            ctx = contextvars.copy_context()
                            return await loop.run_in_executor(pool, ctx.run, t)
                        return t

                tlist = [asyncio.create_task(_one(t)) for t in tasks]
                try:
                    coro = asyncio.gather(*tlist, return_exceptions=return_exceptions)
                    return await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
                except BaseException:
                    for t in tlist:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*tlist, return_exceptions=True)
                    raise

            return self._run_coro(_run_mixed())

        return self._run_sync_parallel(
            [(t, ()) if callable(t) else (None, (t,)) for t in tasks],
            max_workers=max_workers,
            timeout=timeout,
            return_exceptions=return_exceptions,
        )

    def _run_sync_parallel(self, specs, *, max_workers=None, timeout=None, return_exceptions=False):
        """Submit sync callables lazily (at most max_workers in flight) with cancellation on error/timeout."""
        from concurrent.futures import FIRST_COMPLETED, wait as cf_wait

        pool = self._ensure_pool()
        ctx = contextvars.copy_context()
        cancelled = threading.Event()
        n = len(specs)
        results: list[Any] = [None] * n
        limit = max(1, int(max_workers)) if max_workers is not None else n
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        def _invoke(fn, args):
            if cancelled.is_set():
                return None
            return fn(*args)

        pending: dict[Future, int] = {}
        next_idx = 0

        def _fill():
            nonlocal next_idx
            while next_idx < n and len(pending) < limit and not cancelled.is_set():
                fn, args = specs[next_idx]
                i = next_idx
                next_idx += 1
                if fn is None:
                    results[i] = args[0]
                    continue
                fut = pool.submit(ctx.copy().run, _invoke, fn, args)
                pending[fut] = i

        try:
            _fill()
            while pending:
                rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                if rem is not None and rem <= 0.0:
                    raise TimeoutError
                done, _ = cf_wait(pending.keys(), timeout=rem, return_when=FIRST_COMPLETED)
                if not done:
                    raise TimeoutError
                for fut in done:
                    idx = pending.pop(fut)
                    try:
                        val = fut.result()
                    except Exception as e:
                        if return_exceptions:
                            val = e
                        else:
                            cancelled.set()
                            for other in pending:
                                other.cancel()
                            raise
                    results[idx] = val
                _fill()
        except BaseException:
            cancelled.set()
            for fut in pending:
                fut.cancel()
            raise
        return results

    @staticmethod
    def _resolved_future(value):
        from concurrent.futures import Future

        f: Future = Future()
        f.set_result(value)
        return f

    @staticmethod
    def _collect_futures(futs: list[Future], timeout=None, return_exceptions=False, cancel_on_error=True):
        from concurrent.futures import as_completed

        deadline = (time.monotonic() + timeout) if timeout is not None else None
        results: list[Any] = [None] * len(futs)
        idx_map: dict[Future, list[int]] = {}
        unique_futs: list[Future] = []
        for i, f in enumerate(futs):
            if f not in idx_map:
                idx_map[f] = [i]
                unique_futs.append(f)
            else:
                idx_map[f].append(i)
        try:
            rem = max(0.0, deadline - time.monotonic()) if deadline is not None else None
            for done in as_completed(unique_futs, timeout=rem):
                try:
                    val = done.result()
                except Exception as e:
                    if return_exceptions:
                        val = e
                    else:
                        if cancel_on_error:
                            for f in unique_futs:
                                f.cancel()
                        raise
                for i in idx_map[done]:
                    results[i] = val
        except BaseException:
            if cancel_on_error:
                for f in unique_futs:
                    f.cancel()
            raise
        return results

    def bg(self, fn_or_coro, *args, name=None, **kwargs) -> Job:
        """Start a persistent background job (sync callable or async coroutine) that keeps running between blocks."""
        import inspect

        self._bg_streams_wanted = True
        self._install_context_streams()
        buf = _LockedBuffer()
        label = name or getattr(fn_or_coro, "__name__", None) or type(fn_or_coro).__name__
        if inspect.iscoroutine(fn_or_coro):
            import asyncio

            coro = fn_or_coro

            async def _wrap_coro():
                tok = _SINK.set(buf)
                try:
                    return await coro
                finally:
                    _SINK.reset(tok)

            fut = asyncio.run_coroutine_threadsafe(_wrap_coro(), self._ensure_bg_loop())
        elif inspect.iscoroutinefunction(fn_or_coro):
            import asyncio

            async def _wrap_fn():
                tok = _SINK.set(buf)
                try:
                    return await fn_or_coro(*args, **kwargs)
                finally:
                    _SINK.reset(tok)

            fut = asyncio.run_coroutine_threadsafe(_wrap_fn(), self._ensure_bg_loop())
        elif callable(fn_or_coro):
            pool = self._ensure_pool()

            def _run_sync():
                tok = _SINK.set(buf)
                try:
                    return fn_or_coro(*args, **kwargs)
                finally:
                    _SINK.reset(tok)

            fut = pool.submit(_run_sync)
        else:
            raise TypeError("bg() takes a callable or coroutine")

        with self._lock:
            self._job_seq += 1
            jid = self._job_seq
            job = Job(jid, str(label), fut, buf)
            self._jobs[jid] = job
            if len(self._jobs) > 64:
                done_ids = [k for k, j in self._jobs.items() if j.done()]
                for old_id in done_ids[:-32]:
                    self._jobs.pop(old_id, None)
        return job

    def jobs(self) -> Text:
        """List all background jobs with status, elapsed time, and brief result/error preview."""
        with self._lock:
            items = list(self._jobs.values())
        if not items:
            return Text("(no background jobs)")
        rows = []
        for j in items:
            extra = ""
            if j.status == "done":
                try:
                    r = j.result(timeout=0)
                    extra = f" -> {repr(r)[:64]}" if r is not None else ""
                except Exception:
                    pass
            elif j.status == "error":
                exc = j._future.exception()
                extra = f" -> {type(exc).__name__}: {exc}"[:72] if exc else ""
            rows.append(f"#{j.id:<2}  {j.status:<9}  {j.elapsed:5.1f}s  {j.name}{extra}")
        return Text("\n".join(rows))

    def wait(self, target=None, timeout=None):
        """Wait for one Job, a list of Jobs, a job ID, or all running jobs when target is None."""
        if target is None:
            with self._lock:
                running = [j for j in self._jobs.values() if not j.done()]
            if not running:
                return {}
            vals = self._collect_futures(
                [j._future for j in running], timeout=timeout, return_exceptions=True, cancel_on_error=False
            )
            return {j.id: v for j, v in zip(running, vals, strict=True)}
        if isinstance(target, int):
            with self._lock:
                job = self._jobs.get(target)
            if job is None:
                raise KeyError(f"no background job #{target}")
            return job.result(timeout=timeout)
        if isinstance(target, Job):
            return target.result(timeout=timeout)
        seq = list(target)
        resolved = []
        for item in seq:
            if isinstance(item, int):
                with self._lock:
                    job = self._jobs.get(item)
                if job is None:
                    raise KeyError(f"no background job #{item}")
                resolved.append(job)
            elif isinstance(item, Job):
                resolved.append(item)
            else:
                raise TypeError(f"wait() expected Job or job ID, got {type(item).__name__}")
        return self._collect_futures([j._future for j in resolved], timeout=timeout, cancel_on_error=False)

    def cancel_job(self, target=None):
        """Cancel a Job, job ID, or all running jobs when target is None. Returns cancelled job IDs."""
        with self._lock:
            if target is None:
                targets = [j for j in self._jobs.values() if not j.done()]
            elif isinstance(target, int):
                j = self._jobs.get(target)
                targets = [j] if j is not None else []
            elif isinstance(target, Job):
                targets = [target]
            else:
                raise TypeError(f"cancel_job() expected Job or job ID, got {type(target).__name__}")
        return [j.id for j in targets if j.cancel()]

    def close(self):
        """Cancel running background jobs and shut down thread pools and event loops."""
        with self._lock:
            jobs = list(self._jobs.values())
            pool = self._pool
            bg_loop = self._bg_loop
            bg_thread = self._bg_thread
            loop = self._loop
            orig_streams = self._orig_streams
            installed_streams = self._installed_streams
            lc_keys = list(self._linecache_keys)
            self._linecache_keys.clear()
            self._pool = None
            self._bg_loop = None
            self._bg_thread = None
            self._loop = None
            self._bg_streams_wanted = False
            self._orig_streams = None
            self._installed_streams = None
        if orig_streams is not None:
            out_cs, err_cs = installed_streams if installed_streams is not None else (None, None)
            if out_cs is not None and sys.stdout is out_cs:
                sys.stdout = orig_streams[0]
            if err_cs is not None and sys.stderr is err_cs:
                sys.stderr = orig_streams[1]
        for j in jobs:
            j.cancel()
        if bg_loop is not None and not bg_loop.is_closed():
            import asyncio

            async def _drain_bg():
                cur = asyncio.current_task()
                pending = [t for t in asyncio.all_tasks() if t is not cur and not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(_drain_bg(), bg_loop).result(timeout=1.0)
            with contextlib.suppress(RuntimeError):
                bg_loop.call_soon_threadsafe(bg_loop.stop)
            if bg_thread is not None and bg_thread.is_alive():
                bg_thread.join(timeout=1.0)
            with contextlib.suppress(RuntimeError):
                bg_loop.close()
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        if loop is not None and not loop.is_closed():
            import asyncio

            with contextlib.suppress(RuntimeError):
                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                for t in pending:
                    t.cancel()
                if pending and not loop.is_running():
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()
        for k, entry in lc_keys:
            if linecache.cache.get(k) is entry:
                linecache.cache.pop(k, None)

    # --- Block execution ---

    def run(self, code, filename=None):
        """Run one block (sync or top-level async) and return captured output plus the last expression's value.

        Raises Submit when the block calls submit().
        """
        self.blocks += 1
        self.error = None
        self._last_clipped_id = None
        filename = filename or f"<block {self.blocks}>"
        out = _LockedBuffer()
        trailer: list[str] = []  # final expr / Timeout / traceback appended outside the print buffer cap
        prev_defs = None
        prev_sources = None
        registered = False
        try:
            tree = ast.parse(code, filename)
            has_defs = any(isinstance(n, _DEF_NODES) for n in tree.body)
            if has_defs:
                self._register_block(filename, code)
                registered = True
                prev_sources = dict(self.sources)
                prev_defs = {n.name: self.ns.get(n.name) for n in tree.body if isinstance(n, _DEF_NODES)}
                self._remember(code, tree)
            is_async = ("await" in code or "async" in code) and _has_top_level_async(tree)
            orig_out, orig_err = sys.stdout, sys.stderr
            swapped_out = not isinstance(orig_out, _ContextStream)
            swapped_err = not isinstance(orig_err, _ContextStream)
            if swapped_out:
                c_out = self._cached_out
                if c_out is None or c_out[0] is not orig_out:
                    c_out = (orig_out, _ContextStream(orig_out))
                    self._cached_out = c_out
                sys.stdout = c_out[1]
            if swapped_err:
                c_err = self._cached_err
                if c_err is None or c_err[0] is not orig_err:
                    c_err = (orig_err, _ContextStream(orig_err))
                    self._cached_err = c_err
                sys.stderr = c_err[1]
            tok = _SINK.set(out)
            try:
                with self._deadline():
                    if is_async:
                        has_last = bool(tree.body and isinstance(tree.body[-1], ast.Expr))
                        if has_last:
                            last_expr = tree.body[-1]
                            assert isinstance(last_expr, ast.Expr)
                            assign = ast.Assign(
                                targets=[ast.Name(id=_LAST_EXPR_VAR, ctx=ast.Store())],
                                value=last_expr.value,
                            )
                            ast.copy_location(assign, last_expr)
                            ast.fix_missing_locations(assign)
                            tree.body[-1] = assign
                        code_obj = compile(tree, filename, "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                        coro = eval(code_obj, self.ns)
                        if isinstance(coro, types.CoroutineType):
                            self._run_coro(coro)
                        if has_last:
                            value = self.ns.pop(_LAST_EXPR_VAR, None)
                            if value is not None:
                                trailer.append(repr(value))
                    else:
                        last = None
                        if tree.body and isinstance(tree.body[-1], ast.Expr):
                            last = ast.Expression(tree.body.pop().value)
                        if tree.body:
                            exec(compile(tree, filename, "exec"), self.ns)
                        if last is not None:
                            value = eval(compile(last, filename, "eval"), self.ns)
                            if value is not None:
                                trailer.append(repr(value))
            finally:
                _SINK.reset(tok)
                if self._bg_streams_wanted:
                    with self._lock:
                        if self._orig_streams is None and (swapped_out or swapped_err):
                            self._orig_streams = (orig_out, orig_err)
                            self._installed_streams = (
                                sys.stdout if swapped_out and isinstance(sys.stdout, _ContextStream) else None,
                                sys.stderr if swapped_err and isinstance(sys.stderr, _ContextStream) else None,
                            )
                    self._install_context_streams()
                else:
                    if swapped_out:
                        sys.stdout = orig_out
                    if swapped_err:
                        sys.stderr = orig_err
                self.ns.pop(_LAST_EXPR_VAR, None)
        except Submit:
            if prev_defs is not None and prev_sources is not None:
                self._rollback_sources(prev_defs, prev_sources)
            raise
        except KeyboardInterrupt:
            if prev_defs is not None and prev_sources is not None:
                self._rollback_sources(prev_defs, prev_sources)
            raise
        except Timeout as e:
            if prev_defs is not None and prev_sources is not None:
                self._rollback_sources(prev_defs, prev_sources)
            self.error = e
            trailer.append(f"Timeout: the block ran over {self.timeout}s and was stopped.")
        except (Exception, SystemExit) as e:  # exit() in a block ends the block, not waza
            if not registered:
                self._register_block(filename, code)
            if prev_defs is not None and prev_sources is not None:
                self._rollback_sources(prev_defs, prev_sources)
            self.error = e
            frames = traceback.extract_tb(e.__traceback__)
            frames = [
                f for f in frames if f.filename.startswith("<") or not os.path.realpath(f.filename).startswith(_WAZA_PKG)
            ]
            trailer.append("".join(traceback.format_list(frames[-6:]) + traceback.format_exception_only(type(e), e)).rstrip())
        body = out.getvalue().rstrip()
        if trailer:
            tail = "\n".join(trailer)
            text = f"{body}\n{tail}" if body else tail
        else:
            text = body
        return self.save_clipped(text.strip() or "(no output)")

    def _rollback_sources(self, prev_defs, prev_sources):
        for name, old_obj in prev_defs.items():
            if self.ns.get(name) is old_obj:
                if name in prev_sources:
                    self.sources[name] = prev_sources[name]
                else:
                    self.sources.pop(name, None)

    def _remember(self, code, tree):
        defs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        if not defs:
            return
        lines = code.splitlines()
        for node in defs:
            start = min([d.lineno for d in node.decorator_list] + [node.lineno])
            self.sources[node.name] = "\n".join(lines[start - 1 : node.end_lineno])

    @contextlib.contextmanager
    def _deadline(self):
        """Raise Timeout in the block after self.timeout seconds, and every second after that until it ends, so a bare
        except can't swallow it. A deadline already running (a test run from make_tool inside a block) is kept."""
        if not (self.timeout and hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()):
            yield
            return

        def alarm(*_):
            raise Timeout()

        outer, outer_interval = signal.getitimer(signal.ITIMER_REAL)
        started = time.monotonic()
        previous = signal.signal(signal.SIGALRM, alarm)
        signal.setitimer(signal.ITIMER_REAL, min(self.timeout, outer) if outer else self.timeout, 1)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            if outer:  # give the enclosing block the rest of its time
                signal.setitimer(signal.ITIMER_REAL, max(0.001, outer - (time.monotonic() - started)), outer_interval or 1)
