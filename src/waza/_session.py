"""Lightweight Python execution Session and built-in host tools.

Kept separate from `waza.agent` so sandboxed worker subprocesses (`waza.worker`) can initialize a
Session without parsing or loading the full Agent/Goal/compaction loop (~15ms saved per worker boot).
All public symbols are re-exported by `waza.agent`.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import itertools
import os
import re
import threading
import types
from typing import Any

from .compact import inventory
from .config import find_home
from .repl import Repl, Submit, Text, clip
from .toolbox import Toolbox, describe, docstring, is_approved, schema, split

_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_SEARCH_SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".nsh", "dist", "build"}
)


def clean_output(text: str) -> str:
    """Strip ANSI escapes, fold \\r progress-bar overwrites, and compress 4+ consecutive identical lines."""
    if not text:
        return ""
    if "\x1b" in text:
        text = _ANSI_ESCAPE.sub("", text)
    has_cr = "\r" in text
    if has_cr:
        text = text.replace("\r\n", "\n")
        has_cr = "\r" in text
    if not has_cr and "\n" not in text:
        return text
    lines = text.split("\n")
    if has_cr:
        lines = [ln.rstrip("\r").rsplit("\r", 1)[-1] if "\r" in ln else ln for ln in lines]
    collapsed: list[str] = []
    append = collapsed.append
    for ln, grp in itertools.groupby(lines):
        if not ln:
            collapsed.extend(grp)
            continue
        count = sum(1 for _ in grp)
        append(ln)
        if count >= 4:
            append(f"… (repeated {count - 1} more times)")
        elif count > 1:
            collapsed.extend([ln] * (count - 1))
    return "\n".join(collapsed)


class _Block:
    """A block being run. sh() commands started for it, in its own thread or in its parallel() threads, carry it."""

    __slots__ = ("cancelled", "on_progress")

    def __init__(self, on_progress=None):
        self.cancelled = False
        self.on_progress = on_progress


_BLOCK: contextvars.ContextVar[_Block | None] = contextvars.ContextVar("waza_block", default=None)
_ACTIVE_SH_LOCK = threading.Lock()
_ACTIVE_SH_PROCS: dict[Any, _Block | None] = {}  # running sh() process -> the block it runs for (None: a bg() job)


def _kill_group(p):
    import signal

    try:
        if os.name != "nt":
            os.killpg(p.pid, signal.SIGKILL)
        else:
            p.kill()
    except OSError:
        try:
            p.kill()
        except OSError:
            pass


def cancel_sh(block):
    """Stop the interrupted block's sh() commands, also those in its parallel() threads, and keep its threads from
    starting more. Commands of bg() jobs and of other blocks go on."""
    with _ACTIVE_SH_LOCK:
        block.cancelled = True
        procs = [p for p, owner in _ACTIVE_SH_PROCS.items() if owner is block]
    for p in procs:
        if p.poll() is None:
            _kill_group(p)


def _sh_communicate_progress(p, timeout, on_progress, kill_fn, block=None):
    """Drain binary stdout/stderr via non-blocking selector while emitting throttled live progress lines.

    Never spawns threads blocked in TextIOWrapper.readline(), so detached background children inheriting
    stdout/stderr can never deadlock sh() past its timeout or pipe.close().
    """
    import codecs
    import selectors
    import subprocess
    import time

    cap_chars = 4_000_000
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    out_len = 0
    err_len = 0
    dec_out = codecs.getincrementaldecoder("utf-8")("replace")
    dec_err = codecs.getincrementaldecoder("utf-8")("replace")
    last_emit = 0.0

    def _emit_line(chunk: str):
        nonlocal last_emit
        now = time.monotonic()
        if now - last_emit < 0.2:
            return
        cleaned = _ANSI_ESCAPE.sub("", chunk).replace("\r\n", "\n")
        if "\r" in cleaned:
            cleaned = cleaned.rsplit("\r", 1)[-1]
        line = ""
        for part in reversed(cleaned.splitlines()):
            s = part.strip()
            if s:
                line = s
                break
        if line:
            last_emit = now
            try:
                on_progress(line[:120])
            except Exception:
                pass

    sel = selectors.DefaultSelector()
    streams: dict[int, tuple[str, Any]] = {}
    for kind, pipe in (("out", p.stdout), ("err", p.stderr)):
        if pipe is not None:
            fd = pipe.fileno()
            os.set_blocking(fd, False)
            sel.register(fd, selectors.EVENT_READ, kind)
            streams[fd] = (kind, pipe)

    deadline = (time.monotonic() + timeout) if timeout is not None else None
    post_exit_deadline: float | None = None
    timed_out = False
    try:
        while sel.get_map():
            if block is not None and block.cancelled:
                kill_fn()
                break
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                timed_out = True
                kill_fn()
                try:
                    p.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                break
            if p.poll() is not None:
                if post_exit_deadline is None:
                    post_exit_deadline = now + 0.15
                elif now >= post_exit_deadline:
                    break
            wait_s = 0.1
            if deadline is not None:
                wait_s = min(wait_s, max(0.0, deadline - now))
            if post_exit_deadline is not None:
                wait_s = min(wait_s, max(0.0, post_exit_deadline - now))
            try:
                events = sel.select(timeout=wait_s)
            except InterruptedError:
                continue
            for key, _ in events:
                fd = key.fd
                kind = key.data
                try:
                    raw = os.read(fd, 65536)
                except BlockingIOError:
                    continue
                except OSError:
                    raw = b""
                if not raw:
                    with contextlib.suppress(Exception):
                        sel.unregister(fd)
                    continue
                dec = dec_out if kind == "out" else dec_err
                text_part = dec.decode(raw)
                if text_part:
                    if kind == "out":
                        if out_len < cap_chars:
                            rem = cap_chars - out_len
                            piece = text_part if len(text_part) <= rem else text_part[:rem]
                            out_chunks.append(piece)
                            out_len += len(piece)
                    else:
                        if err_len < cap_chars:
                            rem = cap_chars - err_len
                            piece = text_part if len(text_part) <= rem else text_part[:rem]
                            err_chunks.append(piece)
                            err_len += len(piece)
                    if text_part.strip():
                        _emit_line(text_part)
        # Flush incremental UTF-8 decoders.
        for dec, chunks, cur_len in ((dec_out, out_chunks, out_len), (dec_err, err_chunks, err_len)):
            tail = dec.decode(b"", final=True)
            if tail and cur_len < cap_chars:
                chunks.append(tail[: cap_chars - cur_len])
        if not timed_out and p.poll() is None:
            rem_wait = max(0.0, deadline - time.monotonic()) if deadline is not None else None
            try:
                p.wait(timeout=rem_wait)
            except subprocess.TimeoutExpired:
                timed_out = True
                kill_fn()
                try:
                    p.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
    except BaseException:
        kill_fn()
        try:
            p.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        with contextlib.suppress(Exception):
            sel.close()
    return "".join(out_chunks), "".join(err_chunks), timed_out


def sh(cmd, timeout=600, raw=False):
    """Run a shell command and return its output (stdout, then stderr), with the exit code if it failed."""
    import subprocess

    block = _BLOCK.get()
    if block is not None and block.cancelled:
        raise KeyboardInterrupt  # the block this runs for was interrupted
    progress_cb = block.on_progress if block is not None else None
    use_selector = progress_cb is not None and os.name != "nt"
    p = subprocess.Popen(
        cmd,
        shell=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not use_selector,
        errors=None if use_selector else "replace",
        start_new_session=(os.name != "nt"),
    )
    def _kill():
        _kill_group(p)

    try:
        with _ACTIVE_SH_LOCK:
            _ACTIVE_SH_PROCS[p] = block
            if block is not None and block.cancelled:  # interrupted while this one started
                _kill_group(p)
        if use_selector:
            stdout, stderr, timed_out = _sh_communicate_progress(p, timeout, progress_cb, _kill, block=block)
            if timed_out:
                partial = (stdout + stderr).rstrip()
                if not raw:
                    partial = clean_output(partial)
                return Text(f"{partial}\n[stopped after {timeout}s]".lstrip())
        else:
            stdout, stderr = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill()
        try:
            stdout, stderr = p.communicate(timeout=2)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            stdout, stderr = "", ""
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        partial = (stdout + stderr).rstrip()
        if not raw:
            partial = clean_output(partial)
        return Text(f"{partial}\n[stopped after {timeout}s]".lstrip())
    except BaseException:
        _kill()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        with _ACTIVE_SH_LOCK:
            _ACTIVE_SH_PROCS.pop(p, None)
        for pipe in (p.stdout, p.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    if block is not None and block.cancelled:
        raise KeyboardInterrupt  # killed by cancel_sh: the step after it mustn't run on a half-done one
    out = (stdout + stderr).rstrip()
    if not raw:
        out = clean_output(out)
    return Text(out if p.returncode == 0 else f"{out}\n[exit {p.returncode}]")


def read(path, start=1, lines=400):
    """Lines of a text file from line start (counting from 1), numbered, at most `lines` of them."""
    start = max(1, start)
    want = max(0, lines)
    skip = start - 1
    chunk_size = 1 << 20
    shown_chunks = []
    collecting = skip == 0 and want > 0
    need = want
    total_nl = 0
    has_bytes = False
    last_byte = 0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            has_bytes = True
            last_byte = chunk[-1]
            nl_count = chunk.count(b"\n")
            total_nl += nl_count
            pos = 0
            if skip > 0:
                if nl_count < skip:
                    skip -= nl_count
                    continue
                while skip > 0:
                    pos = chunk.find(b"\n", pos) + 1
                    skip -= 1
                collecting = want > 0
            if collecting and need > 0 and pos < len(chunk):
                rem_nl = chunk.count(b"\n", pos)
                if rem_nl < need:
                    shown_chunks.append(chunk[pos:])
                    need -= rem_nl
                else:
                    end = pos
                    while need > 0:
                        end = chunk.find(b"\n", end) + 1
                        need -= 1
                    shown_chunks.append(chunk[pos:end])
                    collecting = False
    total_lines = (total_nl + (0 if last_byte == 10 else 1)) if has_bytes else 0
    if shown_chunks:
        raw = b"".join(shown_chunks)
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        text_lines = raw.decode("utf-8", errors="replace").split("\n")
        shown = [line[:-1] if line.endswith("\r") else line for line in text_lines]
    else:
        shown = []
    width = len(str(start + len(shown)))
    body = "\n".join(f"{n:>{width}}  {line}" for n, line in enumerate(shown, start))
    more = total_lines - (start - 1 + len(shown))
    return Text(body + (f"\n[{more} more lines; read({path!r}, {start + len(shown)}) for the next ones]" if more > 0 else ""))


def _closest_edit_hint(text: str, old: str) -> str:
    """Find the closest line-window match in `text` to help the model self-correct a failed edit() without re-reading."""
    import difflib

    file_lines = text.splitlines()
    old_lines = old.splitlines()
    n_file, n_old = len(file_lines), len(old_lines)
    if not file_lines or not old_lines or n_file > 15_000 or n_old > 200 or n_old > n_file:
        return ""
    file_norm = [ln.strip() for ln in file_lines]
    old_norm = [ln.strip() for ln in old_lines]
    old_joined = "\n".join(old_norm)
    if not old_joined:
        return ""
    # Pick the longest non-empty line in `old` as a fast anchor to avoid scanning every window of large files.
    anchor_idx = max(range(n_old), key=lambda i: len(old_norm[i]))
    anchor = old_norm[anchor_idx]
    candidate_starts: set[int] = set()
    if len(anchor) >= 4:
        for i, ln in enumerate(file_norm):
            if anchor in ln or (len(ln) >= 4 and ln in anchor):
                st = max(0, min(n_file - n_old, i - anchor_idx))
                candidate_starts.add(st)
    if not candidate_starts and n_file <= 1200:
        # Small file fallback: check windows whose first or anchor line has decent quick similarity.
        sm = difflib.SequenceMatcher(None, anchor, "")
        for i, ln in enumerate(file_norm):
            sm.set_seq2(ln)
            if sm.quick_ratio() >= 0.55:
                candidate_starts.add(max(0, min(n_file - n_old, i - anchor_idx)))
    if not candidate_starts:
        return ""
    best_ratio = 0.0
    best_start = -1
    for st in sorted(candidate_starts)[:64]:
        cand = "\n".join(file_norm[st : st + n_old])
        ratio = difflib.SequenceMatcher(None, old_joined, cand).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = st
    if best_ratio < 0.55 or best_start < 0:
        return ""
    show_n = min(n_old, 8)
    end_ln = best_start + show_n
    width = len(str(end_ln))
    excerpt = "\n".join(f"{ln_no:>{width}}  {file_lines[ln_no - 1]}" for ln_no in range(best_start + 1, end_ln + 1))
    more = f"\n… (+{n_old - show_n} more lines)" if n_old > show_n else ""
    return f"\nclosest match around line {best_start + 1} ({int(best_ratio * 100)}% similar):\n{excerpt}{more}"


def _split_lines_strict(s: str) -> list[str]:
    """Split strictly on \\n (preserving \\r\\n / \\n line endings; never splitting on \\f, \\v, \\u2028, etc.)."""
    return [part for part in re.split(r"(?<=\n)", s) if part]


def _find_rstrip_unique(text: str, old: str) -> tuple[int, int, int, int] | None:
    """Match `old` line-by-line ignoring trailing spaces/tabs. Returns (start_idx, end_idx, line_no, count)."""
    if not old.strip():
        return None
    file_raw = _split_lines_strict(text)
    old_lines = _split_lines_strict(old)
    n_old = len(old_lines)
    if not file_raw or not n_old or n_old > len(file_raw):
        return None
    file_norm = [ln.rstrip(" \t\r\n") for ln in file_raw]
    old_norm = [ln.rstrip(" \t\r\n") for ln in old_lines]
    first = old_norm[0]
    matches: list[int] = []
    for i in range(len(file_norm) - n_old + 1):
        if file_norm[i] == first and file_norm[i : i + n_old] == old_norm:
            matches.append(i)
    if not matches:
        return None
    if len(matches) > 1:
        return (-1, -1, matches[0] + 1, len(matches))
    i = matches[0]
    start_idx = sum(len(ln) for ln in file_raw[:i])
    span_len = sum(len(ln) for ln in file_raw[i : i + n_old])
    end_idx = start_idx + span_len
    if not old.endswith("\n"):
        # Preserve the final matched line's line ending when `old` did not include a trailing newline.
        last_raw = file_raw[i + n_old - 1]
        if last_raw.endswith("\r\n"):
            end_idx -= 2
        elif last_raw.endswith("\n"):
            end_idx -= 1
    return (start_idx, end_idx, i + 1, 1)


def edit(path, old, new, count=1):
    """Replace old with new in a file. old must occur exactly count times (count=0: every occurrence, at least one)."""
    with open(path, encoding="utf-8", newline="") as f:  # keep the file's own line endings
        text = f.read()
    if not old:
        raise ValueError(f"{path}: the text to replace was not found; read() the file and copy it exactly")
    pos = text.find(old)
    if pos == -1 and count == 1:
        # Tolerate LF <-> CRLF mismatch on single-match edits, preserving the file's line endings.
        if "\r\n" not in old and "\n" in old and "\r\n" in text:
            old_crlf = old.replace("\n", "\r\n")
            cpos = text.find(old_crlf)
            if cpos != -1:
                second = text.find(old_crlf, cpos + len(old_crlf))
                if second != -1:
                    found = 2 + text.count(old_crlf, second + len(old_crlf))
                    raise ValueError(
                        f"{path}: the text occurs {found} times, not 1; add context to make it unique, or pass count={found}"
                    )
                new_crlf = new.replace("\r\n", "\n").replace("\n", "\r\n")
                line = text.count("\n", 0, cpos) + 1
                text = text[:cpos] + new_crlf + text[cpos + len(old_crlf) :]
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                return Text(f"{path}: replaced 1 occurrence(s), the first on line {line}")
        elif "\r\n" in old and "\r\n" not in text:
            old_lf = old.replace("\r\n", "\n")
            lpos = text.find(old_lf)
            if lpos != -1:
                second = text.find(old_lf, lpos + len(old_lf))
                if second != -1:
                    found = 2 + text.count(old_lf, second + len(old_lf))
                    raise ValueError(
                        f"{path}: the text occurs {found} times, not 1; add context to make it unique, or pass count={found}"
                    )
                new_lf = new.replace("\r\n", "\n")
                line = text.count("\n", 0, lpos) + 1
                text = text[:lpos] + new_lf + text[lpos + len(old_lf) :]
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                return Text(f"{path}: replaced 1 occurrence(s), the first on line {line}")
        # Tolerate trailing whitespace differences on single-match edits only when strictly unique.
        fuzzy = _find_rstrip_unique(text, old)
        if fuzzy is not None:
            s_idx, e_idx, line, found_n = fuzzy
            if found_n > 1:
                raise ValueError(
                    f"{path}: the text occurs {found_n} times (ignoring trailing whitespace), not 1; add context to make it unique"
                )
            matched_span = text[s_idx:e_idx]
            if "\n" in matched_span:
                span_crlf = "\r\n" in matched_span
            elif text[e_idx : e_idx + 2] == "\r\n":
                span_crlf = True
            elif text[e_idx : e_idx + 1] == "\n":
                span_crlf = False
            else:
                crlf_n = text.count("\r\n")
                lf_n = text.count("\n") - crlf_n
                span_crlf = crlf_n > lf_n
            rep = new.replace("\r\n", "\n").replace("\n", "\r\n") if span_crlf else new.replace("\r\n", "\n")
            text = text[:s_idx] + rep + text[e_idx:]
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            return Text(f"{path}: replaced 1 occurrence(s), the first on line {line}")
    if pos == -1:
        hint = _closest_edit_hint(text, old)
        raise ValueError(f"{path}: the text to replace was not found; read() the file and copy it exactly{hint}")
    if count == 1:
        second = text.find(old, pos + len(old))
        if second != -1:
            found = 2 + text.count(old, second + len(old))
            raise ValueError(
                f"{path}: the text occurs {found} times, not {count}; add context to make it unique, or pass count={found}"
            )
        line = text.count("\n", 0, pos) + 1
        text = text[:pos] + new + text[pos + len(old) :]
        replaced = 1
    else:
        found = 1 + text.count(old, pos + len(old))
        if count and found != count:
            raise ValueError(
                f"{path}: the text occurs {found} times, not {count}; add context to make it unique, or pass count={found}"
            )
        line = text.count("\n", 0, pos) + 1
        text = text.replace(old, new) if not count else text.replace(old, new, count)
        replaced = found if not count else count
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return Text(f"{path}: replaced {replaced} occurrence(s), the first on line {line}")


def read_many(paths, start=1, lines=200):
    """Read multiple files in one call. Each item may be a path string or (path, start[, lines])."""
    sections: list[str] = []
    for item in paths:
        if isinstance(item, (tuple, list)):
            p = item[0]
            st = int(item[1]) if len(item) >= 2 else start
            ln = int(item[2]) if len(item) >= 3 else lines
        else:
            p, st, ln = item, start, lines
        try:
            body = str(read(p, start=st, lines=ln))
        except OSError as e:
            body = f"[error: {type(e).__name__}: {e}]"
        sections.append(f"== {p} ==\n{body}")
    return Text("\n\n".join(sections) if sections else "(no files)")


def find_files(pattern="*", path=".", max_results=200):
    """Find files matching glob `pattern` under `path`, skipping .git, .venv, node_modules, gitignored dirs, and caches."""
    import fnmatch

    from ._ignore import load_matcher

    root = os.fspath(path)
    if os.path.isfile(root):
        return Text(root)
    if not os.path.isdir(root):
        raise FileNotFoundError(f"no directory {root!r}")
    pat = str(pattern or "*")
    pat_low = pat.lower()
    has_slash = "/" in pat
    cap = max(1, int(max_results))
    matcher = load_matcher(root)

    # Fast matching dispatch: wildcard-all (0), simple suffix like "*.py" (1), compiled fnmatch regex (2).
    suffix: str | None = None
    pat_rx: re.Pattern[str] | None = None
    if pat_low == "*":
        match_mode = 0
    elif (
        not has_slash
        and pat_low.startswith("*")
        and "*" not in pat_low[1:]
        and "?" not in pat_low
        and "[" not in pat_low
    ):
        match_mode = 1
        suffix = pat_low[1:]
    else:
        match_mode = 2
        pat_rx = re.compile(fnmatch.translate(pat_low))

    matches: list[str] = []
    extra = 0
    stack: list[tuple[str, str]] = [(root, "")]
    while stack:
        cur, rel_prefix = stack.pop()
        dirs: list[tuple[str, str]] = []
        try:
            with os.scandir(cur) as it:
                for e in it:
                    name = e.name
                    if name in _SEARCH_SKIP_DIRS:
                        continue
                    rel = f"{rel_prefix}{name}"
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if matcher is not None and matcher.match_dir(name, rel):
                                continue
                            dirs.append((e.path, f"{rel}/"))
                        elif e.is_file(follow_symlinks=False):
                            if matcher is not None and matcher.match_file(name, rel):
                                continue
                            if match_mode == 0:
                                matched = True
                            elif match_mode == 1:
                                assert suffix is not None
                                matched = name.lower().endswith(suffix)
                            else:
                                assert pat_rx is not None
                                if has_slash:
                                    matched = pat_rx.match(rel.lower()) is not None
                                else:
                                    matched = pat_rx.match(name.lower()) is not None or pat_rx.match(rel.lower()) is not None
                            if matched:
                                if len(matches) < cap:
                                    matches.append(rel)
                                else:
                                    extra += 1
                    except OSError:
                        continue
        except OSError:
            continue
        if dirs:
            dirs.sort(key=lambda item: item[1], reverse=True)
            stack.extend(dirs)
    matches.sort()
    if not matches:
        return Text("(no files)")
    out = "\n".join(matches)
    if extra:
        out += f"\n[+{extra} more files]"
    return Text(out)


_RG_CACHE: tuple[str, str | None] | None = None
_ORIG_WHICH: Any = None


def _which_rg() -> str | None:
    """Cached `shutil.which('rg')` lookup keyed by $PATH (respects monkeypatches on shutil.which)."""
    global _RG_CACHE, _ORIG_WHICH
    import shutil

    if _ORIG_WHICH is None:
        _ORIG_WHICH = shutil.which
    if shutil.which is not _ORIG_WHICH:
        return shutil.which("rg")
    path_env = os.environ.get("PATH", "")
    if _RG_CACHE is not None and _RG_CACHE[0] == path_env:
        return _RG_CACHE[1]
    found = shutil.which("rg")
    _RG_CACHE = (path_env, found)
    return found


def _collect_grep_files(
    target: str, glob_low: str | None, *, max_files: int = 0, max_bytes: int = 0, matcher=None, bail_on_nested_ignore: bool = True
):
    """Collect (full_path, rel_label, size) via os.scandir. Returns None if bounded fast-path limits are exceeded."""
    import fnmatch

    file_list: list[tuple[str, str, int]] = []
    total_bytes = 0
    stack: list[tuple[str, str]] = [(target, "")]
    while stack:
        cur, rel_prefix = stack.pop()
        subdirs: list[tuple[str, str]] = []
        fentries: list[tuple[str, str, int]] = []
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name in _SEARCH_SKIP_DIRS:
                        continue
                    rel = f"{rel_prefix}{name}"
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if matcher is not None and matcher.match_dir(name, rel):
                                continue
                            subdirs.append((entry.path, f"{rel}/"))
                        elif entry.is_file(follow_symlinks=False):
                            if matcher is not None:
                                if bail_on_nested_ignore and rel_prefix and name == ".gitignore":
                                    return None
                                if matcher.match_file(name, rel):
                                    continue
                            if glob_low and not (fnmatch.fnmatchcase(name.lower(), glob_low) or fnmatch.fnmatchcase(rel.lower(), glob_low)):
                                continue
                            sz = entry.stat(follow_symlinks=False).st_size
                            if sz > 2_000_000:
                                continue
                            fentries.append((entry.path, rel, sz))
                    except OSError:
                        continue
        except OSError:
            continue
        fentries.sort(key=lambda item: item[1])
        for item in fentries:
            file_list.append(item)
            total_bytes += item[2]
            if (max_files and len(file_list) > max_files) or (max_bytes and total_bytes > max_bytes):
                return None
        if subdirs:
            subdirs.sort(key=lambda item: item[1], reverse=True)
            stack.extend(subdirs)
    return file_list


def grep(pattern, path=".", glob=None, ignore_case=False, max_results=60, context=0):
    """Search files under `path` for regex `pattern` (in-process fast path for small trees, ripgrep for large trees)."""
    target = os.fspath(path)
    if not os.path.exists(target):
        raise FileNotFoundError(f"no path {target!r}")
    pat_s = str(pattern)
    cap = max(1, int(max_results))
    ctx = max(0, int(context))
    glob_low = str(glob).lower() if glob else None

    file_list: list[tuple[str, str, int]] | None = None
    is_single_file = os.path.isfile(target)
    if is_single_file:
        try:
            sz = os.path.getsize(target)
        except OSError:
            sz = 0
        if sz <= 4_000_000:
            file_list = [(target, target, sz)]
    else:
        from ._ignore import load_matcher

        matcher = load_matcher(target)
        if matcher is not None:
            file_list = _collect_grep_files(target, glob_low, max_files=80, max_bytes=2_000_000, matcher=matcher)

    if file_list is None:
        rg = _which_rg()
        if rg:
            import subprocess

            argv = [rg, "--no-heading", "--line-number", "--color=never"]
            if ignore_case:
                argv.append("-i")
            if glob:
                argv.extend(["--glob", str(glob)])
            if ctx:
                argv.extend(["-C", str(ctx)])
            argv.extend(["--", pat_s, target])
            try:
                proc = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=30)
                if proc.returncode in (0, 1):
                    raw_lines = proc.stdout.splitlines()
                    if not raw_lines:
                        return Text("(no matches)")
                    line_cap = cap * (2 * ctx + 1) if ctx else cap
                    shown = raw_lines[:line_cap]
                    out = "\n".join(shown)
                    if len(raw_lines) > line_cap:
                        out += f"\n[truncated at {line_cap} lines; {len(raw_lines) - line_cap} more]"
                    return Text(out)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if is_single_file:
            try:
                sz = os.path.getsize(target)
            except OSError:
                sz = 0
            file_list = [(target, target, sz)] if sz <= 2_000_000 else []
        else:
            file_list = _collect_grep_files(target, glob_low, matcher=matcher, bail_on_nested_ignore=False) or []

    flags = re.I if ignore_case else 0
    rx = re.compile(pat_s, flags)
    fast_ml = "\\A" not in pat_s and "\\Z" not in pat_s
    rx_ml = re.compile(pat_s, flags | re.M) if fast_ml else None
    rx_bytes: re.Pattern[bytes] | None = None
    if pat_s.isascii() and not ignore_case and fast_ml:
        try:
            rx_bytes = re.compile(pat_s.encode("ascii"), re.M)
        except re.error:
            rx_bytes = None

    results: list[str] = []
    truncated = False
    match_count = 0
    for full, label, _sz in file_list:
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        has_crlf = "$" in pat_s and b"\r\n" in raw
        if rx_bytes is not None and not has_crlf and rx_bytes.search(raw) is None:
            continue
        text = raw.decode("utf-8", errors="replace")
        if has_crlf:
            text = text.replace("\r\n", "\n")
        if rx_ml is not None and rx_ml.search(text) is None:
            continue
        if ctx == 0 and rx_ml is not None:
            prev_ls = -1
            prev_pos = 0
            lineno = 1
            for m in rx_ml.finditer(text):
                start = m.start()
                ls = text.rfind("\n", 0, start) + 1
                if ls == prev_ls:
                    continue
                le = text.find("\n", start)
                if le == -1:
                    le = len(text)
                line = text[ls : le - 1] if le > ls and text[le - 1] == "\r" else text[ls:le]
                if m.end() > le and rx.search(line) is None:
                    continue
                if match_count >= cap:
                    truncated = True
                    break
                lineno += text.count("\n", prev_pos, ls)
                prev_pos = ls
                prev_ls = ls
                match_count += 1
                results.append(f"{label}:{lineno}:{line}")
        else:
            lines = text.splitlines()
            for idx, ln in enumerate(lines):
                if rx.search(ln):
                    if match_count >= cap:
                        truncated = True
                        break
                    match_count += 1
                    if ctx:
                        lo = max(0, idx - ctx)
                        hi = min(len(lines), idx + ctx + 1)
                        for k in range(lo, hi):
                            sep = ":" if k == idx else "-"
                            results.append(f"{label}{sep}{k + 1}{sep}{lines[k]}")
                        results.append("--")
                    else:
                        results.append(f"{label}:{idx + 1}:{ln}")
        if truncated:
            break
    if not results:
        return Text("(no matches)")
    if results[-1] == "--":
        results.pop()
    out = "\n".join(results)
    if truncated:
        out += f"\n[truncated at {cap} matches]"
    return Text(out)


def edit_many(edits):
    """Apply multiple text edits atomically: validates every (path, old, new[, count]) before writing any file."""
    staged: dict[str, str] = {}
    summaries: list[str] = []
    for item in edits:
        if isinstance(item, dict):
            path = str(item["path"])
            old = str(item["old"])
            new = str(item["new"])
            count = int(item.get("count", 1))
        else:
            path = str(item[0])
            old = str(item[1])
            new = str(item[2])
            count = int(item[3]) if len(item) >= 4 else 1
        if not old:
            raise ValueError(f"{path}: old text must not be empty")
        if path not in staged:
            with open(path, encoding="utf-8", newline="") as f:
                staged[path] = f.read()
        text = staged[path]
        pos = text.find(old)
        if pos == -1:
            raise ValueError(f"{path}: text not found")
        if count == 1:
            if text.find(old, pos + len(old)) != -1:
                found = 1 + text.count(old, pos + len(old))
                raise ValueError(f"{path}: the text occurs {found} times, not 1; add context or pass count={found}")
            line = text.count("\n", 0, pos) + 1
            staged[path] = text[:pos] + new + text[pos + len(old) :]
            replaced = 1
        else:
            found = 1 + text.count(old, pos + len(old))
            if count and found != count:
                raise ValueError(f"{path}: the text occurs {found} times, not {count}")
            line = text.count("\n", 0, pos) + 1
            staged[path] = text.replace(old, new) if not count else text.replace(old, new, count)
            replaced = found if not count else count
        summaries.append(f"{path}: replaced {replaced} occurrence(s) (line {line})")
    for path, content in staged.items():
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
    return Text("\n".join(summaries) if summaries else "(no edits)")


BUILTIN = {
    "sh": sh,
    "read": read,
    "read_many": read_many,
    "edit": edit,
    "edit_many": edit_many,
    "grep": grep,
    "find_files": find_files,
}  # waza's own host tools; in the sandbox they run inside it


class Session:
    """A namespace with the host's tools, the made tools, make_tool and submit."""

    def __init__(self, home=None, tools=None, timeout=600, sandboxed=False):
        self.home = find_home(home)
        self.host = dict(BUILTIN) if tools is None else dict(tools)
        self.repl = Repl(timeout=timeout)
        # Out of the sandbox (in waza's own process), a tool file that sandboxed code may have written runs only once
        # approved; inside it, tool files are no more trusted than the code itself.
        self.toolbox = Toolbox(self.home / "tools", self.host, approved_only=not sandboxed)
        self.block = None  # the _Block running now, whose sh() commands an interrupt stops
        self.repl.ns.update(self.host)
        bg = self.repl.ns["bg"]

        @functools.wraps(bg)
        def _bg(*args, **kwargs):
            ctx = contextvars.copy_context()  # a job outlives its block: it doesn't stop with it
            ctx.run(_BLOCK.set, None)
            return ctx.run(bg, *args, **kwargs)

        self.repl.ns["bg"] = _bg
        self.made = self.toolbox.load(self.repl.ns)  # name -> function, for made tools
        self.repl.ns["make_tool"] = self.make_tool
        self.repl.ns["find_tools"] = self.find_tools
        self.new = []  # tools made in this session
        self.on_make = None
        self.on_progress = None
        self.transcript = []  # messages that left an agent's conversation; `transcript` in the namespace

    @property
    def error(self):
        """The exception the last block raised, if any."""
        return self.repl.error

    def tools_text(self):
        lines = [f"- {describe(n, f)}" for n, f in self.host.items()]
        made = self.listing()
        return "\n".join(lines + ([made] if made else [])) or "(none yet)"

    def listing(self):
        """The made tools, most useful first, one line each."""
        text = self.toolbox.listing(self.made)
        if self.toolbox.unapproved:
            names = sorted(self.toolbox.unapproved)
            note = (
                f"Not loaded, since code runs outside the sandbox and sandboxed code may have written them: {', '.join(names)}. "
                f"The user can read one with `waza tools show {names[0]}` and allow it with `waza tools approve {names[0]}`."
            )
            text = f"{text}\n{note}" if text else note
        return text

    def own(self):
        """Names in the namespace that waza put there."""
        return {
            *self.host,
            *self.made,
            "make_tool",
            "find_tools",
            "submit",
            "transcript",
            "parallel",
            "bg",
            "jobs",
            "wait",
            "cancel_job",
            "read_output",
        }

    def inventory(self):
        """What the namespace holds, besides waza's own names."""
        return inventory(self.repl.ns, self.own())

    def archive(self, items):
        """Add messages that left the conversation to `transcript`."""
        self.transcript.extend(items)
        self.repl.ns["transcript"] = self.transcript

    def _coerce_test_source(self, test):
        """Accept either a string of assert statements or a zero-argument test function (or list/tuple thereof)."""
        import ast
        import inspect
        import textwrap

        if isinstance(test, str):
            return test
        if isinstance(test, (list, tuple)):
            parts = []
            for item in test:
                src = self._coerce_test_source(item)
                if src is None:
                    return None
                parts.append(src.strip())
            return "\n".join(p for p in parts if p)
        if not callable(test):
            return None
        tname = getattr(test, "__name__", "")
        tsrc = self.repl.sources.get(tname) if tname else None
        if tsrc is None:
            try:
                tsrc = inspect.getsource(test)
            except (OSError, TypeError):
                return None
        tsrc = textwrap.dedent(tsrc).strip()
        try:
            mod = ast.parse(tsrc)
            if (
                len(mod.body) == 1
                and isinstance(mod.body[0], ast.FunctionDef)
                and not mod.body[0].decorator_list
                and not mod.body[0].args.args
                and not mod.body[0].args.posonlyargs
                and not mod.body[0].args.kwonlyargs
                and not mod.body[0].args.vararg
                and not mod.body[0].args.kwarg
                and mod.body[0].body
                and mod.body[0].body[0].lineno > mod.body[0].lineno
            ):
                lines = tsrc.splitlines()
                body_start = mod.body[0].body[0].lineno - 1
                body_end = mod.body[0].body[-1].end_lineno
                body = textwrap.dedent("\n".join(lines[body_start:body_end])).strip()
                if body:
                    return body
        except SyntaxError:
            pass
        return f"{tsrc}\n{tname}()" if tname else None

    def make_tool(self, fn, test, force=False, new=False):
        """Keep fn as a tool if test (assert string or zero-argument test function) passes in a fresh namespace. A tool that looks
        like one already made is turned away, to be extended instead, unless new=True."""
        name = fn if isinstance(fn, str) else getattr(fn, "__name__", "")
        if name in self.own() - set(self.made):
            print(f"make_tool: {name} is one of waza's own names; pick another")
            return
        source = self.repl.sources.get(name)
        valid_name = isinstance(name, str) and name.isidentifier() and not name.startswith(("_", "test_"))
        if source is None and valid_name:
            try:
                raw_tool = self.toolbox.read_tool(name)
            except OSError:
                raw_tool = None
            if raw_tool is not None and (not self.toolbox.approved_only or is_approved(raw_tool)):
                source = split(raw_tool, name)[0]  # new tests for an existing tool
        if source is None:
            print(f"make_tool: no source for {name or fn!r}; define it with def in a ```python block first")
            return
        if not valid_name:
            print(f"make_tool: {name or fn!r} is not a valid tool name")
            return
        test_src = self._coerce_test_source(test)
        if not test_src or not test_src.strip():
            print("make_tool: test must be a Python assertion string or a zero-argument test function defined with def")
            return
        if name not in self.made and not new:
            like = self.toolbox.similar(name, docstring(source), self.made)
            if like:
                print(
                    f"make_tool: {name} was not kept: {describe(like, self.made[like])} looks like the same thing. "
                    f"Extend {like} instead (a parameter or an option, then make_tool({like}, test)), "
                    f"or call make_tool({name}, test, new=True) if it really is different."
                )
                return
        kept, message = self.toolbox.make(name, source, test_src, force)
        if kept:
            self.made.update(self.toolbox.load(self.repl.ns, name))
            self.new.append(name)
            if self.on_make:
                self.on_make(name)
        print(message)

    def find_tools(self, query=""):
        """Search the made tools by words in their name, signature or docstring."""
        return Text(self.toolbox.find(self.made, query))

    def run(self, code):
        """Run a block. Returns (output, submitted, value)."""
        prev, self.block = self.block, _Block(on_progress=self.on_progress)
        token = _BLOCK.set(self.block)
        try:
            return self.repl.run(code), False, None
        except Submit as s:
            try:
                shown = clip(repr(s.value), self.repl.limit)
            except Exception as e:
                shown = f"a {type(s.value).__name__} whose repr failed: {e}"
            return f"submitted {shown}", True, s.value
        finally:
            _BLOCK.reset(token)
            self.block = prev

    def end_task(self):
        """Record which tools the task used. Returns (used, retired)."""
        used = sorted(self.toolbox.used | self.toolbox.failed)
        retired = self.toolbox.end_task()
        for name in retired:
            self.made.pop(name, None)
            self.repl.ns.pop(name, None)
        return used, retired

    def tool_schemas(self):
        """The made tools as MCP tools, most useful first."""
        return [
            {
                "name": n,
                "description": f"{describe(n, self.made[n])} (made and tested by waza)",
                "inputSchema": schema(self.made[n]),
            }
            for n in self.toolbox.ranked(self.made)
        ]

    def call_tool(self, name, args):
        """Call a made tool with keyword arguments. Returns (output, failed)."""
        if name not in self.made:
            return f"unknown tool {name}", True
        self.repl.ns["__args__"] = args
        out = self.run(f"print({name}(**__args__))")[0]
        self.repl.ns.pop("__args__", None)
        return out, self.repl.error is not None

    def check_all(self):
        """Run every tool's test in a fresh namespace. Returns [(name, error or None)]."""
        names = self.toolbox.names()
        out = []
        for n in names:
            try:
                src = self.toolbox.read_tool(n)
            except (OSError, UnicodeDecodeError):
                continue
            if self.toolbox.approved_only and not is_approved(src):
                out.append((n, f"not run: code runs outside the sandbox and {n} isn't approved (waza tools approve {n})"))
                continue
            out.append((n, self.toolbox.check(n, src, _names=names)))
        return out

    def rollback_tool(self, name, version=None):
        """Restore a previous verified snapshot of a tool and reload it into the live namespace."""
        ok, msg = self.toolbox.rollback(name, version=version)
        if ok:
            self.repl.sources.pop(name, None)
            loaded = self.toolbox.load(self.repl.ns, name)
            self.made.update(loaded)
        return ok, msg

    def snapshot(self):
        """The namespace as a blob that restore() takes: imported modules, functions defined here and picklable values.

        Returns (blob, names that can't move)."""
        import base64
        import pickle

        own = self.own()
        live_sources = {
            name: src
            for name, src in list(self.repl.sources.items())
            if name not in own and name in self.repl.ns and callable(self.repl.ns[name])
        }
        state, lost = {"modules": {}, "sources": live_sources, "values": {}}, []
        for name, value in list(self.repl.ns.items()):
            if name.startswith("__") or name in own or name in live_sources:
                continue
            if isinstance(value, types.ModuleType):
                state["modules"][name] = value.__name__
                continue
            try:
                state["values"][name] = pickle.dumps(value)
            except Exception:
                lost.append(name)
        return base64.b64encode(pickle.dumps(state)).decode(), lost

    def restore(self, blob):
        """Put a snapshot's contents into the namespace. Returns the names that didn't come back."""
        import base64
        import importlib
        import pickle

        state, lost = pickle.loads(base64.b64decode(blob)), []
        ns = self.repl.ns
        for name, module in state["modules"].items():
            try:
                ns[name] = importlib.import_module(module)
            except Exception:
                lost.append(name)
        for name, source in state["sources"].items():
            try:
                exec(compile(source, f"<{name}>", "exec"), ns)
                self.repl.sources[name] = source
            except Exception:
                lost.append(name)
        for name, data in state["values"].items():
            try:
                ns[name] = pickle.loads(data)
            except Exception:
                lost.append(name)
        return lost

    def close(self):
        self.repl.close()


for _obj in (clean_output, sh, read, read_many, edit, edit_many, find_files, grep, Session):
    _obj.__module__ = "waza.agent"
del _obj
