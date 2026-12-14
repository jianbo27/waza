"""Cross-session persistent memory for waza (project and global scopes).

Project memories live in `<home>/memory.json` (kept out of git by `.waza/.gitignore` and write-protected
inside the OS sandbox). A project without its own `.waza/` shares the home `~/.waza` with every other such project,
so its memories live in `~/.waza/projects/<hash of the project root>/memory.json` instead: one project's notes never
reach another's prompt. Global memories live in `~/.config/waza/memory.json` (0600, blocked inside sandbox).
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import fcntl as _fcntl
except ImportError:
    _fcntl = None

MAX_ITEMS_PER_SCOPE = 100
MAX_NOTE_CHARS = 400


@contextmanager
def _locked(path: Path):
    """Advisory POSIX lock around read-modify-write on a memory file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    if _fcntl is None or lock_path.is_symlink():
        yield
        return
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        yield
    finally:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        finally:
            os.close(fd)


def project_root(start: str | Path | None = None) -> Path:
    """The git root above start (the working directory by default), else start itself."""
    here = Path(start or Path.cwd()).resolve()
    return next((d for d in (here, *here.parents) if (d / ".git").exists()), here)


def _shared_home(home: str | Path) -> bool:
    try:
        return Path(home).expanduser().resolve() == (Path.home() / ".waza").resolve()
    except OSError:
        return False


def project_path(home: str | Path) -> Path:
    if _shared_home(home):
        key = hashlib.sha256(str(project_root()).encode()).hexdigest()[:16]
        return Path(home) / "projects" / key / "memory.json"
    return Path(home) / "memory.json"


def global_path() -> Path:
    return Path.home() / ".config" / "waza" / "memory.json"


def _path_for(home: str | Path, scope: str) -> Path:
    return global_path() if scope == "global" else project_path(home)


def _read_items(path: Path) -> list[dict[str, Any]]:
    if path.is_symlink() or not path.is_file():
        return []
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("text"), str) and item["text"].strip():
            raw_id = item.get("id")
            try:
                parsed_id = int(raw_id) if raw_id is not None and raw_id != "" else (len(out) + 1)
            except (TypeError, ValueError):
                parsed_id = len(out) + 1
            out.append(
                {
                    "id": parsed_id,
                    "text": item["text"].strip()[:MAX_NOTE_CHARS],
                    "created": str(item.get("created") or ""),
                    "tags": [str(t) for t in (item.get("tags") or []) if str(t).strip()][:8],
                }
            )
    return out


def _write_items(path: Path, items: list[dict[str, Any]]) -> None:
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_s = tempfile.mkstemp(dir=path.parent, prefix=".memory.", suffix=".tmp")
    tmp = Path(tmp_s)
    try:
        os.chmod(tmp_s, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load(home: str | Path, scope: str = "project") -> list[dict[str, Any]]:
    """Return memories stored in one scope ('project' or 'global')."""
    s = "global" if scope == "global" else "project"
    return [{**item, "scope": s} for item in _read_items(_path_for(home, s))]


def load_all(home: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (project_memories, global_memories), deduplicating if paths match."""
    proj_p = project_path(home)
    glob_p = global_path()
    proj = load(home, "project")
    try:
        same = proj_p.resolve() == glob_p.resolve()
    except OSError:
        same = False
    glob = [] if same else load(home, "global")
    return proj, glob


def add(
    home: str | Path,
    text: str,
    *,
    scope: str = "project",
    tags: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Persist a memory note. Returns (entry, created_new)."""
    clean = " ".join(str(text or "").split()).strip()
    if not clean:
        raise ValueError("memory note cannot be empty")
    clean = clean[:MAX_NOTE_CHARS]
    s = "global" if scope == "global" else "project"
    path = _path_for(home, s)
    with _locked(path):
        items = _read_items(path)
        norm = clean.lower()
        for existing in items:
            if existing["text"].lower() == norm:
                return {**existing, "scope": s}, False
        next_id = max((int(it["id"]) for it in items), default=0) + 1
        entry = {
            "id": next_id,
            "text": clean,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "tags": [str(t).strip() for t in (tags or []) if str(t).strip()][:8],
        }
        items.append(entry)
        if len(items) > MAX_ITEMS_PER_SCOPE:
            items = items[-MAX_ITEMS_PER_SCOPE:]
        _write_items(path, items)
    return {**entry, "scope": s}, True


def remove(home: str | Path, ref: str | int, *, scope: str | None = None) -> dict[str, Any] | None:
    """Remove a memory by id (e.g. 'p1', 'g2', '1') or case-insensitive substring. Returns removed entry or None."""
    raw = str(ref or "").strip()
    if not raw:
        return None
    target_scope = scope
    key = raw
    explicit_id = False
    if len(raw) >= 2 and raw[0].lower() in ("p", "g") and raw[1:].isdigit():
        pref_scope = "project" if raw[0].lower() == "p" else "global"
        if target_scope in ("project", "global") and target_scope != pref_scope:
            return None
        target_scope = pref_scope
        key = raw[1:]
        explicit_id = True
    elif raw.isdigit():
        explicit_id = True
    scopes = [target_scope] if target_scope in ("project", "global") else ["project", "global"]
    for s in scopes:
        path = _path_for(home, s)
        with _locked(path):
            items = _read_items(path)
            if not items:
                continue
            hit_idx = None
            if explicit_id:
                want = int(key)
                hit_idx = next((i for i, it in enumerate(items) if it["id"] == want), None)
            else:
                low = raw.lower()
                hit_idx = next((i for i, it in enumerate(items) if low in it["text"].lower()), None)
            if hit_idx is not None:
                removed = items.pop(hit_idx)
                _write_items(path, items)
                return {**removed, "scope": s}
    return None


def search(home: str | Path, query: str = "", *, scope: str | None = None) -> list[dict[str, Any]]:
    """Search memories across both scopes (or a single scope when specified)."""
    if scope in ("project", "global"):
        combined = load(home, scope)
    else:
        proj, glob = load_all(home)
        combined = [*proj, *glob]
    words = [w.lower() for w in str(query or "").split() if w.strip()]
    if not words:
        return combined
    hits = []
    for item in combined:
        hay = (item["text"] + " " + " ".join(item.get("tags") or [])).lower()
        if all(w in hay for w in words):
            hits.append(item)
    return hits


def clear(home: str | Path, *, scope: str = "project") -> int:
    """Clear memories in 'project', 'global', or 'all'. Returns count removed."""
    scopes = ["project", "global"] if scope == "all" else ["global" if scope == "global" else "project"]
    removed = 0
    for s in scopes:
        path = _path_for(home, s)
        with _locked(path):
            items = _read_items(path)
            if items:
                removed += len(items)
                _write_items(path, [])
    return removed


def format_for_prompt(home: str | Path, limit: int = 6000) -> str:
    """Render saved project and global memories for injection into the system prompt, keeping newest entries within budget."""
    proj, glob = load_all(home)
    if not proj and not glob:
        return ""

    def _fit_section(header: str, prefix: str, items: list[dict[str, Any]], budget: int) -> tuple[list[str], bool]:
        if not items or budget <= len(header) + 8:
            return [], bool(items)
        kept: list[str] = []
        used = len(header) + 1
        truncated = False
        for it in reversed(items):
            line = f"- [{prefix}{it['id']}] {it['text']}"
            if used + len(line) + 1 > budget:
                truncated = True
                break
            kept.append(line)
            used += len(line) + 1
        kept.reverse()
        return ([header, *kept] if kept else []), truncated

    if proj and glob:
        proj_budget = max(limit // 2, limit - sum(len(it["text"]) + 12 for it in glob) - 40)
        glob_budget = limit - min(proj_budget, sum(len(it["text"]) + 12 for it in proj) + 40)
    else:
        proj_budget = glob_budget = limit

    p_lines, p_trunc = _fit_section("Project memory:", "p", proj, proj_budget)
    g_lines, g_trunc = _fit_section("Global user memory:", "g", glob, glob_budget)
    lines = [*p_lines, *g_lines]
    if p_trunc or g_trunc:
        lines.append("... [older memories truncated]")
    return "\n".join(lines)
