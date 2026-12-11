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
_MATCHER_CACHE: dict[str, tuple[tuple[tuple[int, int], ...], "IgnoreMatcher | None"]] = {}
_GLOBAL_IGNORE_CACHE: tuple[tuple[int, int] | None, str | None] | None = None


def _global_excludes_path() -> str | None:
    """Resolve user's global git excludes file (~/.config/git/ignore or ~/.gitconfig core.excludesFile)."""
    global _GLOBAL_IGNORE_CACHE
    home = os.path.expanduser("~")
    gitconfig = os.path.join(home, ".gitconfig")
    try:
        st = os.stat(gitconfig)
        sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    if _GLOBAL_IGNORE_CACHE is not None and _GLOBAL_IGNORE_CACHE[0] == sig:
        return _GLOBAL_IGNORE_CACHE[1]
    resolved: str | None = None
    if sig is not None:
        try:
            with open(gitconfig, encoding="utf-8", errors="replace") as f:
                for raw in f:
                    line = raw.strip()
                    low = line.lower()
                    if low.startswith("excludesfile") and "=" in line:
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            resolved = os.path.expanduser(val)
                            break
        except OSError:
            pass
    if not resolved:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        base = os.path.expanduser(xdg) if xdg else os.path.join(home, ".config")
        resolved = os.path.join(base, "git", "ignore")
    _GLOBAL_IGNORE_CACHE = (sig, resolved)
    return resolved


def _glob_to_regex(pat: str) -> str:
    """Translate a gitignore glob pattern (without leading/trailing /) into a regex body."""
    out: list[str] = []
    i = 0
    n = len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                elif i > 0 and pat[i - 1] == "/" and i + 2 == n:
                    out.append(".*")
                    i += 2
                else:
                    out.append(".*")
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
                if body.startswith("!"):
                    body = "^" + body[1:]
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


def _stat_sig(path: str | None) -> tuple[int, int]:
    if not path:
        return (0, 0)
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def ignore_files_sig(root: str) -> tuple[tuple[int, int], ...]:
    """Lightweight stat signature for root .gitignore, .git/info/exclude, and global git ignore."""
    return (
        _stat_sig(os.path.join(root, ".gitignore")),
        _stat_sig(os.path.join(root, ".git", "info", "exclude")),
        _stat_sig(_global_excludes_path()),
    )


def load_matcher(root: str) -> IgnoreMatcher | None:
    """Return a cached IgnoreMatcher for `root`, or None if complex rules require git/rg fallback."""
    gi = os.path.join(root, ".gitignore")
    ex = os.path.join(root, ".git", "info", "exclude")
    gl = _global_excludes_path()
    paths = (gi, ex, gl)
    sig = tuple(_stat_sig(p) for p in paths)
    hit = _MATCHER_CACHE.get(root)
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
        if not path or st_sig == (0, 0):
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

    if len(_MATCHER_CACHE) >= 64:
        _MATCHER_CACHE.clear()
    _MATCHER_CACHE[root] = (sig, matcher)
    return matcher
