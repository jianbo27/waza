"""Tools waza made for itself: tested functions kept on disk and loaded into every session.

Each tool is one readable file, <root>/<name>.py: the function, then test_<name>().
Usage counts live next to them in index.json. Retired tools move to <root>/retired/.

Tools earn their place. A tool is made the second time a kind of work comes up, not the first (recurs); one that
looks like a tool already made is turned away in favour of extending that one (similar). Each has a tier: new
until a task uses it, then used, core once used often and reliably, dormant when long unused. New tools not used
within PROBATION tasks are retired, and dormant ones leave the list the model sees (find_tools still finds them).
The clock is index.json's count of tasks, under "_tasks"; keys starting with "_" are never tool names.
"""

import builtins
import contextlib
import functools
import io
import json
import os
import re
import stat
import time
import types
import weakref
from pathlib import Path

from .repl import Repl, Submit, Timeout, clip, register

RETIRE_AFTER = 3  # failed tasks before a tool that fails more often than it works is retired
PROBATION = 10  # tasks a new tool has to be used in, at least once, before it is retired as not needed
DORMANT = 50  # tasks without use after which a tool leaves the list in the prompt
CORE = 3  # uses that make a reliable tool core
SIMILAR = 0.5  # overlap of words (or of a task's calls) at which two are taken for the same thing
SEEN = 100  # kinds of tool-less work remembered, to notice when one comes back
TIERS = ("core", "used", "new", "dormant")  # the order the list is in
_TIER_RANK = {t: i for i, t in enumerate(TIERS)}
_DYNAMIC_NAMES = frozenset({"eval", "exec", "globals", "locals", "vars", "getattr", "__import__"})
_DESCRIBE_CACHE: "weakref.WeakKeyDictionary[object, dict[str, str]]" = weakref.WeakKeyDictionary()
_WORDS_CACHE: "weakref.WeakKeyDictionary[object, dict[str, set[str]]]" = weakref.WeakKeyDictionary()
_GLOBAL_CODE_CACHE: dict[str, tuple[tuple[int, int, int], str, types.CodeType, set[str], bool]] = {}
_CODE_CACHE_MAX = 2048

# Calls too common to say what kind of work a task was.
COMMON = set(dir(builtins)) | {
    *"append add extend get items keys values pop update join split strip lower upper replace format".split(),
    *"startswith endswith sort read write close encode decode copy count index find".split(),
}
WORD = re.compile(r"[a-z]{3,}")
FILLER = {*"the and for with from that this into its are each given return returns value values list".split()}

# Tool files are writable from the sandbox, so waza's own process runs only those it approved: made by a session
# outside the sandbox, or allowed with `waza tools approve`. The list holds their SHA-256 and lives in
# ~/.config/waza, which sandboxed code can neither read nor write.
_APPROVED_MAX = 4096
_APPROVED_CACHE: "tuple[str, tuple[int, int, int], frozenset[str]] | None" = None


class NotApproved(Exception):
    """A tool file waza's own process won't run: nobody approved its current contents outside the sandbox."""


def _approvals_path() -> Path:
    return Path.home() / ".config" / "waza" / "approved-tools.json"


def _safe_int(val, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _approved() -> "frozenset[str]":
    global _APPROVED_CACHE
    p = _approvals_path()
    if p.is_symlink():
        _APPROVED_CACHE = None
        return frozenset()
    try:
        st = os.lstat(p)
    except OSError:
        _APPROVED_CACHE = None
        return frozenset()
    key = str(p)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    if _APPROVED_CACHE is not None and _APPROVED_CACHE[0] == key and _APPROVED_CACHE[1] == sig:
        return _APPROVED_CACHE[2]
    try:
        fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        _APPROVED_CACHE = None
        return frozenset()
    found = frozenset(d for d in data if isinstance(d, str)) if isinstance(data, list) else frozenset()
    _APPROVED_CACHE = (key, sig, found)
    return found


def is_approved(text: str) -> bool:
    return _digest(text) in _approved()


def approve_sources(texts) -> None:
    """Let tool files with exactly these contents run in waza's own process."""
    global _APPROVED_CACHE
    import tempfile

    new = [_digest(t) for t in texts]
    if not new:
        return
    p = _approvals_path()
    if p.is_symlink():
        raise OSError(f"refusing to overwrite symlink {p}")
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = None
    try:
        import fcntl

        lock_fd = os.open(str(p.parent / ".approved-tools.lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if lock_fd is not None:
            os.close(lock_fd)
            lock_fd = None
    try:
        try:
            fd_r = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd_r, "r", encoding="utf-8", errors="replace") as f:
                old = json.load(f)
        except (OSError, ValueError):
            old = []
        fresh = set(new)
        kept = [d for d in old if isinstance(d, str) and d not in fresh] if isinstance(old, list) else []
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".approved-tools.", suffix=".tmp")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump([*kept, *dict.fromkeys(new)][-_APPROVED_MAX:], f)
            os.replace(tmp, p)
            _APPROVED_CACHE = None
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    finally:
        if lock_fd is not None:
            try:
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(lock_fd)


def docstring(source):
    """The docstring of the function in source, or empty."""
    import ast

    try:
        node = ast.parse(source).body[0]
    except (SyntaxError, IndexError):
        return ""
    return ast.get_docstring(node) or "" if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""


def clock(stats):
    """Tasks counted so far, across sessions."""
    return stats.get("_tasks", 0)


def words(text):
    return {w for w in WORD.findall(text.lower().replace("_", " ")) if w not in FILLER}


def overlap(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


def marks(codes, skip=()):
    """What a task's code did, as the modules it imported and the functions it called, minus the commonplace:
    a rough mark of the kind of work, to notice when it comes back."""
    import ast

    found = set()
    for code in codes:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call):
                f = node.func
                name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                if name and name not in COMMON and name not in skip:
                    found.add(name)
    return found


def describe(name, fn):
    try:
        by_name = _DESCRIBE_CACHE.get(fn)
        if by_name is not None and name in by_name:
            return by_name[name]
    except TypeError:
        by_name = None
    import inspect

    try:
        sig = str(inspect.signature(fn))
    except (TypeError, ValueError):
        sig = "(...)"
    doc = (inspect.getdoc(fn) or "").split("\n")[0]
    res = f"{name}{sig}" + (f": {doc}" if doc else "")
    try:
        _DESCRIBE_CACHE.setdefault(fn, {})[name] = res
    except TypeError:
        pass
    return res


def _tool_words(name, fn):
    try:
        by_name = _WORDS_CACHE.get(fn)
        if by_name is not None and name in by_name:
            return by_name[name]
    except TypeError:
        pass
    import inspect

    res = words(f"{name} {inspect.getdoc(fn) or ''}")
    try:
        _WORDS_CACHE.setdefault(fn, {})[name] = res
    except TypeError:
        pass
    return res


def _code_refs(co):
    """Global/attribute names referenced anywhere in a compiled code object (and nested code objects)."""
    names = set(co.co_names)
    stack = [c for c in co.co_consts if isinstance(c, types.CodeType)]
    while stack:
        cur = stack.pop()
        names.update(cur.co_names)
        for c in cur.co_consts:
            if isinstance(c, types.CodeType):
                stack.append(c)
    return names, bool(names & _DYNAMIC_NAMES)


TYPES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array", dict: "object"}


def schema(fn):
    """A JSON schema for fn's parameters, from their annotations."""
    import inspect

    props, required = {}, []
    for p in inspect.signature(fn).parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        props[p.name] = {"type": TYPES[p.annotation]} if p.annotation in TYPES else {}
        if p.default is p.empty:
            required.append(p.name)
    return {"type": "object", "properties": props, "required": required}


def render(name, source, test):
    import textwrap

    return f"{source.strip()}\n\n\ndef test_{name}():\n{textwrap.indent(test.strip(), '    ')}\n"


def split(text, name):
    """(function source, test body) of a tool file."""
    import textwrap

    source, _, test = text.partition(f"\n\n\ndef test_{name}():\n")
    return source.strip(), textwrap.dedent(test).strip()


class Toolbox:
    def __init__(self, root, host=None, approved_only=False):
        self.root = Path(root)
        self.host = dict(host or {})  # tools from the host (like sh) that made tools may call
        self.used, self.failed = set(), set()  # tool names touched in the current task
        self._stats_cache = None  # ((mtime_ns, size, ino), dict)
        self.approved_only = approved_only  # outside the sandbox: run only approved tool files (see approve_sources)
        self.unapproved: set[str] = set()  # tools load() skipped for that

    # --- storage -----------------------------------------------------------------

    def path(self, name):
        return self.root / f"{name}.py"

    def names(self):
        try:
            with os.scandir(self.root) as it:
                return sorted(e.name[:-3] for e in it if e.name.endswith(".py") and e.is_file(follow_symlinks=False))
        except OSError:
            return []

    def read_tool(self, name: str) -> str:
        """Read a tool file without following symlinks so sandbox-created links cannot read host secrets."""
        return self._read_no_follow(self.path(name))

    @staticmethod
    def _read_no_follow(path: Path) -> str:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            return f.read()

    def _stats_raw(self):
        p = self.root / "index.json"
        try:
            st = os.lstat(p)
        except OSError:
            self._stats_cache = None
            return {}
        if p.is_symlink():
            self._stats_cache = None
            return {}
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if self._stats_cache is not None and self._stats_cache[0] == sig:
            return self._stats_cache[1]
        try:
            data = json.loads(self._read_no_follow(p))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        self._stats_cache = (sig, data)
        return data

    def stats(self):
        raw = self._stats_raw()
        if not raw:
            return {}
        return {
            k: (
                [dict(x) if isinstance(x, dict) else x for x in v]
                if isinstance(v, list)
                else (dict(v) if isinstance(v, dict) else v)
            )
            for k, v in raw.items()
        }

    def _update(self, change):
        """Read, change and atomically rewrite index.json under a file lock without following symlinks."""
        self.root.mkdir(parents=True, exist_ok=True)
        lock_file = None
        try:
            import fcntl

            lflags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            lfd = os.open(str(self.root / ".index.lock"), lflags, 0o600)
            lock_file = os.fdopen(lfd, "a+")
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        except (ImportError, OSError):
            if lock_file is not None:
                lock_file.close()
                lock_file = None
        try:
            idx_path = self.root / "index.json"
            if idx_path.is_symlink():
                # Never follow a symlink planted in sandbox-writable tools/; replace it safely with a fresh dict.
                stats = {}
            else:
                try:
                    stats = json.loads(self._read_no_follow(idx_path))
                    if not isinstance(stats, dict):
                        stats = {}
                except (OSError, ValueError):
                    stats = {}
            change(stats)
            import tempfile

            fd, tmp_s = tempfile.mkstemp(dir=self.root, prefix=".index.", suffix=".tmp")
            tmp = Path(tmp_s)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps(stats, indent=1, sort_keys=True))
                os.replace(tmp, idx_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
            self._stats_cache = None
        finally:
            if lock_file is not None:
                lock_file.close()

    # --- make: validate, then keep -------------------------------------------------

    def make(self, name, source, test, force=False):
        """Keep `source` as a tool if `test` passes in a fresh namespace. Returns (kept, message)."""
        import ast
        import tempfile
        import textwrap

        if not name.isidentifier() or name.startswith(("_", "test_")):
            return False, f"{name!r} can't be a tool name"
        test = textwrap.dedent(test).strip()
        try:
            checks = ast.parse(test)
        except SyntaxError as e:
            return False, f"the test doesn't parse: {e.msg}"
        nodes = list(ast.walk(checks))
        if not any(isinstance(n, ast.Assert) for n in nodes):
            return False, "the test needs at least one assert"
        if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name for n in nodes):
            return False, f"the test never calls {name}()"
        old = self.path(name)
        if old.is_symlink():
            return False, f"refusing to overwrite symlink {old.name}"
        existed = old.exists()
        prev_text = ""
        if existed:
            try:
                prev_text = self._read_no_follow(old)
            except OSError:
                prev_text = ""
        if existed and not force:  # earlier tests must still pass
            # Outside the sandbox, tests from a file nobody approved aren't run along.
            previous = split(prev_text, name)[1] if not self.approved_only or is_approved(prev_text) else ""
            if previous and previous not in test:
                test = f"{previous}\n{test}"
        text = render(name, source, test)
        try:
            parsed = ast.parse(text)
        except SyntaxError as e:
            return False, f"invalid syntax in {name}: {e}"
        ran = next(
            (n for n in reversed(parsed.body) if isinstance(n, ast.FunctionDef) and n.name == f"test_{name}"),
            None,
        )
        if ran is None or ast.dump(ast.Module(ran.body, [])) != ast.dump(ast.parse(test)):
            return False, "the test has a multi-line string that indenting would change; build it with \\n instead"
        error = self.check(name, text)
        if error:
            return False, f"{name} was not kept, its test failed in a fresh namespace:\n{error}"
        self.root.mkdir(parents=True, exist_ok=True)
        raw_entry = self._stats_raw().get(name)
        prev_ver = max(1, _safe_int(raw_entry.get("version") if isinstance(raw_entry, dict) else 0, 1)) if existed else 0
        if existed and prev_text:
            # Ensure a pre-existing tool has a restorable snapshot before overwriting it for the first time.
            prev_sha = _digest(prev_text)[:16]
            if not any(h.get("name") == name and h.get("sha256") == prev_sha for h in self.history(name, limit=20)):
                prev_snap = self._save_snapshot(name, prev_ver, prev_text)
                if prev_snap:
                    self._append_journal(
                        {
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                            "action": "snapshot",
                            "name": name,
                            "version": prev_ver,
                            "sha256": prev_sha,
                            "lines": len(prev_text.splitlines()),
                            "snapshot": prev_snap,
                        }
                    )
        fd, tmp_s = tempfile.mkstemp(dir=self.root, prefix=f".{name}.", suffix=".py.tmp")
        tmp = Path(tmp_s)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, old)  # another session never loads a half-written file
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if self.approved_only:  # made and tested here, outside the sandbox
            approve_sources([text])
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        hist_max = self._max_history_version(name)
        new_version = [1]

        def bump(stats):
            entry = stats.setdefault(name, {"uses": 0, "fails": 0, "made": now, "born": clock(stats)})
            cur_v = _safe_int(entry.get("version"), 0)
            entry["version"] = max(cur_v, hist_max, 1 if existed else 0) + 1
            entry["updated"] = now
            new_version[0] = entry["version"]

        self._update(bump)
        snap_name = self._save_snapshot(name, new_version[0], text)
        self._append_journal(
            {
                "ts": now,
                "action": "update" if existed else "make",
                "name": name,
                "version": new_version[0],
                "sha256": _digest(text)[:16],
                "lines": len(text.splitlines()),
                **({"snapshot": snap_name} if snap_name else {}),
            }
        )
        return True, f"kept {name} as a tool ({len(text.splitlines())} lines, tests pass); every later session has it"

    def _compiled(self, name):
        p = self.path(name)
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode):
            raise OSError(f"refusing symlink tool {p}")
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        key = str(p)
        cached = _GLOBAL_CODE_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2], cached[3], cached[4]
        code = self._read_no_follow(p)
        filename = f"<tool {name}>"
        co = compile(code, filename, "exec")
        refs, dynamic = _code_refs(co)
        if len(_GLOBAL_CODE_CACHE) >= _CODE_CACHE_MAX:
            _GLOBAL_CODE_CACHE.clear()
        _GLOBAL_CODE_CACHE[key] = (sig, code, co, refs, dynamic)
        return code, co, refs, dynamic

    def check(self, name, text, exclude=None, _names=None):
        """Run a tool file and its test in a fresh namespace; return the error output, or None."""
        filename = f"<tool {name}>"
        full_code = f"{text}\ntest_{name}()"
        try:
            co = compile(full_code, filename, "exec")
        except SyntaxError:
            repl = Repl(dict(self.host))
            try:
                out = repl.run(full_code, filename=filename)
                return out if repl.error else None
            finally:
                repl.close()
        refs, dynamic = _code_refs(co)
        repl = Repl(dict(self.host))
        try:
            all_names = self.names() if _names is None else _names
            available = [other for other in all_names if other != name and other != exclude]
            if available:
                avail_set = set(available)
                if dynamic:
                    needed = available
                else:
                    needed_set = set()
                    queue = list(refs & avail_set)
                    while queue:
                        cur = queue.pop()
                        if cur in needed_set:
                            continue
                        needed_set.add(cur)
                        try:
                            _, _, c_refs, c_dyn = self._compiled(cur)
                        except (Exception, SystemExit):
                            continue
                        if c_dyn:
                            needed_set = avail_set
                            break
                        for dep in c_refs & avail_set:
                            if dep not in needed_set:
                                queue.append(dep)
                    needed = [other for other in available if other in needed_set] if needed_set else []
                for other in needed:
                    try:
                        self._exec(other, repl.ns)
                    except (Exception, SystemExit):
                        pass  # a broken neighbour shouldn't block this one
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), repl._deadline():
                    exec(co, repl.ns)
            except Submit:
                repl.error = RuntimeError("a tool test must not call submit()")
                out.write("\nRuntimeError: a tool test must not call submit()")
            except Timeout as e:
                repl.error = e
                out.write(f"\nTimeout: the block ran over {repl.timeout}s and was stopped.")
            except (Exception, SystemExit) as e:
                import traceback

                register(filename, full_code)
                repl.error = e
                tb = traceback.extract_tb(e.__traceback__)
                frames = [f for f in tb if f.filename.startswith("<")] or tb
                out.write("\n" + "".join(traceback.format_list(frames[-6:]) + traceback.format_exception_only(type(e), e)))
            return clip(out.getvalue().strip() or "(no output)", repl.limit) if repl.error else None
        finally:
            repl.close()

    # --- reuse: load into a session ---------------------------------------------------

    def _exec(self, name, ns):
        code, co, _, _ = self._compiled(name)
        if self.approved_only and not is_approved(code):
            raise NotApproved(name)
        filename = f"<tool {name}>"
        register(filename, code)
        exec(co, ns)
        ns.pop(f"test_{name}", None)
        return ns[name]

    def approve(self, names):
        """Let the named tools, as they are now, run in waza's own process. Returns the names approved."""
        texts = {}
        for n in names:
            try:
                texts[n] = self.read_tool(n)
            except (OSError, UnicodeDecodeError):
                continue
        approve_sources(texts.values())
        self.unapproved -= set(texts)
        return list(texts)

    def load(self, ns, name=None):
        """Put made tools into ns, wrapped to record use. Returns {name: function}."""
        loaded = {}
        for n in [name] if name else self.names():
            try:
                fn = self._exec(n, ns)
            except NotApproved:
                self.unapproved.add(n)
                continue
            except (Exception, SystemExit):
                continue  # an unreadable tool is skipped; `waza tools test` reports it
            self.unapproved.discard(n)
            ns[n] = loaded[n] = self._track(n, fn)
        return loaded

    def _track(self, name, fn):
        @functools.wraps(fn)
        def tool(*args, **kwargs):
            self.used.add(name)
            try:
                return fn(*args, **kwargs)
            except Exception:
                self.failed.add(name)
                raise

        return tool

    # --- audit: count, rank, retire ------------------------------------------------

    def end_task(self):
        """Count the task; record which tools it used and which failed. Retire the unreliable, and new tools no
        task used within PROBATION tasks. Returns retired names."""
        used, failed = self.used | self.failed, set(self.failed)
        self.used, self.failed = set(), set()
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        names = self.names()
        retired = []

        def count(stats):
            in_swarm = os.environ.get("WAZA_SWARM") == "1"
            task = clock(stats) if in_swarm else (clock(stats) + 1)
            if not in_swarm:
                stats["_tasks"] = task
            for n in used:
                entry = stats.setdefault(n, {"uses": 0, "fails": 0})
                entry["uses"] += 1
                entry["fails"] += n in failed
                entry["last"], entry["last_task"] = now, task
                if not in_swarm and entry["fails"] >= RETIRE_AFTER and entry["fails"] * 2 > entry["uses"]:
                    retired.append(n)
            if not in_swarm:
                for n in names:
                    entry = stats.setdefault(n, {"uses": 0, "fails": 0})
                    entry.setdefault("born", task)  # a tool from before the clock starts its probation now
                    if not entry.get("uses") and task - entry["born"] >= PROBATION:
                        retired.append(n)

        self._update(count)
        return [n for n in dict.fromkeys(retired) if self.retire(n)]

    # --- mutation journal & verified rollback --------------------------------------

    def _save_snapshot(self, name: str, version: int, text: str) -> str | None:
        """Persist an immutable version snapshot under tools/.history/ without following symlinks."""
        import tempfile

        if not name.isidentifier() or self.root.is_symlink():
            return None
        hist_dir = self.root / ".history"
        if hist_dir.is_symlink():
            return None
        try:
            hist_dir.mkdir(parents=True, exist_ok=True)
            if hist_dir.is_symlink():
                return None
            sha8 = _digest(text)[:8]
            snap_name = f"{name}.v{max(1, int(version))}.{sha8}.py"
            dst = hist_dir / snap_name
            if not dst.exists() and not dst.is_symlink():
                fd, tmp_s = tempfile.mkstemp(dir=hist_dir, prefix=f".{name}.", suffix=".tmp")
                tmp = Path(tmp_s)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(text)
                    os.replace(tmp, dst)
                except BaseException:
                    tmp.unlink(missing_ok=True)
                    raise
            # Keep at most 50 snapshots per tool; pruning failures must not drop the persisted snapshot reference.
            try:
                timed: list[tuple[int, Path]] = []
                for p in hist_dir.iterdir():
                    if not (p.name.startswith(f"{name}.v") and p.name.endswith(".py")):
                        continue
                    try:
                        st = os.lstat(p)
                        if stat.S_ISREG(st.st_mode):
                            timed.append((st.st_mtime_ns, p))
                    except OSError:
                        continue
                timed.sort(key=lambda item: item[0])
                for _, old_snap in timed[:-50]:
                    with contextlib.suppress(OSError):
                        old_snap.unlink(missing_ok=True)
            except OSError:
                pass
            return snap_name
        except OSError:
            return None

    def _append_journal(self, record: dict) -> None:
        """Append one JSONL mutation entry to tools/history.jsonl without following symlinks."""
        if self.root.is_symlink():
            return
        jpath = self.root / "history.jsonl"
        if jpath.is_symlink():
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(jpath), flags, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def history(self, name: str | None = None, limit: int = 30) -> list[dict]:
        """Return recent tool mutation journal entries (newest first), optionally filtered by tool name."""
        jpath = self.root / "history.jsonl"
        if not jpath.exists() or jpath.is_symlink():
            return []
        try:
            raw = self._read_no_follow(jpath)
        except OSError:
            return []
        rows: list[dict] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            if name and rec.get("name") != name:
                continue
            rows.append(rec)
        rows.reverse()
        return rows[: max(1, int(limit))]

    def _max_history_version(self, name: str) -> int:
        best = 0
        for rec in self.history(name, limit=1000):
            v = _safe_int(rec.get("version"), 0)
            if v > best:
                best = v
        return best

    def resolve_rollback(self, name: str, version: int | None = None) -> tuple[dict | None, str | None, str]:
        """Locate and integrity-check a candidate rollback snapshot without executing or writing it."""
        if not name or not name.isidentifier():
            return None, None, f"{name!r} is not a valid tool name"
        if self.root.is_symlink():
            return None, None, f"refusing symlinked tools directory {self.root}"
        hist_dir = self.root / ".history"
        if hist_dir.is_symlink() or not hist_dir.is_dir():
            return None, None, f"no recorded history for `{name}`"
        entries = self.history(name, limit=200)
        cur_path = self.path(name)
        cur_sha = ""
        if cur_path.exists() and not cur_path.is_symlink():
            try:
                cur_sha = _digest(self._read_no_follow(cur_path))[:16]
            except OSError:
                cur_sha = ""
        chosen: dict | None = None
        for rec in entries:
            snap = rec.get("snapshot")
            if not isinstance(snap, str) or not snap or "/" in snap or "\\" in snap or ".." in snap or "\x00" in snap:
                continue
            if version is not None:
                if _safe_int(rec.get("version"), 0) == int(version):
                    chosen = rec
                    break
            else:
                if cur_sha and rec.get("sha256") == cur_sha:
                    continue
                chosen = rec
                break
        if chosen is None:
            hint = f"version v{version}" if version is not None else "an earlier version"
            return None, None, f"no restorable snapshot found for `{name}` ({hint})"
        snap_path = hist_dir / str(chosen["snapshot"])
        if snap_path.is_symlink() or not snap_path.is_file():
            return None, None, f"snapshot file missing for `{name}` ({chosen['snapshot']})"
        try:
            snap_text = self._read_no_follow(snap_path)
        except OSError as e:
            return None, None, f"could not read snapshot: {e}"
        expected_sha = chosen.get("sha256")
        if isinstance(expected_sha, str) and expected_sha and _digest(snap_text)[:16] != expected_sha:
            return None, None, f"rollback aborted: snapshot digest mismatch for `{name}` ({chosen['snapshot']})"
        return chosen, snap_text, ""

    def commit_rollback(self, name: str, chosen: dict, snap_text: str) -> tuple[bool, str]:
        """Atomically persist a verified rollback snapshot and append its journal entry."""
        import tempfile

        cur_path = self.path(name)
        if cur_path.is_symlink():
            return False, f"refusing to overwrite symlink {cur_path.name}"
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp_s = tempfile.mkstemp(dir=self.root, prefix=f".{name}.", suffix=".py.tmp")
        tmp = Path(tmp_s)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(snap_text)
            os.replace(tmp, cur_path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        hist_max = self._max_history_version(name)
        new_version = [1]

        def bump(stats):
            entry = stats.setdefault(name, {"uses": 0, "fails": 0, "made": now, "born": clock(stats)})
            entry["version"] = max(_safe_int(entry.get("version"), 0), hist_max) + 1
            entry["updated"] = now
            new_version[0] = entry["version"]

        self._update(bump)
        from_ver = max(1, _safe_int(chosen.get("version"), 1))
        self._append_journal(
            {
                "ts": now,
                "action": "rollback",
                "name": name,
                "version": new_version[0],
                "restored_from": from_ver,
                "sha256": _digest(snap_text)[:16],
                "lines": len(snap_text.splitlines()),
                "snapshot": str(chosen["snapshot"]),
            }
        )
        return True, f"rolled back `{name}` to v{from_ver} (now v{new_version[0]}, tests pass)"

    def rollback(self, name: str, version: int | None = None) -> tuple[bool, str]:
        """Restore a prior verified snapshot of `name` from the mutation journal (tests must pass in a fresh namespace)."""
        chosen, snap_text, err = self.resolve_rollback(name, version=version)
        if chosen is None or snap_text is None:
            return False, err
        if self.approved_only and not is_approved(snap_text):
            snap_path = self.root / ".history" / str(chosen["snapshot"])
            return (
                False,
                f"rollback aborted: snapshot for `{name}` is not approved to run outside the sandbox "
                f"(run rollback inside the sandbox or inspect {snap_path})",
            )
        error = self.check(name, snap_text)
        if error:
            return False, f"rollback aborted: snapshot for `{name}` failed fresh-namespace tests:\n{error}"
        return self.commit_rollback(name, chosen, snap_text)

    def retire(self, name):
        """Move a tool to retired/ and forget its counts, so a tool made later under the name starts fresh."""
        src = self.path(name)
        retired_dir = self.root / "retired"
        if src.is_symlink() or not src.is_file() or retired_dir.is_symlink():
            return False
        prev_text = ""
        raw_entry = self._stats_raw().get(name)
        prev_ver = max(1, _safe_int(raw_entry.get("version") if isinstance(raw_entry, dict) else 0, 1))
        try:
            prev_text = self._read_no_follow(src)
        except OSError:
            prev_text = ""
        dst_name = f"{name}.{time.strftime('%Y%m%d%H%M%S')}.py"
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
            root_fd = ret_fd = None
            try:
                root_fd = os.open(self.root, dir_flags)
                try:
                    os.mkdir("retired", 0o755, dir_fd=root_fd)
                except FileExistsError:
                    pass
                ret_fd = os.open("retired", dir_flags, dir_fd=root_fd)
                st = os.lstat(src.name, dir_fd=root_fd)
                if not stat.S_ISREG(st.st_mode):
                    return False
                os.replace(src.name, dst_name, src_dir_fd=root_fd, dst_dir_fd=ret_fd)
            except OSError:
                return False
            finally:
                if ret_fd is not None:
                    os.close(ret_fd)
                if root_fd is not None:
                    os.close(root_fd)
        else:
            retired_dir.mkdir(exist_ok=True)
            if retired_dir.is_symlink():
                return False
            try:
                os.replace(src, retired_dir / dst_name)
            except OSError:
                return False
        self._update(lambda stats: stats.pop(name, None))
        if prev_text:
            snap_name = self._save_snapshot(name, prev_ver, prev_text)
            self._append_journal(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "action": "retire",
                    "name": name,
                    "version": prev_ver,
                    "sha256": _digest(prev_text)[:16],
                    "lines": len(prev_text.splitlines()),
                    "retired": dst_name,
                    **({"snapshot": snap_name} if snap_name else {}),
                }
            )
        return True

    @staticmethod
    def tier(entry, now):
        """core, used, new or dormant."""
        if not isinstance(entry, dict):
            return "new"
        uses, fails = int(entry.get("uses") or 0), int(entry.get("fails") or 0)
        if not uses:
            return "new"
        if now - int(entry.get("last_task", entry.get("born", now)) or now) >= DORMANT:
            return "dormant"
        return "core" if uses >= CORE and fails * 2 < uses else "used"

    def ranked(self, loaded, _stats=None):
        """Made tools, most useful first: by tier, then by uses (less failures) over how long they've sat idle."""
        stats = self._stats_raw() if _stats is None else _stats
        now = clock(stats)

        def key(n):
            raw_s = stats.get(n)
            s = raw_s if isinstance(raw_s, dict) else {}
            idle = now - int(s.get("last_task", s.get("born", now)) or now)
            worth = (int(s.get("uses") or 0) - 2 * int(s.get("fails") or 0)) / (1 + max(0, idle) / 10)
            return (_TIER_RANK[self.tier(s, now)], -worth, n)

        return sorted(loaded, key=key)

    def listing(self, loaded, limit=40):
        """The tools as the prompt lists them, one a line: the dormant left out, at most limit of the rest."""
        stats = self._stats_raw()
        now = clock(stats)
        ranked = self.ranked(loaded, _stats=stats)
        listed, dormant = [], 0
        for n in ranked:
            if self.tier(stats.get(n, {}), now) == "dormant":
                dormant += 1
            else:
                listed.append(n)
        lines = []
        for n in listed[:limit]:
            uses = stats.get(n, {}).get("uses", 0)
            lines.append(f"- {describe(n, loaded[n])}  [made, " + (f"used in {uses} tasks]" if uses else "new]"))
        if len(listed) > limit:
            lines.append(f"- … {len(listed) - limit} more: find_tools(query) searches them")
        if dormant:
            lines.append(f"- … {dormant} not used for a while: find_tools(query) finds them too")
        return "\n".join(lines)

    def similar(self, name, doc, loaded):
        """A made tool that looks like this one (by the words of its name and docstring), or None."""
        mine = words(f"{name} {doc}")
        if not mine:
            return None
        n_mine = len(mine)
        best, score = None, SIMILAR
        for other, fn in loaded.items():
            if other == name:
                continue
            ow = _tool_words(other, fn)
            n_ow = len(ow)
            if not n_ow or n_mine < n_ow * score or n_ow < n_mine * score:
                continue
            o = overlap(mine, ow)
            if o >= score:
                best, score = other, o
        return best

    def recurs(self, found, task):
        """The earlier task whose work looked like this one's (by marks), or None; remembers this one either way."""
        earlier = None

        def look(stats):
            nonlocal earlier
            seen = stats.get("_seen")
            if not isinstance(seen, list):
                seen = []
                stats["_seen"] = seen
            for item in reversed(seen):
                if not isinstance(item, dict):
                    continue
                marks_raw = item.get("marks")
                task_raw = item.get("task")
                if not isinstance(marks_raw, list) or not isinstance(task_raw, str):
                    continue
                if overlap(found, set(marks_raw)) >= SIMILAR:
                    earlier = task_raw
                    break
            seen.append({"marks": sorted(found), "task": task[:200]})
            del seen[:-SEEN]

        self._update(look)
        return earlier

    def find(self, loaded, query=""):
        terms = query.lower().split()
        hits = []
        for n, fn in loaded.items():
            desc = describe(n, fn)
            if not terms:
                hits.append(desc)
            else:
                low = desc.lower()
                if all(w in low for w in terms):
                    hits.append(desc)
        return "\n".join(hits) or "no matching tools"
