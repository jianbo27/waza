"""Agent Skills discovery and activation for /skills (compatible with SKILL.md standard).

Discovers SKILL.md files across project-local (.waza/skills, .agents/skills, .claude/skills, .codex/skills)
and user-global (~/.waza/skills, ~/.agents/skills, ~/.claude/skills, ~/.codex/skills, ~/.gemini/config/skills)
directories, plus any pathsep-delimited directories in WAZA_SKILLS_DIRS.
"""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

_FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)
_DISCOVER_CACHE: dict[tuple[str, str, str], tuple[tuple[tuple[str, int, int | None], ...], tuple[str, ...], list["Skill"]]] = {}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    scope: str  # "project" | "global" | "custom"
    root: Path | None = None

    def body(self, limit=24_000):
        """Read full skill instructions safely (no symlink TOCTOU, no credential targets, bounded read)."""
        from .sandbox import credential_paths

        p = self.path
        try:
            if self.scope == "project":
                # Project skill roots (.claude/skills, .agents/skills, etc.) are writable inside the sandbox:
                # reject symlinks or targets outside the discovered skill root / workspace.
                if p.is_symlink() or p.parent.is_symlink():
                    return ""
                base = self.root.resolve() if self.root is not None else Path.cwd().resolve()
                if not p.resolve().is_relative_to(base):
                    return ""
            real = p.resolve()
            for cred in credential_paths():
                if real == cred or real.is_relative_to(cred):
                    return ""
            flags = os.O_RDONLY | (getattr(os, "O_NOFOLLOW", 0) if self.scope == "project" else 0)
            fd = os.open(str(p), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return ""
                max_bytes = max(4096, int(limit) * 4 + 4096)
                with os.fdopen(fd, "rb") as f:
                    fd = -1
                    raw = f.read(max_bytes).decode("utf-8", errors="replace")
            finally:
                if fd >= 0:
                    os.close(fd)
        except OSError:
            return ""
        text = _FRONTMATTER.sub("", raw, count=1).strip()
        if len(text) > limit:
            text = text[:limit].rstrip() + f"\n[skill truncated at {limit} characters]"
        return text


def _parse_frontmatter(raw):
    """Lightweight stdlib YAML frontmatter parser for name and description."""
    m = _FRONTMATTER.match(raw)
    if not m:
        return {}
    meta: dict[str, str] = {}
    key = None
    buf: list[str] = []

    def _flush():
        if key and buf:
            val = " ".join(s.strip() for s in buf if s.strip()).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            meta[key] = val

    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace() and ":" in line:
            _flush()
            k, _, v = line.partition(":")
            key = k.strip().lower()
            v = v.strip()
            buf = [] if v in ("|", ">", "|-", ">-") else [v]
        elif key is not None:
            buf.append(line.strip())
    _flush()
    return meta


def _read_header(path, max_bytes=4096):
    try:
        with open(path, "rb") as f:
            return f.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _skill_from_file(path, scope, root=None):
    raw = _read_header(path)
    meta = _parse_frontmatter(raw)
    fallback_name = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
    name = (meta.get("name") or fallback_name).strip()
    if not name:
        return None
    desc = meta.get("description", "").strip()
    if not desc:
        body = _FRONTMATTER.sub("", raw, count=1).strip()
        for ln in body.splitlines():
            s = ln.strip().lstrip("#").strip()
            if s:
                desc = s[:120]
                break
    return Skill(name=name, description=desc, path=path, scope=scope, root=root)


def search_roots(cwd=None, home=None):
    """Ordered (scope, directory) roots; earlier scopes take precedence on name collisions."""
    cur = Path(cwd or Path.cwd()).resolve()
    user = Path(home or Path.home()).expanduser()
    roots: list[tuple[str, Path]] = []
    for rel in (".waza/skills", ".agents/skills", ".claude/skills", ".codex/skills"):
        roots.append(("project", cur / rel))
    extra = os.environ.get("WAZA_SKILLS_DIRS", "")
    for item in extra.split(os.pathsep):
        if item.strip():
            roots.append(("custom", Path(item.strip()).expanduser()))
    for rel in (".waza/skills", ".agents/skills", ".claude/skills", ".codex/skills", ".gemini/config/skills"):
        roots.append(("global", user / rel))
    return roots


def _sig_unchanged(sig_items, missing_roots):
    """Fast O(K) stat verification without scandir/resolve/sort when no skill dir or file changed."""
    for p in missing_roots:
        if os.path.exists(p):
            return False
    for p, mtime_ns, size in sig_items:
        try:
            st = os.stat(p)
        except OSError:
            return False
        if st.st_mtime_ns != mtime_ns or (size is not None and st.st_size != size):
            return False
    return True


def discover(cwd=None, home=None):
    """Return discovered skills sorted by scope (project -> custom -> global) then name (mtime-cached)."""
    cur = str(Path(cwd or Path.cwd()).resolve())
    user = str(Path(home or Path.home()).expanduser())
    extra = os.environ.get("WAZA_SKILLS_DIRS", "")
    cache_key = (cur, user, extra)
    cached = _DISCOVER_CACHE.get(cache_key)
    if cached is not None and _sig_unchanged(cached[0], cached[1]):
        return list(cached[2])
    roots = search_roots(cwd=cur, home=user)
    sig_items: list[tuple[str, int, int | None]] = []
    missing_roots: list[str] = []
    # Single-pass directory scan: gather stat signatures AND candidate skill files simultaneously.
    candidates: list[tuple[str, Path, Path, bool]] = []
    seen_dirs: set[Path] = set()
    cur_real = Path(cur).resolve()
    for scope, root in roots:
        if scope == "project" and root.is_symlink():
            missing_roots.append(str(root))
            continue
        try:
            real = root.resolve()
            st = os.stat(real)
        except OSError:
            missing_roots.append(str(root))
            continue
        if scope == "project" and not real.is_relative_to(cur_real):
            missing_roots.append(str(root))
            continue
        if real in seen_dirs or not stat.S_ISDIR(st.st_mode):
            continue
        seen_dirs.add(real)
        sig_items.append((str(real), st.st_mtime_ns, None))
        try:
            with os.scandir(real) as it:
                entries_scan = sorted(it, key=lambda x: x.name.lower())
            for e in entries_scan:
                if e.name.startswith("."):
                    continue
                try:
                    is_sym = e.is_symlink()
                    if e.is_dir():
                        dst = e.stat()
                        sig_items.append((e.path, dst.st_mtime_ns, None))
                        cand_str = os.path.join(e.path, "SKILL.md")
                        try:
                            cst = os.stat(cand_str)
                        except OSError:
                            continue
                        if stat.S_ISREG(cst.st_mode):
                            sig_items.append((cand_str, cst.st_mtime_ns, cst.st_size))
                            candidates.append((scope, real, Path(cand_str), is_sym or os.path.islink(cand_str)))
                    elif e.is_file() and e.name.lower().endswith(".md") and e.name.upper() != "README.MD":
                        fst = e.stat()
                        sig_items.append((e.path, fst.st_mtime_ns, fst.st_size))
                        candidates.append((scope, real, Path(e.path), is_sym))
                except OSError:
                    continue
        except OSError:
            pass
    sig = tuple(sig_items)
    if cached is not None and cached[0] == sig:
        _DISCOVER_CACHE[cache_key] = (sig, tuple(missing_roots), cached[2])
        return list(cached[2])
    from .sandbox import credential_paths

    cred_roots = credential_paths()

    def _safe_skill_target(target: Path, scope_name: str, root_real: Path, has_symlink: bool) -> bool:
        try:
            resolved = target.resolve() if has_symlink else target
        except OSError:
            return False
        if scope_name == "project" and has_symlink and not resolved.is_relative_to(root_real):
            return False
        return not any(resolved.is_relative_to(cp) for cp in cred_roots)

    found: dict[str, Skill] = {}
    for scope, real, target, has_symlink in candidates:
        if not _safe_skill_target(target, scope, real, has_symlink):
            continue
        sk = _skill_from_file(target, scope, root=real)
        if sk is not None and sk.name.lower() not in found:
            found[sk.name.lower()] = sk
    order = {"project": 0, "custom": 1, "global": 2}
    result = sorted(found.values(), key=lambda s: (order.get(s.scope, 3), s.name.lower()))
    if len(_DISCOVER_CACHE) >= 32:
        _DISCOVER_CACHE.clear()
    _DISCOVER_CACHE[cache_key] = (sig, tuple(missing_roots), result)
    return list(result)


def find(name, cwd=None, home=None):
    """Find a skill by exact name (case-insensitive) or unique prefix."""
    q = (name or "").strip().lower()
    if not q:
        return None
    items = discover(cwd=cwd, home=home)
    for sk in items:
        if sk.name.lower() == q:
            return sk
    matches = [sk for sk in items if sk.name.lower().startswith(q)]
    return matches[0] if len(matches) == 1 else None
