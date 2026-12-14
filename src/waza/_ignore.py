"""Lightweight, cached .gitignore matcher for fast in-process workspace scans and grep.

Parses standard positive gitignore rules from <root>/.gitignore, <root>/.git/info/exclude, and the
user's global git ignore file (~/.config/git/ignore or core.excludesFile). Bails out (returns None)
whenever negation rules (!pattern), backslash escapes, or nested .gitignore files are encountered so
callers seamlessly fall back to `git ls-files` or `rg` with 100% git-accurate semantics.
"""

from __future__ import annotations

import os
import re

_GLOB_CHARS = frozenset("*?[")
_MATCHER_CACHE: dict[str, tuple[tuple[tuple[int, int, int], ...], "IgnoreMatcher | None"]] = {}
_GLOBAL_IGNORE_CACHE: tuple[tuple[str, str, tuple[int, int, int] | None], str | None] | None = None


def _global_excludes_path() -> str | None:
    """Resolve user's global git excludes file (~/.config/git/ignore or ~/.gitconfig core.excludesFile)."""
    global _GLOBAL_IGNORE_CACHE
    home = os.path.expanduser("~")
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    gitconfig = os.path.join(home, ".gitconfig")
    try:
        st = os.stat(gitconfig)
        sig: tuple[int, int, int] | None = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = None
    cache_key = (home, xdg, sig)
    if _GLOBAL_IGNORE_CACHE is not None and _GLOBAL_IGNORE_CACHE[0] == cache_key:
        return _GLOBAL_IGNORE_CACHE[1]
    resolved: str | None = None
    if sig is not None:
        try:
            in_core = False
            with open(gitconfig, encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith(("#", ";")):
                        continue
                    if line.startswith("[") and "]" in line:
                        sec = line[1 : line.index("]")].strip().lower()
                        in_core = sec == "core"
                        continue
                    if not in_core or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    if k.strip().lower() != "excludesfile":
                        continue
                    # Strip unquoted inline comments (# or ;).
                    val = v.strip()
                    if val.startswith(('"', "'")):
                        q = val[0]
                        end_q = val.find(q, 1)
                        val = val[1:end_q] if end_q > 0 else val[1:]
                    else:
                        for marker in ("#", ";"):
                            if marker in val:
                                val = val.split(marker, 1)[0]
                        val = val.strip()
                    if val:
                        resolved = os.path.expanduser(val)
                        break
        except OSError:
            pass
    if not resolved:
        base = os.path.expanduser(xdg) if xdg else os.path.join(home, ".config")
        resolved = os.path.join(base, "git", "ignore")
    _GLOBAL_IGNORE_CACHE = (cache_key, resolved)
    return resolved


def _glob_to_regex(pat: str) -> str | None:
    """Translate a gitignore glob pattern (without leading/trailing /) into a regex body, or None on unsupported POSIX classes."""
    out: list[str] = []
    i = 0
    n = len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if i + 1 < n and pat[i + 1] == "*":
                prev_ok = i == 0 or pat[i - 1] == "/"
                if prev_ok and i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                elif prev_ok and i + 2 == n:
                    out.append(".*")
                    i += 2
                else:
                    # Per gitignore(5), ** not bounded by / acts like regular * (cannot cross /).
                    out.append("[^/]*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                body = pat[i + 1 : j]
                if "[:" in body or ":[" in body or body.startswith(":"):
                    return None  # POSIX character classes (e.g. [[:digit:]]) fall back to git/rg
                if body.startswith(("!", "^")):
                    inner = body[1:]
                    # Negated bracket expression in gitignore never matches '/'.
                    out.append("[^/" + inner + "]")
                else:
                    out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def _compile_union(pats: list[str]) -> re.Pattern[str] | None:
    if not pats:
        return None
    return re.compile("^(?:" + "|".join(pats) + ")$")


class IgnoreMatcher:
    """Fast matcher for compiled positive gitignore rules."""

    __slots__ = (
        "dir_names",
        "any_names",
        "anchored_dirs",
        "anchored_any",
        "base_dir_rx",
        "base_any_rx",
        "path_dir_rx",
        "path_any_rx",
        "empty",
    )

    def __init__(
        self,
        dir_names: frozenset[str],
        any_names: frozenset[str],
        anchored_dirs: frozenset[str],
        anchored_any: frozenset[str],
        base_dir_rx: re.Pattern[str] | None,
        base_any_rx: re.Pattern[str] | None,
        path_dir_rx: re.Pattern[str] | None,
        path_any_rx: re.Pattern[str] | None,
    ):
        self.dir_names = dir_names
        self.any_names = any_names
        self.anchored_dirs = anchored_dirs
        self.anchored_any = anchored_any
        self.base_dir_rx = base_dir_rx
        self.base_any_rx = base_any_rx
        self.path_dir_rx = path_dir_rx
        self.path_any_rx = path_any_rx
        self.empty = not (
            dir_names
            or any_names
            or anchored_dirs
            or anchored_any
            or base_dir_rx
            or base_any_rx
            or path_dir_rx
            or path_any_rx
        )

    def match_dir(self, name: str, rel: str) -> bool:
        if self.empty:
            return False
        if name in self.dir_names or name in self.any_names:
            return True
        if rel in self.anchored_dirs or rel in self.anchored_any:
            return True
        if self.base_dir_rx is not None and self.base_dir_rx.match(name) is not None:
            return True
        if self.base_any_rx is not None and self.base_any_rx.match(name) is not None:
            return True
        if self.path_dir_rx is not None and self.path_dir_rx.match(rel) is not None:
            return True
        if self.path_any_rx is not None and self.path_any_rx.match(rel) is not None:
            return True
        return False

    def match_file(self, name: str, rel: str) -> bool:
        if self.empty:
            return False
        if name in self.any_names or rel in self.anchored_any:
            return True
        if self.base_any_rx is not None and self.base_any_rx.match(name) is not None:
            return True
        if self.path_any_rx is not None and self.path_any_rx.match(rel) is not None:
            return True
        return False


_EMPTY_MATCHER = IgnoreMatcher(
    frozenset(), frozenset(), frozenset(), frozenset(), None, None, None, None
)


def _stat_sig(path: str | None) -> tuple[int, int, int]:
    if not path:
        return (0, 0, 0)
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (0, 0, 0)


def _resolve_git_exclude(repo_root: str) -> str | None:
    """Resolve `.git/info/exclude` for both regular repos and linked worktrees/submodules (`.git` file)."""
    dot = os.path.join(repo_root, ".git")
    if os.path.isdir(dot):
        return os.path.join(dot, "info", "exclude")
    if os.path.isfile(dot):
        try:
            with open(dot, encoding="utf-8", errors="replace") as f:
                first = f.readline().strip()
            if first.lower().startswith("gitdir:"):
                gd = first[7:].strip()
                gd = gd if os.path.isabs(gd) else os.path.normpath(os.path.join(repo_root, gd))
                cd_file = os.path.join(gd, "commondir")
                if os.path.isfile(cd_file):
                    with open(cd_file, encoding="utf-8", errors="replace") as cf:
                        cd = cf.readline().strip()
                    if cd:
                        gd = cd if os.path.isabs(cd) else os.path.normpath(os.path.join(gd, cd))
                return os.path.join(gd, "info", "exclude")
        except OSError:
            return None
    return None


def _ancestor_git_root(real_root: str) -> str | None:
    """If real_root is a subdirectory inside an enclosing git repository, return that ancestor repo root."""
    cur = os.path.dirname(real_root)
    while cur and cur != real_root:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        nxt = os.path.dirname(cur)
        if nxt == cur:
            break
        cur = nxt
    return None


def ignore_files_sig(root: str) -> tuple[tuple[int, int, int], ...]:
    """Lightweight stat signature for root .gitignore, .git/info/exclude, and global git ignore."""
    real_root = os.path.realpath(root)
    return (
        _stat_sig(os.path.join(real_root, ".gitignore")),
        _stat_sig(_resolve_git_exclude(real_root)),
        _stat_sig(_global_excludes_path()),
    )


def load_matcher(root: str) -> IgnoreMatcher | None:
    """Return a cached IgnoreMatcher for `root`, or None if complex/ancestor rules require git/rg fallback."""
    real_root = os.path.realpath(root)
    # If scanning a subdirectory inside an enclosing git repo that has ancestor .gitignore or exclude rules,
    # fall back to git/rg so parent ignore rules are respected accurately.
    anc = _ancestor_git_root(real_root)
    if anc is not None:
        cur = os.path.dirname(real_root)
        while True:
            if _stat_sig(os.path.join(cur, ".gitignore")) != (0, 0, 0):
                return None
            if cur == anc:
                break
            nxt = os.path.dirname(cur)
            if nxt == cur:
                break
            cur = nxt
        anc_ex = _resolve_git_exclude(anc)
        if anc_ex and _stat_sig(anc_ex) != (0, 0, 0):
            return None

    gi = os.path.join(real_root, ".gitignore")
    ex = _resolve_git_exclude(real_root)
    gl = _global_excludes_path()
    paths = (gi, ex, gl)
    sig = tuple(_stat_sig(p) for p in paths)
    hit = _MATCHER_CACHE.get(real_root)
    if hit is not None and hit[0] == sig:
        return hit[1]

    dir_names: set[str] = set()
    any_names: set[str] = set()
    anchored_dirs: set[str] = set()
    anchored_any: set[str] = set()
    base_dir_pats: list[str] = []
    base_any_pats: list[str] = []
    path_dir_pats: list[str] = []
    path_any_pats: list[str] = []

    complex_rule = False
    for path, st_sig in zip(paths, sig, strict=True):
        if not path or st_sig == (0, 0, 0):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for raw in lines:
            if not raw or raw.startswith("#"):
                continue
            line = raw.rstrip(" \t")
            if not line:
                continue
            if line.startswith("!") or "\\" in line:
                complex_rule = True
                break
            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")
                if not line:
                    continue
            anchored = line.startswith("/")
            if anchored:
                line = line.lstrip("/")
                if not line:
                    continue
            if "/" in line:
                anchored = True
            has_glob = any(ch in _GLOB_CHARS for ch in line)
            if not has_glob:
                if anchored:
                    (anchored_dirs if dir_only else anchored_any).add(line)
                else:
                    (dir_names if dir_only else any_names).add(line)
            else:
                rx = _glob_to_regex(line)
                if rx is None:
                    complex_rule = True
                    break
                if anchored:
                    (path_dir_pats if dir_only else path_any_pats).append(rx)
                else:
                    (base_dir_pats if dir_only else base_any_pats).append(rx)
        if complex_rule:
            break

    if complex_rule:
        matcher: IgnoreMatcher | None = None
    elif not (
        dir_names
        or any_names
        or anchored_dirs
        or anchored_any
        or base_dir_pats
        or base_any_pats
        or path_dir_pats
        or path_any_pats
    ):
        matcher = _EMPTY_MATCHER
    else:
        try:
            matcher = IgnoreMatcher(
                frozenset(dir_names),
                frozenset(any_names),
                frozenset(anchored_dirs),
                frozenset(anchored_any),
                _compile_union(base_dir_pats),
                _compile_union(base_any_pats),
                _compile_union(path_dir_pats),
                _compile_union(path_any_pats),
            )
        except re.error:
            matcher = None

    if len(_MATCHER_CACHE) >= 64:
        _MATCHER_CACHE.clear()
    _MATCHER_CACHE[real_root] = (sig, matcher)
    return matcher
