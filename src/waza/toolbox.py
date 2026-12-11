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
    def __init__(self, root, host=None):
        self.root = Path(root)
        self.host = dict(host or {})  # tools from the host (like sh) that made tools may call
        self.used, self.failed = set(), set()  # tool names touched in the current task
        self._stats_cache = None  # ((mtime_ns, size, ino), dict)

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
        if old.exists() and not force:  # earlier tests must still pass
            try:
                previous = split(self._read_no_follow(old), name)[1]
            except OSError:
                previous = ""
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
        fd, tmp_s = tempfile.mkstemp(dir=self.root, prefix=f".{name}.", suffix=".py.tmp")
        tmp = Path(tmp_s)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, old)  # another session never loads a half-written file
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        now = time.strftime("%Y-%m-%dT%H:%M:%S")

        def bump(stats):
            entry = stats.setdefault(name, {"uses": 0, "fails": 0, "made": now, "born": clock(stats)})
            entry["version"] = entry.get("version", 0) + 1
            entry["updated"] = now

        self._update(bump)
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
        filename = f"<tool {name}>"
        register(filename, code)
        exec(co, ns)
        ns.pop(f"test_{name}", None)
        return ns[name]

    def load(self, ns, name=None):
        """Put made tools into ns, wrapped to record use. Returns {name: function}."""
        loaded = {}
        for n in [name] if name else self.names():
            try:
                fn = self._exec(n, ns)
            except (Exception, SystemExit):
                continue  # an unreadable tool is skipped; `waza tools test` reports it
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

    def retire(self, name):
        """Move a tool to retired/ and forget its counts, so a tool made later under the name starts fresh."""
        src = self.path(name)
        if not src.exists():
            return False
        (self.root / "retired").mkdir(exist_ok=True)
        try:
            os.replace(src, self.root / "retired" / f"{name}.{time.strftime('%Y%m%d%H%M%S')}.py")
        except FileNotFoundError:
            return False
        self._update(lambda stats: stats.pop(name, None))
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
