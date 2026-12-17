"""The waza command: the terminal UI (the default), a plain line mode, one-shot tasks and `waza tools`."""

import argparse
from contextlib import contextmanager
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import __version__, config, handoff, keys, models
from .config import find_home

_LAZY_ATTRS = {
    "magpie": (".magpie", None),
    "BLOCK": (".agent", "BLOCK"),
    "Agent": (".agent", "Agent"),
    "extract": (".agent", "extract"),
    "project_instructions": (".agent", "project_instructions"),
    "project_python": (".agent", "project_python"),
    "Toolbox": (".toolbox", "Toolbox"),
}


def __getattr__(name):
    target = _LAZY_ATTRS.get(name)
    if target is not None:
        from importlib import import_module

        mod_name, attr = target
        mod = import_module(mod_name, __package__)
        val = mod if attr is None else getattr(mod, attr)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

KEY_PREFIXES = ("sk-", "sk_", "gsk_", "xai-", "aiza", "ghp_", "key-")
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".nsh", "dist", "build"})


def looks_like_key(word):
    return len(word) >= 20 or word.lower().startswith(KEY_PREFIXES)


def masked(line):
    """A typed line as echoed: after /connect, a key typed there by mistake shows as dots. The provider's name and
    a URL show as typed."""
    stripped = line.lstrip()
    words = stripped.split()
    if not words or words[0].lower() != "/connect":
        return line
    shown = [
        "•" * 6
        if w
        and not keys.looks_like_url(w)
        and w.lower() not in ("openai", "anthropic")
        and (i > 1 or looks_like_key(w) or not keys.NAME.match(w))
        else w
        for i, w in enumerate(words[1:], 1)
    ]
    return " ".join([words[0], *shown])


def code_preview(src, limit=64):
    """One compact summary line for a Python block, picking the first meaningful line."""
    lines = [line.strip() for line in (src or "").splitlines() if line.strip()]
    if not lines:
        return ""
    first = next((line for line in lines if not line.startswith("#")), lines[0])
    flat = " ".join(first.split())
    return flat if len(flat) <= limit else flat[: max(1, limit - 1)] + "…"


def tilde(path):
    """A path with the home directory as ~."""
    path, home = str(path), str(Path.home())
    return "~" + path[len(home) :] if path == home or path.startswith(home + "/") else path


_SCAN_FILES_LOCK = threading.Lock()
_SCAN_FILES_CACHE: dict[tuple[str, int], tuple[tuple, float, list[str]]] = {}
_NESTED_IGNORE_ROOTS: dict[str, tuple] = {}
_SCAN_FILES_TTL = 15.0


def _scan_files_fast(root: str, limit: int, *, include_dotfiles: bool = False, matcher=None) -> list[str] | None:
    """Fast recursive os.scandir walk using DirEntry d_type without extra stat() syscalls.

    When `matcher` is provided (an IgnoreMatcher from `waza._ignore`), skips gitignored dirs/files
    and returns None if a nested `.gitignore` is encountered so the caller can fall back to `git ls-files`.
    """
    files: list[str] = []
    stack: list[tuple[str, str]] = [(root, "")]
    while stack and len(files) < limit:
        cur, rel_prefix = stack.pop()
        subdirs: list[tuple[str, str]] = []
        fnames: list[str] = []
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    if name == ".git":
                        continue
                    if not include_dotfiles and name.startswith("."):
                        continue
                    rel = f"{rel_prefix}{name}"
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if name in _SKIP_DIRS:
                                continue
                            if matcher is not None and matcher.match_dir(name, rel):
                                continue
                            subdirs.append((entry.path, f"{rel}/"))
                        elif entry.is_file(follow_symlinks=False):
                            if matcher is not None:
                                if rel_prefix and name == ".gitignore":
                                    return None  # nested .gitignore -> let git ls-files handle exact scoping
                                if matcher.match_file(name, rel):
                                    continue
                            fnames.append(rel)
                    except OSError:
                        continue
        except OSError:
            continue
        fnames.sort()
        for f in fnames:
            files.append(f)
            if len(files) >= limit:
                break
        if len(files) < limit and subdirs:
            subdirs.sort(reverse=True)
            stack.extend(subdirs)
    return files


def _scan_workspace_files(root, limit=2000, *, force=False):
    from ._ignore import ignore_files_sig, load_matcher

    root_s = str(root)
    try:
        root_mtime = os.stat(root_s).st_mtime_ns
    except OSError:
        root_mtime = 0
    try:
        git_idx_mtime = os.stat(os.path.join(root_s, ".git", "index")).st_mtime_ns
    except OSError:
        git_idx_mtime = 0
    ign_sig = ignore_files_sig(root_s) if git_idx_mtime else ()
    sig = (root_mtime, git_idx_mtime, ign_sig)
    now = time.monotonic()
    cache_key = (root_s, limit)
    if not force:
        with _SCAN_FILES_LOCK:
            hit = _SCAN_FILES_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig and (now - hit[1]) < _SCAN_FILES_TTL:
            return list(hit[2])
    files: list[str] | None = None
    if git_idx_mtime:
        with _SCAN_FILES_LOCK:
            known_nested = _NESTED_IGNORE_ROOTS.get(root_s) == sig
        if not known_nested:
            matcher = load_matcher(root_s)
            if matcher is not None:
                files = _scan_files_fast(root_s, limit, include_dotfiles=True, matcher=matcher)
                if files is None:
                    with _SCAN_FILES_LOCK:
                        if len(_NESTED_IGNORE_ROOTS) >= 32:
                            _NESTED_IGNORE_ROOTS.clear()
                        _NESTED_IGNORE_ROOTS[root_s] = sig
        if files is None:
            from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

            if git_dir_is_suspicious(root_s) is None:
                try:
                    p = subprocess.run(
                        ["git", *SAFE_GIT_FLAGS, "ls-files", "--cached", "--others", "--exclude-standard"],
                        cwd=root_s,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=clean_env(),
                        timeout=0.4,
                    )
                    if p.returncode == 0:
                        files = [ln for ln in p.stdout.splitlines() if ln][:limit]
                except (OSError, subprocess.SubprocessError):
                    pass
    if not files:
        files = _scan_files_fast(root_s, limit) or []
    with _SCAN_FILES_LOCK:
        if len(_SCAN_FILES_CACHE) >= 32:
            _SCAN_FILES_CACHE.clear()
        _SCAN_FILES_CACHE[cache_key] = (sig, now, files)
    return list(files)


USAGE = """\
waza                      open the terminal UI
  waza --resume [ID]        resume the last (or a specific) saved session
  waza --worktree [NAME]    work in an isolated git worktree (.waza/worktrees/NAME)
  waza -p "task"            run one task; the answer goes to stdout
  waza --goal "goal"        work in rounds until a check shows the goal is met
  waza tools                the tools waza has made, most used first
  waza tools show NAME      a tool's source and tests
  waza tools test           re-run every tool's tests
  waza tools history [NAME] show the tool mutation journal (versions & retirements)
  waza tools rollback NAME [V]  restore a prior verified version of a tool
  waza tools approve NAME   approve a saved tool to run outside the sandbox
  waza tools rm NAME        retire a tool
  waza tools export NAME [PATH] [--force]  export a tool's source and tests to a .py file
  waza tools import PATH    verify a .py tool in a fresh sandboxed namespace and keep it
  waza mcp                  serve the namespace and the made tools over MCP (stdio)
  waza connect              the providers waza can use, and the ones it can add
  waza connect NAME [URL]   add a provider or custom OpenAI/Anthropic-compatible API endpoint
  waza disconnect NAME      forget a provider
  waza models               the models of the connected providers, as provider/model
  waza update [--check|-y]  check for new waza releases and upgrade

Code runs in a sandbox by default: it may write only in the working directory, the tools
directory and temp, with no network. --net allows the network; --no-sandbox turns it off."""

# Slash commands, typed in the terminal UI.
COMMANDS = {
    "/help": "list the commands",
    "/tools": "/tools [show|test|history|rollback|approve|rm|export|import]  inspect, test, roll back, approve, retire, export, or import made tools (0 tokens)",
    "/plan": "/plan [TASK|go|clear]  read-only planning mode before editing; /plan go executes the plan",
    "/review": "/review [BASE|--staged|PATH]  code review current git changes for bugs, edge cases, and security",
    "/commit": "/commit [-a|--all] [HINT]  draft a conventional commit message from git diff and commit on approval",
    "/init": "/init [--force] [WAZA.md|AGENTS.md]  inspect this repository and write project instructions",
    "/memory": "/memory [add|global|search|rm|clear]  persistent project & global memory across sessions (0 tokens)",
    "/mcp": "/mcp [list|tools [SERVER]|trust NAME|add [--global] NAME CMD...|rm NAME|reload]  external MCP servers callable from Python (0 tokens)",
    "/worktree": "/worktree [list|new [NAME]|switch NAME|rm NAME]  isolate work in a git worktree & branch (0 tokens)",
    "/usage": "tokens this session and all time, and how much code tasks take over time",
    "/cost": "estimated USD cost this session and all time, including prompt-cache savings",
    "/compact": "/compact [focus]  replace the conversation with a short note to free context; variables stay",
    "/goal": "/goal [GOAL|clear]  work in rounds until a check shows the goal is met; alone, carries on",
    "/swarm": "/swarm TASK  split a task into parts and run them as parallel sub-agents",
    "/py": "/py CODE  run Python directly in waza's live namespace (respects sandbox, 0 tokens)",
    "/vars": "/vars [NAME]  inspect live variables in waza's Python namespace (0 tokens)",
    "/jobs": "/jobs [cancel ID|all]  list or cancel background REPL jobs started with bg() (0 tokens)",
    "/model": "/model [provider/model] [effort]  list the models, switch (a new conversation), or set the effort",
    "/connect": "/connect [NAME|URL] [URL] [openai|anthropic]  add a provider or custom API endpoint + key",
    "/disconnect": "/disconnect NAME  forget a provider you connected",
    "/sandbox": "/sandbox [on|read-only|off|net|e2b|daytona|sync|pull]  manage local OS or cloud (E2B / Daytona) sandbox",
    "/permission": "/permission [ask|auto|bypass]  ask before code, auto-run, or bypass all checks; Shift+Tab cycles",
    "/code": "/code [N|fold|expand|list]  expand or fold Python code blocks (Ctrl+O expands latest)",
    "/theme": "/theme [NAME]  choose a color theme for the terminal UI (live preview in picker)",
    "/resume": "/resume [ID|last]  resume a saved session (messages, goal and Python namespace)",
    "/fork": "/fork [TITLE]  branch this conversation + live Python namespace into a new session",
    "/rename": "/rename TITLE  give this session a custom title for /resume and /search",
    "/search": "/search QUERY  full-text search across saved sessions and resume one",
    "/skills": "/skills [NAME|show NAME|off|list]  discover and activate SKILL.md agent skills",
    "/import": "/import [claude|codex|last|PATH]  import a Claude Code or Codex CLI session",
    "/learn": "/learn [now|auto on|auto off]  extract a tested tool on demand, or toggle automatic reflection",
    "/copy": "/copy [answer|code|#N]  copy latest answer or Python block to clipboard (Ctrl+Y copies answer)",
    "/share": "/share [answer|html [PATH]|gist]  copy shareable Q&A card, export standalone HTML, or create secret Gist",
    "/export": "/export [PATH]  export this conversation and code blocks to Markdown",
    "/pin": "/pin [NOTE|@file|rm N|clear]  pin context that survives /compact, /resume, and /fork",
    "/checkpoint": "/checkpoint [NAME]  save a named checkpoint of conversation, namespace, and git state",
    "/rewind": "/rewind [NAME|#N] [--files]  rewind conversation and namespace (and optionally git files) to a checkpoint",
    "/test": "/test [ARGS|--fix]  auto-detect and run project tests locally (0 tokens)",
    "/fix": "/fix [HINT]  send the last failed /test or !<cmd> output to waza to diagnose and fix",
    "/diff": "/diff [args]  show workspace git status and diff (0 tokens)",
    "/context": "inspect token breakdown across system, skills, messages, outputs and cache",
    "/perf": "live speed telemetry: TTFT, tok/s, prompt-cache hit rate, early cuts and speculative exec (0 tokens)",
    "/doctor": "diagnose TUI, sandbox, Python, providers, tools, skills, sessions and git (0 tokens)",
    "/update": "/update [check|now]  check for new waza releases and upgrade",
    "/retry": "/retry [NUDGE]  re-run the last prompt cleanly (optional extra instruction)",
    "/undo": "rewind the last user prompt and reply, keeping the earlier cache prefix",
    "/clear": "start a new conversation; variables and tools stay",
    "/exit": "quit",
}

_AT_MENTION_RE = re.compile(r"(?:^|(?<=\s))@([^\s@]+)")
_AT_RANGE_RE = re.compile(r"^(.+?):(\d+)(?:-(\d+))?$")
_SENSITIVE_NAMES = frozenset(
    {
        ".env",
        ".envrc",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "credentials",
        "credentials.json",
        "keys.json",
    }
)
_SENSITIVE_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})
_SAFE_ENV_EXAMPLES = frozenset({".env.example", ".env.sample", ".env.template"})
_MAX_ATTACH_FILE = 24_000
_MAX_ATTACH_TOTAL = 64_000


def _is_sensitive_path(path: Path) -> bool:
    name = path.name.lower()
    if name in _SAFE_ENV_EXAMPLES:
        return False
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    if path.suffix.lower() in _SENSITIVE_EXTS:
        return True
    from .sandbox import credential_paths

    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(cp) for cp in credential_paths())
    except OSError:
        return False


_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_ATTACH_IMAGES = 4


def _sniff_image_media_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _load_image_block(path: Path, label: str = "") -> tuple[dict | None, str | None]:
    """Read an image file safely (no symlinks, no secret dirs, magic-byte verified) into a canonical image block."""
    import base64

    try:
        if path.is_symlink():
            return None, f"refused symlink image {label or path.name}"
        if not path.is_file():
            return None, f"image not found: {label or path}"
    except OSError as e:
        return None, f"could not read image {label or path.name}: {e.strerror or e}"
    if _is_sensitive_path(path):
        return None, f"skipped sensitive file {label or path.name}"
    try:
        st = path.stat()
        if st.st_size == 0:
            return None, f"image is empty: {label or path.name}"
        if st.st_size > _MAX_IMAGE_BYTES:
            mb = st.st_size / (1024 * 1024)
            return None, f"image too large ({mb:.1f} MB > 5 MB limit): {label or path.name}"
        raw = path.read_bytes()
    except OSError as e:
        return None, f"could not read image {label or path.name}: {e}"
    mt = _sniff_image_media_type(raw)
    if mt is None:
        return None, f"unsupported or corrupt image file: {label or path.name} (supported: png, jpg, webp, gif)"
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode("ascii")},
        "_label": label or path.name,
        "_bytes": len(raw),
    }, None


def _read_clipboard_image() -> tuple[dict | None, str | None]:
    """Read a PNG image from the OS clipboard (macOS pngpaste/osascript or Linux wl-paste/xclip)."""
    import base64
    import shutil
    import subprocess
    import tempfile

    raw: bytes | None = None
    if sys.platform == "darwin":
        if shutil.which("pngpaste"):
            try:
                cp = subprocess.run(["pngpaste", "-"], capture_output=True, timeout=5)
                if cp.returncode == 0 and cp.stdout:
                    raw = cp.stdout
            except (OSError, subprocess.SubprocessError):
                pass
        if raw is None and shutil.which("osascript"):
            with tempfile.TemporaryDirectory(prefix="waza-clip-") as td:
                tmp = Path(td) / "clip.png"
                script = (
                    f'set f to open for access POSIX file "{tmp}" with write permission\n'
                    "try\n"
                    "  set d to the clipboard as «class PNGf»\n"
                    "  write d to f\n"
                    "  close access f\n"
                    "on error\n"
                    "  close access f\n"
                    "  error number -1\n"
                    "end try"
                )
                try:
                    cp = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
                    if cp.returncode == 0 and tmp.is_file():
                        raw = tmp.read_bytes()
                except (OSError, subprocess.SubprocessError):
                    pass
    else:
        for cmd in (["wl-paste", "--no-newline", "--type", "image/png"], ["xclip", "-selection", "clipboard", "-t", "image/png", "-o"]):
            if shutil.which(cmd[0]):
                try:
                    cp = subprocess.run(cmd, capture_output=True, timeout=5)
                    if cp.returncode == 0 and cp.stdout:
                        raw = cp.stdout
                        break
                except (OSError, subprocess.SubprocessError):
                    pass
    if not raw:
        return None, "no image found in clipboard (copy a screenshot first, drag an image path, or use @image.png)"
    if len(raw) > _MAX_IMAGE_BYTES:
        return None, f"clipboard image too large ({len(raw) / (1024 * 1024):.1f} MB > 5 MB limit)"
    mt = _sniff_image_media_type(raw)
    if mt is None:
        return None, "clipboard data is not a recognized PNG/JPEG/WEBP/GIF image"
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode("ascii")},
        "_label": "clipboard.png",
        "_bytes": len(raw),
    }, None


def _read_clipboard_text() -> str | None:
    """Read plain text from the OS clipboard (used when Ctrl+V has text instead of an image)."""
    import shutil
    import subprocess

    cmds = (
        [["pbpaste"]]
        if sys.platform == "darwin"
        else [["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"], ["xsel", "--clipboard", "--output"]]
    )
    for cmd in cmds:
        if shutil.which(cmd[0]):
            try:
                cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3)
                if cp.returncode == 0 and cp.stdout:
                    return cp.stdout
            except (OSError, subprocess.SubprocessError):
                pass
    return None


def _read_clipboard_paste() -> tuple[str, dict | str | None, str | None]:
    """Read an image or text from the clipboard without spawning pbpaste twice.

    Returns ("image", block, None), ("text", text, None), or ("empty", None, error_message).
    """
    import shutil

    checked_text = False
    if sys.platform == "darwin" and not shutil.which("pngpaste"):
        checked_text = True
        clip_text = _read_clipboard_text()
        if clip_text:
            return "text", clip_text, None
    blk, err = _read_clipboard_image()
    if blk is not None:
        return "image", blk, None
    if not checked_text:
        clip_text = _read_clipboard_text()
        if clip_text:
            return "text", clip_text, None
    return "empty", None, err


_DRAGGED_IMAGE_RE = re.compile(
    r"""(?P<quoted>['"]([^'"]+\.(?:png|jpe?g|webp|gif))['"])"""
    r"""|(?P<uri>file://[^\s'"]+\.(?:png|jpe?g|webp|gif))"""
    r"""|(?P<bare>(?:~/|/|(?:\.\.?/)|(?:[^\s'"\\@]|\\.)+/)(?:[^\s'"\\@]|\\.)+\.(?:png|jpe?g|webp|gif))""",
    re.IGNORECASE,
)


def _extract_pasted_image_paths(
    text: str,
    cwd: Path,
    *,
    existing_count: int = 0,
    seen_paths: set[str] | None = None,
) -> tuple[str, list[dict], list[str], list[str]]:
    """Attach image files dragged or pasted into the terminal (quoted, backslash-escaped, file://, or path-prefixed).

    A prompt made only of path tokens (the drag-and-drop case) has them attached and replaced by a default
    instruction. In a prompt with prose, only a whole-token absolute path in the form a terminal pastes it
    (quoted, backslash-escaped, or file://) is attached, and the text is returned exactly as typed.
    """
    from urllib.parse import unquote, urlparse

    if not text:
        return text, [], [], []
    # Skip @mention tokens already handled by the @file scanner.
    matches = [m for m in _DRAGGED_IMAGE_RE.finditer(text) if not (m.start() > 0 and text[m.start() - 1] == "@")]
    if not matches:
        return text, [], [], []
    rest, cursor = [], 0
    for m in matches:
        rest.append(text[cursor : m.start()])
        cursor = m.end()
    rest.append(text[cursor:])
    paths_only = not "".join(rest).strip()

    images: list[dict] = []
    labels: list[str] = []
    warnings: list[str] = []
    seen = set(seen_paths) if seen_paths else set()
    handled = 0

    for m in matches:
        start, end = m.span()
        if m.group("quoted"):
            raw_path = m.group(2)
        elif m.group("uri"):
            raw_path = unquote(urlparse(m.group("uri")).path)
        else:
            raw_path = re.sub(r"\\(.)", r"\1", m.group("bare"))
        if not raw_path:
            continue
        if not paths_only:
            whole_token = (start == 0 or text[start - 1].isspace()) and (end == len(text) or text[end].isspace())
            pasted_form = bool(m.group("quoted") or m.group("uri") or "\\" in m.group("bare"))
            if not (whole_token and pasted_form and raw_path.startswith(("/", "~/"))):
                continue
        try:
            p = Path(raw_path).expanduser()
            if not p.is_absolute():
                p = cwd / p
            if not p.exists() and not p.is_symlink():
                continue
            norm_key = str(p.resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if norm_key in seen:
            handled += 1
            continue
        seen.add(norm_key)
        if existing_count + len(images) >= _MAX_ATTACH_IMAGES:
            warnings.append(f"image limit ({_MAX_ATTACH_IMAGES}) reached; skipped {p.name}")
            continue
        blk, err = _load_image_block(p, label=p.name)
        if err:
            warnings.append(err)
            continue
        if blk is not None:
            images.append(blk)
            labels.append(f"{p.name} (image)")
            handled += 1

    if not images:
        return text, [], [], warnings
    if not paths_only or handled < len(matches):
        return text, images, labels, warnings
    return ("Inspect the attached image." if len(images) == 1 else "Inspect the attached images."), images, labels, warnings


def _is_regular_file(path: Path) -> bool:
    """Path.is_file(), except that an error other than "no such file" raises instead of reading as False.

    Up to 3.13, Path.is_file() raised PermissionError for a file in an unreadable directory; 3.14 returns False for
    every OSError, which would drop such a mention silently instead of warning about it. ENAMETOOLONG counts as missing
    so a long @word in prose doesn't warn."""
    import errno
    import stat

    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError as e:
        if e.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP, errno.ENAMETOOLONG):
            return False
        raise
    except ValueError:  # embedded NUL
        return False


def expand_at_mentions_full(text, cwd=None, *, existing_images: int = 0, detect_dragged: bool = True):
    """Resolve workspace `@path`, `@path:start-end`, `@image.png`, and dragged/pasted image paths.

    detect_dragged=False skips the dragged-image scan (for prompts waza builds from diffs, test output, or plans).
    Returns (expanded_text, attached_labels, warnings, image_blocks).
    """
    if not text:
        return text, [], [], []
    root = Path(cwd or Path.cwd()).resolve()
    attached: list[tuple[str, str]] = []
    attached_images: list[dict] = []
    seen_image_paths: set[str] = set()
    image_labels: list[str] = []
    warnings: list[str] = []
    seen: set[tuple[str, tuple[int, int] | None]] = set()
    budget_left = _MAX_ATTACH_TOTAL

    if "@" in text:
        for m in _AT_MENTION_RE.finditer(text):
            raw = m.group(1)
            cand = raw
            line_range: tuple[int, int] | None = None

            def _resolve_candidate(tok):
                rm = _AT_RANGE_RE.match(tok)
                if rm:
                    p_str = rm.group(1)
                    s = max(1, int(rm.group(2)))
                    e = max(s, int(rm.group(3))) if rm.group(3) else s
                    return p_str, (s, e)
                return tok, None

            rel_str, line_range = _resolve_candidate(cand)
            try:
                raw_target = root / rel_str
                target = raw_target.resolve()
                if not _is_regular_file(target):
                    trimmed = cand.rstrip(",.;:)]?!")
                    if trimmed and trimmed != cand:
                        rel_str, line_range = _resolve_candidate(trimmed)
                        raw_target = root / rel_str
                        target = raw_target.resolve()
                if not _is_regular_file(target):
                    continue
                symlinked = raw_target.is_symlink()
            except (OSError, RuntimeError, ValueError) as e:  # e.g. a mention inside an unreadable directory
                warnings.append(f"cannot read @{rel_str}: {getattr(e, 'strerror', None) or e}")
                continue
            if symlinked and raw_target.suffix.lower() in _IMAGE_EXTS:
                warnings.append(f"refused symlink image @{rel_str}")
                continue
            try:
                rel_path = target.relative_to(root).as_posix()
            except ValueError:
                continue
            key = (rel_path, line_range)
            if key in seen:
                continue
            seen.add(key)
            if _is_sensitive_path(target):
                warnings.append(f"skipped sensitive file @{rel_path} (use read() in Python explicitly if needed)")
                continue
            if line_range is None and target.suffix.lower() in _IMAGE_EXTS:
                if existing_images + len(attached_images) >= _MAX_ATTACH_IMAGES:
                    warnings.append(f"image limit ({_MAX_ATTACH_IMAGES}) reached; skipped @{rel_path}")
                    continue
                blk, err = _load_image_block(raw_target, label=rel_path)
                if err:
                    warnings.append(err)
                elif blk is not None:
                    attached_images.append(blk)
                    seen_image_paths.add(str(target))
                    image_labels.append(f"{rel_path} (image)")
                continue
            cap = min(_MAX_ATTACH_FILE, budget_left)
            if cap <= 0:
                warnings.append(f"attachment budget full; skipped @{rel_path}")
                continue
            try:
                with open(target, "rb") as f:
                    head = f.read(8192)
                    if b"\x00" in head:
                        warnings.append(f"skipped binary file @{rel_path}")
                        continue
                    if line_range is None:
                        max_bytes = cap * 4 + 1
                        rest = f.read(max(0, max_bytes - len(head)))
                        raw_bytes = head + rest
                    else:
                        # Stream-bounded read for @file:start-end so multi-GB files never exhaust RAM.
                        rest = f.read(max(0, 2_000_000 - len(head)))
                        raw_bytes = head + rest
            except OSError:
                continue
            content = raw_bytes.decode("utf-8", errors="replace")
            header = rel_path
            if line_range is not None:
                s, e = line_range
                lines = content.splitlines()
                sliced = lines[s - 1 : e]
                content = "\n".join(sliced)
                header = f"{rel_path} (lines {s}-{min(e, len(lines))})"
            if len(content) > cap:
                content = content[:cap].rstrip() + f"\n... [truncated at {cap} chars]"
            budget_left -= len(content)
            attached.append((header, content))

    text_after_imgs = text
    if detect_dragged:
        text_after_imgs, dragged_imgs, dragged_labels, dragged_warns = _extract_pasted_image_paths(
            text, root, existing_count=existing_images + len(attached_images), seen_paths=seen_image_paths
        )
        attached_images.extend(dragged_imgs)
        image_labels.extend(dragged_labels)
        warnings.extend(dragged_warns)

    labels = [hdr for hdr, _ in attached] + image_labels
    if not attached:
        return text_after_imgs, labels, warnings, attached_images
    blocks = [f"--- {hdr} ---\n{body}" for hdr, body in attached]
    expanded = f"{text_after_imgs}\n\n<attached_files>\n" + "\n\n".join(blocks) + "\n</attached_files>"
    return expanded, labels, warnings, attached_images


def expand_at_mentions(text, cwd=None):
    """Resolve workspace `@path` and `@path:start-end` mentions into an `<attached_files>` block.

    Returns (expanded_text, attached_labels, warnings). Skips missing paths, paths outside cwd,
    binary files, and sensitive secret files (.env, private keys).
    """
    expanded, labels, warnings, _ = expand_at_mentions_full(text, cwd=cwd, detect_dragged=False)  # images are dropped here
    return expanded, labels, warnings

SWARM = (
    "{task}\n\n"
    "Split this into independent parts and run them in parallel with swarm([...]), one self-contained task string "
    "per part: each sub-agent starts with an empty namespace and sees only its own string. Then combine their answers."
)


def k(n):
    if n < 1000:
        return str(n)
    return f"{n / 1000:.1f}k" if n < 1_000_000 else f"{n / 1_000_000:.2f}M"


def compacted(info):
    """One line about a compaction."""
    sizes = f"{k(info['before'])} → {k(info['after'])} tokens"
    if info["how"] == "trimmed":
        return f"trimmed old outputs: {sizes}; the full text is in `transcript`"
    if info["how"] == "list":
        return f"compacted without a note (writing one failed): {sizes}; earlier turns are in `transcript`"
    return f"compacted the conversation: {sizes}; earlier turns are in `transcript`"


GOAL_ROUNDS = 10


def goal_line(data):
    """One line about a goal's progress, and whether it is good news."""
    n, status = data["round"], data["status"]
    if status == "met":
        return f"goal met in round {n}", True
    if status == "not met":
        left = data.get("detail", "").strip().splitlines() or [""]
        return f"goal, round {n}: not met yet; left: {left[0][:160]}", False
    return f"goal, round {n}: {status}", False


def footer(r, seconds=None):
    parts = [f"{r.turns} turns"]
    if r.actions:
        parts.append(f"{r.actions} block{'s' if r.actions != 1 else ''}")
    if seconds is not None:
        parts.append(f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {int(seconds % 60)}s")
    ttft = getattr(r, "ttft", None)
    if isinstance(ttft, (int, float)) and ttft > 0:
        parts.append(f"{int(round(ttft * 1000))}ms ttft" if ttft < 1.0 else f"{ttft:.1f}s ttft")
    tok_s = getattr(r, "tok_s", None)
    if isinstance(tok_s, (int, float)) and tok_s >= 1.0:
        parts.append(f"{int(round(tok_s))} tok/s")
    early_cuts = getattr(r, "early_cuts", 0) or 0
    if early_cuts:
        parts.append(f"cut×{early_cuts}" if early_cuts > 1 else "early cut")
    if r.used:
        parts.append("used " + ", ".join(r.used))
    if r.made:
        parts.append("made " + ", ".join(r.made))
    if r.retired:
        parts.append("retired " + ", ".join(r.retired))
    if r.usage.get("in"):
        c_tok = r.usage.get("cached", 0)
        if c_tok:
            pct = min(100, int(round(100 * c_tok / r.usage["in"])))
            cached = f" ({k(c_tok)} · {pct}% cached)"
        else:
            cached = ""
        parts.append(f"{k(r.usage['in'])} in{cached}, {k(r.usage.get('out', 0))} out")
    return " · ".join(parts)


PERMISSIONS = ("ask", "auto", "bypass")


class Ui:
    """Plain line mode: for pipes, scripts and --plain."""

    def __init__(self, stream):
        self.f, self.tty = stream, stream.isatty()
        self.permission = "ask"
        try:
            self.interactive = bool(sys.stdin and sys.stdin.isatty())  # someone to ask
        except ValueError:
            self.interactive = False
        if self.tty:
            try:
                import readline  # noqa: F401  line editing and history for input()
            except ImportError:
                pass

    @property
    def always(self):
        return self.permission in ("auto", "bypass")

    @always.setter
    def always(self, value):
        if value:
            if self.permission == "ask":
                self.permission = "auto"
        else:
            self.permission = "ask"

    def say(self, text, color=None):
        if color and self.tty:
            text = f"\033[{color}m{text}\033[0m"
        print(text, file=self.f, flush=True)

    def dim(self, text):
        self.say(text, "2")

    def warn(self, text):
        self.say(text, "33")

    def banner(self, agent):
        made = len(agent.session.made)
        self.dim(
            f"waza {__version__} · {agent.model.name} · {made} made tools in {agent.session.home} · {sandbox_label(agent)} · /help"
        )
        from . import updater

        upd = updater.cached_update()
        if upd is not None:
            self.dim(f"update available: waza {upd['current']} → {upd['latest']} · run /update")

    def notify_update(self, info, *, silent=False):
        if info and not silent:
            self.dim(f"update available: waza {info['current']} → {info['latest']} · run /update")

    def start_update_check(self):
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return
        from . import updater

        updater.check_async(lambda info: self.notify_update(info, silent=bool(info.get("from_cache"))))

    def read(self):
        return input("› ")

    def secret(self, prompt):
        """A line typed without echo, such as an API key; empty at end of input."""
        if sys.stdin.isatty():
            import getpass

            try:
                return getpass.getpass(prompt)
            except (EOFError, KeyboardInterrupt):
                return ""
        return self.line(prompt)

    def line(self, prompt, *, default: str = ""):
        self.f.write(prompt)
        self.f.flush()
        raw = sys.stdin.readline().strip()
        return raw if raw else default

    def event(self, kind, data):
        if kind == "action":
            from .agent import BLOCK, extract

            prose = BLOCK.sub("", data).strip()
            if prose:
                self.dim(prose)
            self.say("\n".join("│ " + line for line in extract(data).splitlines()), "36")
        elif kind == "output":
            lines = data.splitlines()
            self.dim("\n".join(lines[:30]) + (f"\n… {len(lines) - 30} more lines" if len(lines) > 30 else ""))
        elif kind == "answer":
            self.say(data if isinstance(data, str) else repr(data))
        elif kind == "note":
            self.dim(str(data))
        elif kind == "made":
            self.say(f"+ made tool {data}", "32")
        elif kind == "learn":
            self.dim("· looking for something worth keeping as a tool")
        elif kind == "learn_hint":
            self.dim("· tip: recurring work detected — run /learn to turn it into a tested tool (/learn auto on)")
        elif kind == "goal":
            line, good = goal_line(data)
            self.say(line, "32") if good else self.dim(line)
        elif kind == "compacting":
            self.dim("· compacting the conversation")
        elif kind == "compact":
            self.dim(compacted(data))

    def confirm(self, code):
        if self.always:
            return True
        self.f.write("run this block? [Y/n/a] ")
        self.f.flush()
        line = sys.stdin.readline()
        if not line:  # end of input is not a yes
            return False
        answer = line.strip().lower()
        self.always = answer == "a"
        return answer in ("", "y", "yes", "a")


class JsonUi:
    """--json: every event as one JSON line on stdout, for programs that drive waza."""

    def __init__(self):
        self.permission = "auto"
        self.interactive = False

    @property
    def always(self):
        return self.permission in ("auto", "bypass")

    @always.setter
    def always(self, value):
        if value:
            if self.permission == "ask":
                self.permission = "auto"
        else:
            self.permission = "ask"

    def emit(self, record):
        print(json.dumps(record, default=repr), flush=True)

    def event(self, kind, data):
        self.emit({"event": kind, "data": data})

    def say(self, text):
        self.emit({"event": "message", "data": text})

    dim = warn = say

    def confirm(self, code):
        return True  # --json runs blocks without asking

    def secret(self, prompt):
        return ""  # nobody to ask

    line = secret


def result_record(r):
    fields = ("answer", "completed", "turns", "actions", "lines", "made", "used", "retired", "usage")
    return {"event": "result", **{f: getattr(r, f) for f in fields}}


# --- chat and slash commands ----------------------------------------------------------------


@contextmanager
def _busy(ui):
    setter = getattr(ui, "set_busy", None)
    if callable(setter):
        setter(True)
    try:
        yield
    finally:
        if callable(setter):
            setter(False)


_NET_BLOCK_DIRECT_RE = re.compile(
    r"temporary failure in name resolution|nodename nor servname provided|could not resolve host|failed to resolve|name or service not known",
    re.I,
)
_NET_BLOCK_PERM_RE = re.compile(r"operation not permitted|errno 1\b|eperm\b", re.I)
_NET_BLOCK_CTX_RE = re.compile(
    r"urlopen|urllib|http://|https://|socket|connect|curl|wget|requests|httpx|gaierror|urlerror|connectionerror|dns|proxy",
    re.I,
)


def looks_like_sandbox_net_block(text: str) -> bool:
    """Return True when Python/shell output strongly indicates OS sandbox network denial."""
    s = str(text or "")
    if not s:
        return False
    if _NET_BLOCK_DIRECT_RE.search(s):
        return True
    return bool(_NET_BLOCK_PERM_RE.search(s) and _NET_BLOCK_CTX_RE.search(s))


_READONLY_MUTATING_FUNCS = frozenset({"write", "edit", "edit_many", "make_tool"})
_READONLY_MUTATING_ATTRS = frozenset({"write_text", "write_bytes", "unlink", "rmdir", "rmtree", "rename", "mkdir", "makedirs", "touch"})
_READONLY_OS_SHUTIL_MUTATING = frozenset(
    {"remove", "replace", "unlink", "rename", "renames", "mkdir", "makedirs", "rmdir", "removedirs", "chmod", "chown", "truncate", "symlink", "link", "copy", "copy2", "copyfile", "copytree", "move", "rmtree"}
)
_READONLY_SH_QUOTES_RE = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_READONLY_MUTATING_SH_RE = re.compile(
    r"(?:^|[;&|]\s*)"
    r"(?:rm|mv|cp|touch|mkdir|rmdir|chmod|chown|install|tee|truncate|dd|"
    r"sed\s+-i|perl\s+-[^\n]*i|"
    r"git(?:\s+-C\s+\S+|\s+--git-dir(?:=\S+|\s+\S+))*\s+"
    r"(?:add|commit|checkout|switch|reset|clean|apply|rm|mv|push|merge|rebase|cherry-pick|stash(?:\s+(?:push|pop|drop|apply))?))\b"
    r"|(?:[0-9]*)(?:>>?)\s*(?!&\d+\b|/dev/null\b)",
    re.I | re.M,
)


def _code_looks_mutating(code: str) -> bool:
    """AST + shell check blocking workspace writes during read-only /plan and /review without restarting the worker."""
    import ast

    def _mode_is_write(node: ast.Call, pos_idx: int) -> bool:
        mode_node = node.args[pos_idx] if len(node.args) > pos_idx else next(
            (kw.value for kw in node.keywords if kw.arg == "mode"), None
        )
        return isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str) and any(
            ch in mode_node.value for ch in ("w", "a", "x", "+")
        )

    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name):
                if fn.id in _READONLY_MUTATING_FUNCS:
                    return True
                if fn.id == "sh":
                    arg0 = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "cmd"), None)
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        unquoted = _READONLY_SH_QUOTES_RE.sub(" ", arg0.value)
                        if _READONLY_MUTATING_SH_RE.search(unquoted):
                            return True
                if fn.id == "open" and _mode_is_write(node, 1):
                    return True
            elif isinstance(fn, ast.Attribute):
                if fn.attr in _READONLY_MUTATING_ATTRS:
                    return True
                if fn.attr == "open":
                    if _mode_is_write(node, 0) or _mode_is_write(node, 1):
                        return True
                    if isinstance(fn.value, ast.Name) and fn.value.id == "os":
                        return True
                if isinstance(fn.value, ast.Name) and fn.value.id in ("os", "shutil", "pathlib") and fn.attr in _READONLY_OS_SHUTIL_MUTATING:
                    return True
                if isinstance(fn.value, ast.Name) and fn.value.id == "subprocess" and fn.attr in ("run", "Popen", "call", "check_call", "check_output"):
                    return True
    return False


def sandbox_description(agent, permission: str = "ask") -> tuple[str, str, bool]:
    """Return (short_label, long_description, is_sandboxed) consistently across nsh and Classic TUI."""
    if permission == "bypass":
        return "no sandbox", "not sandboxed (bypass mode — full host permissions)", False
    pol = agent.policy if agent.policy is not None else getattr(agent, "_saved_policy", None)
    if pol is None:
        return "no sandbox", "not sandboxed (full host permissions)", False
    if getattr(pol, "is_remote", False):
        cname = "E2B" if pol.provider == "e2b" else "Daytona"
        sid = getattr(agent.session, "sandbox_id", "")
        tmpl = f" · {pol.template}" if pol.template else ""
        desc = f"{cname} cloud sandbox{tmpl}" + (f" · {sid[:12]}" if sid else "")
    else:
        net = "network allowed" if pol.network else "no network"
        if getattr(pol, "read_only", False):
            scope = "read-only (temp only)"
        elif not pol.write:
            scope = "temp only"
        elif len(pol.write) <= 2:
            scope = "workspace + tools" if len(pol.write) == 2 else tilde(pol.write[0])
        else:
            scope = f"workspace + {len(pol.write) - 1} dirs"
        desc = f"sandboxed · {scope} · {net}"
    label = pol.label() if agent.policy is None else sandbox_label(agent)
    return label, desc, True


def run_task(agent, ui, task, *, readonly: bool = False, images: list[dict] | None = None, detect_images: bool = True):
    if isinstance(agent.model, models.Unconnected):  # nothing to ask yet: say how to get a model
        ui.warn(waiting_line(agent.model))
        return None
    if hasattr(ui, "clear_prediction"):
        ui.clear_prediction()
    if not sync_permission(agent, ui):
        return None
    agent.last_task = task
    taker = getattr(ui, "take_staged_images", None)
    staged_images = taker() if callable(taker) else []
    pre_count = len(staged_images)
    prompt, attached, warnings, mention_images = expand_at_mentions_full(
        task, existing_images=pre_count, detect_dragged=detect_images
    )
    # /retry reuses these options only while last_task is still this prompt (not after /resume, /undo, /clear).
    agent._last_task_opts = ({task.strip(), prompt.strip()}, bool(readonly), bool(detect_images))
    all_images: list[dict] = []
    seen_img_keys: set[tuple[str, str]] = set()
    for blk in [*staged_images, *(images or []), *mention_images]:
        src = blk.get("source") if isinstance(blk, dict) else None
        key = (str(src.get("media_type") or ""), str(src.get("data") or "")) if isinstance(src, dict) else ("", "")
        if key[1] and key in seen_img_keys:
            continue
        if key[1]:
            seen_img_keys.add(key)
        all_images.append(blk)
        if len(all_images) >= _MAX_ATTACH_IMAGES:
            break
    if staged_images:
        attached = [*(f"{img.get('_label', 'image')} (image)" for img in staged_images), *attached]
    for w in warnings:
        ui.warn(w)
    if attached:
        ui.dim(f"attached {len(attached)} file{'s' if len(attached) != 1 else ''}: {', '.join(attached)}")
    before_msgs = len(agent.messages)
    before_say = getattr(agent, "_say_count", 0)
    start = time.monotonic()
    orig_confirm = agent.confirm
    if readonly:
        # Enforce read-only without restarting the sandbox worker (preserving live variables & prompt cache).
        def _ro_confirm(code, _orig=orig_confirm):
            if _code_looks_mutating(code):
                ui.warn("blocked workspace write in read-only mode")
                return False
            return _orig(code) if callable(_orig) else True

        agent.confirm = _ro_confirm
    try:
        with _busy(ui):
            r = agent.run(prompt, images=all_images or None, raw=task)
    except KeyboardInterrupt:
        agent._last_task_recorded = len(agent.messages) > before_msgs or getattr(agent, "_say_count", 0) > before_say
        ui.warn("interrupted — run /retry to try again")
        return None
    except Exception as e:
        agent._last_task_recorded = len(agent.messages) > before_msgs or getattr(agent, "_say_count", 0) > before_say
        ui.warn(f"error: {type(e).__name__}: {e}{connect_hint(agent.model, e)}")
        return None
    finally:
        if readonly:
            agent.confirm = orig_confirm
    agent._last_task_recorded = len(agent.messages) > before_msgs or getattr(agent, "_say_count", 0) > before_say
    if r.actions > 0:
        for fn_name in ("refresh_files", "refresh_subs"):
            fn = getattr(ui, fn_name, None)
            if callable(fn):
                fn()
    if not r.completed:
        ui.warn(f"stopped after {r.turns} turns without an answer")
    getattr(ui, "footer", ui.dim)(footer(r, time.monotonic() - start))
    if r.completed and r.answer and hasattr(ui, "start_predict"):
        ui.start_predict(agent, task, r.answer)
    return r


def help_text():
    rows = []
    for cmd, text in COMMANDS.items():
        form, _, desc = text.partition("  ") if text.startswith(cmd) else (cmd, "", text)
        rows.append(f"{form:23}  {desc}")  # a longer form still gets two spaces before its description
    rows.append(f"{'!<cmd>':23}  run a shell command directly in the workspace (0 tokens)")
    return "\n".join(rows)


def goal_cmd(agent, ui, arg):
    g = agent.goal
    if arg.strip().lower() == "clear":
        cleared = agent.clear_goal()
        if hasattr(ui, "push_status"):
            ui.push_status()
        return ui.say("goal cleared" if cleared else "no goal to clear")
    if not arg and g is None:
        return ui.say("no goal yet; /goal GOAL sets one and starts on it")
    if not arg and g.met:
        return ui.say(f"goal met in round {g.rounds}: {g.text}\n{g.evidence}")
    if isinstance(agent.model, models.Unconnected):
        return ui.warn(waiting_line(agent.model))
    if not sync_permission(agent, ui):
        return
    try:
        with _busy(ui):
            g = agent.pursue(arg or None, rounds=GOAL_ROUNDS)
    except KeyboardInterrupt:
        if hasattr(ui, "push_status"):
            ui.push_status()
        return ui.warn("goal paused; /goal carries on, /goal clear drops it")
    except Exception as e:
        if hasattr(ui, "push_status"):
            ui.push_status()
        return ui.warn(f"goal stopped: {type(e).__name__}: {e}")
    if hasattr(ui, "push_status"):
        ui.push_status()
    if not g.met and agent.goal is not None:
        ui.warn(f"goal not met after {g.rounds} rounds; /goal carries on, /goal clear drops it")


def sandbox_label(agent):
    return agent.policy.label() if agent.policy else "no sandbox"


_SANDBOX_USAGE = "  usage: /sandbox [on | read-only | off | net on | net off | e2b [TEMPLATE] | daytona [SNAPSHOT]]"


def sandbox_status(agent):
    p = agent.policy
    if p is None:
        return (
            "sandbox: off; code runs in waza's own process, with your permissions\n"
            + _SANDBOX_USAGE
        )
    if getattr(p, "is_remote", False):
        name = "E2B" if p.provider == "e2b" else "Daytona"
        sid = getattr(agent.session, "sandbox_id", "") or "(starts on first code block)"
        tmpl = f"\n  template: {p.template}" if p.template else ""
        url = f"\n  endpoint: {p.api_url}" if p.api_url else ""
        return (
            f"sandbox: {name} cloud sandbox ({sid}){tmpl}{url}\n"
            "  namespace: persistent remote Python interpreter; made tools sync back to local ~/.waza/tools\n"
            "  files: /sandbox sync [PATH] uploads workspace · /sandbox pull <REMOTE> [LOCAL] downloads\n"
            + _SANDBOX_USAGE
        )
    dirs = ", ".join(str(d) for d in p.write) or ("(read-only — workspace writes blocked)" if getattr(p, "read_only", False) else "(none)")
    net = "network allowed" if p.network else "no network"
    mode = "read-only" if getattr(p, "read_only", False) else "on"
    python = f"\n  python: {agent.python}" if agent.python else ""
    return (
        f"sandbox: {mode}, {net}\n  writes: {dirs}, temp{python}\n"
        "  hidden: credential stores such as ~/.ssh and ~/.aws; API keys are not in its environment\n"
        + _SANDBOX_USAGE
    )


def sandbox_picker(agent, ui):
    """/sandbox in the terminal UI: interactive picker for local OS and cloud (E2B / Daytona) sandboxes."""
    from .cloud_sandbox import provider_status

    sync_permission(agent, ui)
    p = agent.policy
    if p is None:
        current = "off"
    elif getattr(p, "is_remote", False):
        current = p.provider
    elif getattr(p, "read_only", False):
        current = "read-only"
    else:
        current = "local net" if p.network else "local nonet"
    e2b_st = provider_status("e2b")
    dt_st = provider_status("daytona")
    options = [
        {"title": "sandbox (no network)", "value": "local nonet", "group": "local", "mark": "●" if current == "local nonet" else " ", "note": "OS sandbox, network blocked"},
        {"title": "sandbox + net", "value": "local net", "group": "local", "mark": "●" if current == "local net" else " ", "note": "OS sandbox with network access"},
        {"title": "sandbox (read-only)", "value": "read-only", "group": "local", "mark": "●" if current == "read-only" else " ", "note": "OS-enforced read-only workspace"},
        {"title": "e2b (cloud)", "value": "e2b", "group": "cloud", "mark": "●" if current == "e2b" else " ", "note": f"E2B microVM · {e2b_st['summary']}"},
        {"title": "daytona (cloud)", "value": "daytona", "group": "cloud", "mark": "●" if current == "daytona" else " ", "note": f"Daytona workspace · {dt_st['summary']}"},
        {"title": "off (no sandbox)", "value": "off", "group": "host", "mark": "●" if current == "off" else " ", "note": "full host permissions"},
    ]
    picked = ui.pick("sandbox", options, current=current, hint=lambda _: "enter apply · esc back")
    if picked is not None:
        sandbox_cmd(agent, ui, picked[1]["value"])


def _safe_default_policy(Policy, home, ui, *, network=False, read_only=False, extra_write=()):
    try:
        return Policy.default(home, network=network, read_only=read_only, extra_write=extra_write)
    except ValueError as e:
        kept = []
        for d in extra_write or ():
            try:
                kept.append(Policy.validate_extra_dir(d))
            except ValueError:
                pass
        ui.warn(f"dropped unavailable --add-dir entry: {e}")
        return Policy.default(home, network=network, read_only=read_only, extra_write=kept)


def sandbox_cmd(agent, ui, arg):
    from .sandbox import Policy, backend

    sync_permission(agent, ui)
    raw_parts = arg.split()
    words = [w.lower() for w in raw_parts]
    current = agent.policy
    saved = getattr(agent, "_saved_policy", None)
    if not words:
        return ui.say(sandbox_status(agent))
    if words[0] == "sync":
        if not hasattr(agent.session, "sync_to_sandbox"):
            return ui.warn("/sandbox sync applies only to cloud sandboxes (/sandbox e2b or /sandbox daytona)")
        target = raw_parts[1] if len(raw_parts) > 1 else "."
        try:
            with _busy(ui):
                n, skipped = agent.session.sync_to_sandbox(target)
        except Exception as e:
            return ui.warn(f"sync failed: {type(e).__name__}: {e}")
        msg = f"synced {n} file{'s' if n != 1 else ''} to {current.provider} sandbox ({agent.session.remote_workdir})"
        if skipped:
            msg += f" · skipped {len(skipped)} ({', '.join(skipped[:3])}{'…' if len(skipped) > 3 else ''})"
        return ui.say(msg)
    if words[0] == "pull":
        if not hasattr(agent.session, "sync_from_sandbox"):
            return ui.warn("/sandbox pull applies only to cloud sandboxes (/sandbox e2b or /sandbox daytona)")
        if len(raw_parts) < 2:
            return ui.warn("usage: /sandbox pull <REMOTE_PATH> [LOCAL_PATH]")
        local_dst = raw_parts[2] if len(raw_parts) > 2 else None
        try:
            with _busy(ui):
                saved_path = agent.session.sync_from_sandbox(raw_parts[1], local_dst)
        except Exception as e:
            return ui.warn(f"pull failed: {type(e).__name__}: {e}")
        return ui.say(f"downloaded {raw_parts[1]} → {tilde(saved_path)}")
    if words == ["off"]:
        policy = None
    elif words in (["on"], ["local"]):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else None)
        if base and getattr(base, "read_only", False):
            policy = _safe_default_policy(Policy, agent.session.home, ui, network=base.network, extra_write=getattr(base, "extra_dirs", ()))
        else:
            policy = base or _safe_default_policy(Policy, agent.session.home, ui)
    elif words in (["local", "net"], ["local", "nonet"]):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else None)
        policy = _safe_default_policy(
            Policy,
            agent.session.home,
            ui,
            network=(words[1] == "net"),
            read_only=False,
            extra_write=getattr(base, "extra_dirs", ()) if base else (),
        )
    elif words in (["read-only"], ["readonly"], ["ro"]):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else None)
        policy = _safe_default_policy(
            Policy,
            agent.session.home,
            ui,
            network=bool(base.network) if base else False,
            read_only=True,
            extra_write=getattr(base, "extra_dirs", ()) if base else (),
        )
    elif words[0] in ("e2b", "daytona"):
        tmpl = raw_parts[1] if len(raw_parts) > 1 else ""
        policy = Policy.cloud(words[0], template=tmpl)
    elif words in (["net"], ["network"], ["--net"]):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else _safe_default_policy(Policy, agent.session.home, ui))
        policy = Policy(list(base.write), network=True, read_only=bool(getattr(base, "read_only", False)), extra_dirs=list(getattr(base, "extra_dirs", ())), home_dir=getattr(base, "home_dir", None))
    elif words in (["nonet"], ["no-net"], ["offline"]):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else _safe_default_policy(Policy, agent.session.home, ui))
        policy = Policy(list(base.write), network=False, read_only=bool(getattr(base, "read_only", False)), extra_dirs=list(getattr(base, "extra_dirs", ())), home_dir=getattr(base, "home_dir", None))
    elif len(words) == 2 and words[0] in ("net", "network") and words[1] in ("on", "off"):
        base = current if (current and not current.is_remote) else (saved if (saved and not saved.is_remote) else _safe_default_policy(Policy, agent.session.home, ui))
        policy = Policy(list(base.write), network=words[1] == "on", read_only=bool(getattr(base, "read_only", False)), extra_dirs=list(getattr(base, "extra_dirs", ())), home_dir=getattr(base, "home_dir", None))
    else:
        return ui.warn("usage: /sandbox [on|read-only|off|net on|net off|e2b [TEMPLATE]|daytona [SNAPSHOT]|sync [PATH]|pull <REMOTE>]")
    if policy is not None and not policy.is_remote and backend() is None:
        return ui.warn("no OS sandbox on this system (on Linux, install bubblewrap); try /sandbox e2b or /sandbox daytona")
    if policy == current:
        agent._saved_policy = None
        if policy is not None and getattr(ui, "permission", None) == "bypass":
            ui.permission = "auto"
            ui.say("permission: auto; sandbox is back on")
        return ui.say(sandbox_status(agent))
    try:
        with _busy(ui):
            lost = agent.set_sandbox(policy)
    except Exception as e:
        return ui.warn(f"can't change the sandbox: {type(e).__name__}: {e}")
    agent._saved_policy = None
    ui.say(sandbox_status(agent))
    if lost:
        ui.warn("these variables couldn't move to the new process: " + ", ".join(lost))
    if policy is not None and getattr(ui, "permission", None) == "bypass":
        ui.permission = "auto"
        ui.say("permission: auto; sandbox is back on")
    elif agent.confirm is not None and (policy is None) != (current is None) and getattr(ui, "permission", None) != "bypass":
        ui.always = policy is not None
        ui.say(
            "permission: auto; the sandbox limits what code can do (/permission ask to be asked anyway)"
            if ui.always
            else "permission: ask; without the sandbox, each block runs with your permissions (/permission auto to stop asking)"
        )


def usage_text(agent):
    t, rows = agent.total, load_log(agent.session.home)
    total = {key: sum(r.get(key, 0) for r in rows) for key in ("in", "cached", "out")}
    tasks = [r for r in rows if "task" in r]
    sess_in, sess_c = t.get("in", 0), t.get("cached", 0)
    all_in, all_c = total["in"], total["cached"]
    sess_hit = f" ({round(100 * sess_c / sess_in)}%)" if sess_in else ""
    all_hit = f" ({round(100 * all_c / all_in)}%)" if all_in else ""
    pct_ctx = f"{agent.used / agent.budget:.0%}" if agent.budget > 0 else "0%"
    lines = [
        f"{'':18}{'this session':>16}{'all time':>16}",
        f"{'tasks':18}{t['tasks']:>16}{len(tasks):>16}",
        f"{'tokens in':18}{k(sess_in):>16}{k(all_in):>16}",
        f"{'  of them cached':18}{(k(sess_c) + sess_hit):>16}{(k(all_c) + all_hit):>16}",
        f"{'tokens out':18}{k(t.get('out', 0)):>16}{k(total['out']):>16}",
        "",
        f"context now {k(agent.used)} of {k(agent.budget)} ({pct_ctx}), compacted {agent.compactions}× this session",
    ]
    summary = trend(tasks)
    return "\n".join(lines + (["", summary] if summary else []))


def code_cmd(ui, arg):
    """/code: expand or collapse Python code blocks in the terminal UI, or inspect a previous block."""
    if not hasattr(ui, "fold"):
        return ui.say("code folding is available in the terminal UI")
    words = arg.split()
    if not words:
        return ui.show_code()
    cmd = words[0].lower()
    if cmd in ("fold", "collapse", "off"):
        ui.fold = True
        return ui.say("code blocks: folded (Ctrl-O or /code to expand)")
    if cmd in ("expand", "show", "on"):
        ui.fold = False
        return ui.say("code blocks: expanded (Ctrl-O or /code fold to collapse)")
    if cmd in ("list", "pick"):
        if not ui.code_blocks:
            return ui.dim("no python code blocks yet")

        options = [
            {
                "title": f"#{i}  {code_preview(src, 48) or '(empty)'}",
                "value": i,
                "note": f"{len(src.splitlines()) or 1} lines",
            }
            for i, src in enumerate(ui.code_blocks, 1)
        ]
        options.reverse()
        if hasattr(ui, "pick"):
            picked = ui.pick("code", options, hint=lambda _: "enter expand · esc back")
            if picked is not None:
                ui.show_code(picked[1]["value"])
        else:
            for o in options:
                ui.say(f"{o['title']}  ({o['note']})")
        return
    try:
        idx = int(cmd.lstrip("#"))
    except ValueError:
        return ui.warn("usage: /code [N|fold|expand|list]")
    ui.show_code(idx)


def theme_apply(ui, name):
    """Persist and apply a color theme by name."""
    from . import themes

    key = name.strip().lower()
    if key not in themes.THEMES:
        ui.warn(f"unknown theme {name!r}; choose one of: {', '.join(themes.names())}")
        return False
    config.update(theme=key)
    if hasattr(ui, "set_theme"):
        ui.set_theme(key)
    else:
        th = themes.get(key)
        ui.say(f"theme: {th.label} ({th.name}, {th.mode})")
    return True


def theme_cmd(ui, arg):
    """/theme [NAME]: list available themes, or switch to NAME."""
    from . import themes

    if not arg:
        active = getattr(getattr(ui, "theme", None), "name", None) or themes.chosen_name()
        for name, th in themes.THEMES.items():
            mark = "●" if name == active else " "
            ui.say(f"{mark} {name:<16}  {th.label:<17}  [{th.mode}]  {th.note}")
        ui.dim("/theme NAME switches and saves it for future sessions")
        return
    theme_apply(ui, arg)


def theme_picker(ui):
    """/theme in the terminal UI: interactive list grouped by dark/light with live palette preview."""
    from . import themes

    active = getattr(getattr(ui, "theme", None), "name", None) or themes.chosen_name()
    dark = [th for th in themes.THEMES.values() if th.mode == "dark"]
    light = [th for th in themes.THEMES.values() if th.mode == "light"]
    options = [
        {
            "title": th.label,
            "value": th.name,
            "group": th.mode,
            "mark": "●" if th.name == active else " ",
            "note": th.note,
        }
        for th in (*dark, *light)
    ]
    picked = ui.pick(
        "theme",
        options,
        current=active,
        hint=lambda _: "↑↓ live preview · enter apply · esc back",
        style_for=lambda o: themes.get(o["value"]).pt_style() if o else None,
    )
    if picked is not None:
        theme_apply(ui, picked[1]["value"])


def _replay_history_messages(agent) -> list[dict]:
    """Return full chronological messages for UI replay, including pre-compaction transcript when compacted."""
    msgs = list(getattr(agent, "messages", None) or [])
    if getattr(agent, "compactions", 0) <= 0:
        return msgs
    tr = list(getattr(agent, "transcript", None) or [])
    if not tr:
        return msgs
    referenced: set[int] = set()
    for m in msgs:
        txt = m.get("content", "")
        if isinstance(txt, str) and "moved to transcript[" in txt:
            for hit in re.findall(r"moved to transcript\[(\d+)\]", txt):
                referenced.add(int(hit))
    archived = [
        {"role": item["role"], "content": item.get("text", item.get("content", ""))}
        for idx, item in enumerate(tr)
        if isinstance(item, dict) and item.get("role") in ("user", "assistant") and idx not in referenced
    ]
    return archived + msgs


def _replay_or_sync(agent, ui, *, header: str = "", warns: list[str] | tuple[str, ...] = (), preview=(), messages=None, dim_header: bool = False):
    """Replay full timeline in rich UIs (nsh) or sync code blocks + print summary in plain/classic UIs."""
    warn_text = "; ".join(w for w in warns if w)
    replayer = getattr(ui, "replay_messages", None)
    if callable(replayer):
        replayer(_replay_history_messages(agent) if messages is None else messages, header=header, warn=warn_text)
        return
    sync_blocks = getattr(ui, "sync_code_blocks", None)
    if callable(sync_blocks):
        sync_blocks(agent.messages)
    if header:
        (ui.dim if dim_header else ui.say)(header)
    for w in warns:
        if w:
            ui.warn(w)
    for role, text in preview:
        ui.dim(f"  {role}: {text}")


def resume_apply(agent, ui, query):
    """Restore a saved session into agent and tell the user what came back."""
    with _busy(ui):
        ui.event("working", ("Resuming", str(query)))
        info = agent.resume(query)
    if info is None:
        ui.warn(f"no saved session matching {query!r}")
        return False
    if hasattr(ui, "clear_prediction"):
        ui.clear_prediction()
    t_label = f"{info['tasks']} task{'s' if info['tasks'] != 1 else ''}"
    m_label = f"{info['messages']} message{'s' if info['messages'] != 1 else ''}"
    summary = f"resumed {info['id']} · {t_label} · {m_label} · {k(info['used'])} tokens"
    lost_warn = ("these variables couldn't be restored: " + ", ".join(info["lost"])) if info["lost"] else ""
    _replay_or_sync(agent, ui, header=summary, warns=[lost_warn] if lost_warn else [], preview=info["preview"])
    return True


def resume_cmd(agent, ui, arg):
    """/resume [ID|last]: list saved sessions, or restore one."""
    from . import sessions

    if not arg:
        items = sessions.list_sessions(agent.session.home, limit=500)
        if not items:
            return ui.dim("no saved sessions yet")
        for i, s in enumerate(items[:20], 1):
            mark = "●" if s["id"] == agent.session_id else " "
            when = sessions.relative_time(s["updated_ts"])
            ui.say(f"{mark} #{i:<2} {s['id']}  {s['tasks_count']} tasks · {when} · {s['title']}")
        if len(items) > 20:
            ui.dim(f"… and {len(items) - 20} more saved sessions (use /search QUERY to find older ones)")
        ui.dim("/resume 1 or /resume ID restores one; /resume last restores the most recent")
        return
    resume_apply(agent, ui, arg)


def resume_picker(agent, ui):
    """/resume in the terminal UI: interactive list of saved sessions (Enter restores, Ctrl-X deletes)."""
    from pathlib import Path

    from . import sessions

    items = sessions.list_sessions(agent.session.home, limit=500)
    if not items:
        return ui.dim("no saved sessions yet")
    cwd = str(Path.cwd())
    mixed_dirs = any(s.get("cwd") and s["cwd"] != cwd for s in items)
    options = []
    for s in items:
        when = sessions.relative_time(s["updated_ts"])
        t_unit = "task" if s["tasks_count"] == 1 else "tasks"
        model_short = s["model"].rpartition("/")[2] if "/" in s["model"] else s["model"]
        note_parts = [f"{s['tasks_count']} {t_unit}", when]
        if model_short:
            note_parts.append(model_short)
        opt = {
            "title": s["title"],
            "value": s["id"],
            "mark": "●" if s["id"] == agent.session_id else " ",
            "note": " · ".join(note_parts),
        }
        if mixed_dirs:
            opt["group"] = "here" if s.get("cwd") == cwd else "other"
        options.append(opt)
    picked = ui.pick(
        "resume",
        options,
        current=agent.session_id,
        hint=lambda _: "enter resume · ctrl-x delete · esc back",
        keys={"c-x": "delete"},
    )
    if picked is None:
        return
    action, option = picked
    sid = option["value"]
    if action == "delete":
        if sessions.delete(agent.session.home, sid):
            if agent.session_id == sid:
                agent.session_id = None
            ui.dim(f"deleted session {sid}")
        return
    resume_apply(agent, ui, sid)


def skills_cmd(agent, ui, arg):
    """/skills [NAME|off [NAME]|list|show NAME]: discover and activate SKILL.md skills."""
    from . import skills

    words = arg.split()
    cmd = words[0].lower() if words else "list"
    if cmd == "list":
        found = skills.discover()
        if not found:
            return ui.dim("no skills found (add SKILL.md under .waza/skills/, .claude/skills/, or ~/.waza/skills/)")
        active = {k.lower() for k in getattr(agent, "active_skills", {})}
        for sk in found:
            mark = "●" if sk.name.lower() in active else "○"
            ui.say(f"{mark} {sk.name} ({sk.scope})  {sk.description[:80]}")
        ui.dim("/skills NAME activates a skill · /skills off deactivates")
        return
    if cmd in ("off", "clear", "disable", "remove"):
        target = words[1] if len(words) > 1 else None
        removed = agent.deactivate_skill(target)
        if not removed:
            return ui.dim("no active skills to deactivate" if target is None else f"skill {target!r} is not active")
        return ui.say("deactivated skill(s): " + ", ".join(removed))
    if cmd == "show":
        if len(words) >= 2:
            sk = skills.find(words[1])
            if sk is None:
                return ui.warn(f"unknown skill {words[1]!r}; /skills lists available skills")
            ui.say(f"skill: {sk.name} ({sk.scope}) · {sk.path}\n\n{sk.body()[:2000]}")
            return
        active_map = getattr(agent, "active_skills", {})
        if not active_map:
            return ui.dim("no active skills (/skills NAME activates one; /skills show NAME previews one)")
        for sk in active_map.values():
            ui.say(f"skill: {sk.name} ({sk.scope}) · {sk.path}\n\n{sk.body()[:2000]}")
        return
    if cmd == "use" and len(words) < 2:
        return ui.warn("usage: /skills use NAME [TASK]")
    name = words[1] if cmd == "use" else words[0]
    rest = arg.split(None, 2)[2] if cmd == "use" and len(words) > 2 else (arg.split(None, 1)[1] if len(words) > 1 and cmd != "use" else "")
    sk = skills.find(name)
    if sk is None:
        return ui.warn(f"unknown skill {name!r}; /skills lists available skills")
    agent.activate_skill(sk)
    ui.say(f"activated skill {sk.name} ({sk.scope}) · {sk.description[:80]}")
    if rest.strip():
        run_task(agent, ui, rest.strip())


def skills_picker(agent, ui):
    """/skills in the terminal UI: interactive picker to activate or deactivate discovered SKILL.md skills."""
    from . import skills

    found = skills.discover()
    if not found:
        return ui.dim("no skills found (add SKILL.md under .waza/skills/, .claude/skills/, or ~/.waza/skills/)")
    active = {k.lower() for k in getattr(agent, "active_skills", {})}
    options = [
        {
            "title": sk.name,
            "value": sk.name,
            "group": "active" if sk.name.lower() in active else sk.scope,
            "mark": "●" if sk.name.lower() in active else "○",
            "note": sk.description[:64],
        }
        for sk in found
    ]
    picked = ui.pick(
        "skills",
        options,
        hint=lambda o: "enter toggle · ctrl-x off · esc back" if o else "esc back",
        keys={"c-x": "off"},
    )
    if picked is None:
        return
    action, option = picked
    name = option["value"]
    by_name = {sk.name: sk for sk in found}
    if action == "off" or name.lower() in active:
        removed = agent.deactivate_skill(name)
        if removed:
            ui.say("deactivated skill(s): " + ", ".join(removed))
        else:
            ui.dim(f"skill {name!r} is not active")
    else:
        sk = by_name.get(name) or skills.find(name)
        if sk is None:
            ui.warn(f"unknown skill {name!r}")
        else:
            agent.activate_skill(sk)
            ui.say(f"activated skill {sk.name} ({sk.scope}) · {sk.description[:80]}")


def _import_apply(agent, ui, path, source=None):
    from . import importers

    parsed = importers.parse_file(path, source=source)
    if parsed is None:
        ui.warn(f"couldn't read a Claude/Codex conversation from {path}")
        return False
    info = agent.import_conversation(parsed)
    if hasattr(ui, "clear_prediction"):
        ui.clear_prediction()
    summary = (
        f"imported {info['source']} session {info['source_id']} -> {info['id']} · "
        f"{info['messages']} messages · ~{k(info['used'])} tokens"
    )
    _replay_or_sync(agent, ui, header=summary, preview=info["preview"], messages=agent.messages)
    return True


def import_cmd(agent, ui, arg):
    """/import [claude|codex|last|PATH] [QUERY]: import a Claude Code or Codex CLI session."""
    from pathlib import Path

    from . import importers, sessions

    words = arg.split(None, 1)
    if not words:
        items = importers.discover(limit=20)
        if not items:
            return ui.dim("no Claude Code or Codex sessions found (~/.claude/projects or ~/.codex/sessions)")
        for i, s in enumerate(items, 1):
            when = sessions.relative_time(s.updated_ts)
            ui.say(f"#{i:<2} [{s.source:6}] {when:>8}  {s.title}  ({s.id[:12]})")
        ui.dim("/import claude | /import codex | /import last | /import <path.jsonl>")
        return
    first = words[0]
    rest = words[1].strip() if len(words) > 1 else ""
    cand = Path(arg).expanduser()
    try:
        is_import_file = cand.is_file()
    except OSError:
        is_import_file = False
    if is_import_file:
        return _import_apply(agent, ui, cand)
    low = first.lower()
    if low == "last":
        items = importers.discover(limit=1)
        if not items:
            return ui.warn("no Claude Code or Codex sessions found")
        return _import_apply(agent, ui, items[0].path, source=items[0].source)
    if low in ("claude", "codex"):
        items = importers.discover(source=low, limit=40)
        if not items:
            return ui.warn(f"no {low} sessions found")
        if not rest or rest.lower() == "last":
            return _import_apply(agent, ui, items[0].path, source=low)
        q = rest.lower().lstrip("#")
        if q.isdigit() and 1 <= int(q) <= len(items):
            chosen = items[int(q) - 1]
            return _import_apply(agent, ui, chosen.path, source=low)
        if q.isdigit() and (rest.startswith("#") or len(q) < 8):
            return ui.warn(f"no {low} session #{q} (there are {len(items)})")
        match = next((s for s in items if q in s.id.lower() or q in s.title.lower() or q in s.cwd.lower()), None)
        if match is None:
            return ui.warn(f"no {low} session matching {rest!r}")
        return _import_apply(agent, ui, match.path, source=low)
    items = importers.discover(limit=200)
    q = arg.lower().lstrip("#")
    if q.isdigit() and 1 <= int(q) <= len(items):
        chosen = items[int(q) - 1]
        return _import_apply(agent, ui, chosen.path, source=chosen.source)
    if q.isdigit() and (arg.startswith("#") or len(q) < 8):
        return ui.warn(f"no Claude/Codex session #{q} (there are {len(items)})")
    match = next((s for s in items if q in s.id.lower() or q in s.title.lower() or q in s.cwd.lower()), None)
    if match is None:
        return ui.warn(f"no Claude/Codex session matching {arg!r}")
    return _import_apply(agent, ui, match.path, source=match.source)


def import_picker(agent, ui):
    """/import in the terminal UI: interactive picker for Claude Code and Codex CLI sessions."""
    from pathlib import Path

    from . import importers, sessions

    items = importers.discover(limit=200)
    if not items:
        return ui.dim("no Claude Code or Codex sessions found (~/.claude/projects or ~/.codex/sessions)")
    options = [
        {
            "title": s.title,
            "value": str(s.path),
            "group": s.source,
            "mark": "○",
            "note": f"{sessions.relative_time(s.updated_ts)} · {Path(s.cwd).name}" if s.cwd else sessions.relative_time(s.updated_ts),
            "source": s.source,
        }
        for s in items
    ]
    picked = ui.pick("import", options, hint=lambda _: "type claude/codex or keyword · enter import · esc back")
    if picked is not None:
        _, opt = picked
        _import_apply(agent, ui, opt["value"], source=opt["source"])


def sync_permission(agent, ui):
    """Align agent's sandbox with ui.permission: bypass disables the sandbox; leaving bypass restores it."""
    mode = getattr(ui, "permission", "auto" if getattr(ui, "always", False) else "ask")
    if mode == "bypass":
        if agent.policy is not None:
            saved = agent.policy
            try:
                lost = agent.set_sandbox(None)
            except Exception as e:
                ui.warn(f"can't disable sandbox for bypass: {type(e).__name__}: {e}")
                return False
            agent._saved_policy = saved
            if lost:
                ui.warn("these variables couldn't move out of the sandbox: " + ", ".join(lost))
    else:
        saved = getattr(agent, "_saved_policy", None)
        if saved is not None and agent.policy is None:
            try:
                lost = agent.set_sandbox(saved)
            except Exception as e:
                ui.warn(f"can't restore sandbox: {type(e).__name__}: {e}")
                return False
            agent._saved_policy = None
            if lost:
                ui.warn("these variables couldn't move back into the sandbox: " + ", ".join(lost))
    return True


def permission_apply(agent, ui, mode):
    mode = mode.strip().lower()
    if mode not in PERMISSIONS:
        ui.warn("usage: /permission [ask|auto|bypass]")
        return False
    prev = getattr(ui, "permission", "auto" if getattr(ui, "always", False) else "ask")
    if agent.confirm is None and mode != "bypass" and not (prev == "bypass" and mode == "auto"):
        ui.say("code runs without asking: input is not a terminal")
        return False
    ui.permission = mode
    if not sync_permission(agent, ui):
        ui.permission = prev
        return False
    if mode == "bypass":
        ui.warn("permission: bypass — code runs without asking and without the OS sandbox (/permission ask to restore)")
    elif mode == "auto":
        ui.say("permission: auto, code blocks run without asking")
    else:
        ui.say("permission: ask before each code block")
    return True


def permission_cmd(agent, ui, arg):
    norm = arg.strip().lower()
    if not norm:
        mode = getattr(ui, "permission", "auto" if ui.always else "ask")
        return ui.say(f"permission: {mode}  (/permission ask | /permission auto | /permission bypass)")
    cur = getattr(ui, "permission", "auto" if ui.always else "ask")
    if agent.confirm is None and norm != "bypass" and not (cur == "bypass" and norm == "auto"):
        return ui.say("code runs without asking: input is not a terminal")
    permission_apply(agent, ui, norm)


def permission_picker(agent, ui):
    if agent.confirm is None:
        return ui.say("code runs without asking: input is not a terminal")
    current = getattr(ui, "permission", "auto" if ui.always else "ask")
    options = [
        {"title": "ask", "value": "ask", "mark": "●" if current == "ask" else " ", "note": "ask before running each code block"},
        {"title": "auto", "value": "auto", "mark": "●" if current == "auto" else " ", "note": "run code blocks automatically (keeps sandbox)"},
        {
            "title": "bypass",
            "value": "bypass",
            "mark": "●" if current == "bypass" else " ",
            "note": "bypass prompts and OS sandbox (full host permissions)",
        },
    ]
    picked = ui.pick("permission", options, current=current, hint=lambda _: "enter select · shift+tab cycles · esc back")
    if picked is not None:
        permission_apply(agent, ui, picked[1]["value"])


def _copy_to_clipboard(text):
    """Copy text to system clipboard (pbcopy/wl-copy/xclip/xsel) or SSH terminal via OSC 52."""
    import base64
    import shutil
    import subprocess

    data = text.encode("utf-8")
    over_ssh = bool(os.environ.get("SSH_TTY") or os.environ.get("SSH_CONNECTION"))
    cmds = []
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        cmds.append(("pbcopy", ["pbcopy"]))
    else:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmds.append(("wl-copy", ["wl-copy"]))
        if os.environ.get("DISPLAY"):
            if shutil.which("xclip"):
                cmds.append(("xclip", ["xclip", "-selection", "clipboard"]))
            elif shutil.which("xsel"):
                cmds.append(("xsel", ["xsel", "--clipboard", "--input"]))
    from .sandbox import clean_env

    cb_env = clean_env()
    if not over_ssh:
        for label, cmd in cmds:
            try:
                p = subprocess.run(cmd, input=data, capture_output=True, env=cb_env, timeout=3)
                if p.returncode == 0:
                    return label
            except (OSError, subprocess.SubprocessError):
                pass
    # SSH or headless-X fallback: OSC 52 (supported by iTerm2, Ghostty, WezTerm, Kitty, Alacritty, tmux).
    # Skip raw stdout OSC 52 while nsh-tui-host owns the terminal (nsh's own Clipboard writes OSC 52 between frames).
    from . import nsh_host

    if sys.stdout.isatty() and not nsh_host.ACTIVE:
        safe = data[:100_000].decode("utf-8", "ignore").encode("utf-8")
        b64 = base64.b64encode(safe).decode("ascii")
        seq = f"\x1b]52;c;{b64}\x07"
        if os.environ.get("TMUX"):
            seq = f"\x1bPtmux;\x1b{seq}\x1b\\"
        try:
            sys.stdout.write(seq)
            sys.stdout.flush()
            return "OSC 52"
        except OSError:
            pass
    if over_ssh:
        for label, cmd in cmds:
            try:
                p = subprocess.run(cmd, input=data, capture_output=True, env=cb_env, timeout=3)
                if p.returncode == 0:
                    return label
            except (OSError, subprocess.SubprocessError):
                pass
    return None


def _all_code_blocks(agent, ui):
    blocks = list(getattr(ui, "code_blocks", ()) or ())
    if blocks:
        return blocks
    from .agent import extract
    from .compact import text_of

    out = []
    for m in agent.messages:
        if m.get("role") == "assistant":
            src = extract(text_of(m.get("content", "")))
            if src:
                out.append(src)
    return out


def copy_cmd(agent, ui, arg):
    norm = arg.strip().lower()
    if norm in ("", "answer", "last"):
        text = getattr(agent, "last_answer", "") or agent._find_last_answer()
        if not text:
            return ui.dim("no answer to copy yet")
        what = "latest answer"
    elif norm == "code" or norm.lstrip("#").isdigit() or (norm.startswith("code ") and norm[5:].strip().lstrip("#").isdigit()):
        blocks = _all_code_blocks(agent, ui)
        if not blocks:
            return ui.dim("no python code blocks yet")
        raw_idx = norm.split()[-1].lstrip("#") if norm != "code" else ""
        idx = int(raw_idx) if raw_idx.isdigit() else len(blocks)
        if not (1 <= idx <= len(blocks)):
            return ui.warn(f"no python block #{idx} (1..{len(blocks)})")
        text = blocks[idx - 1]
        what = f"python #{idx}"
    else:
        return ui.warn("usage: /copy [answer|code|#N]")
    ui_copy = getattr(ui, "copy", None)
    via = ui_copy(text) if callable(ui_copy) else None
    if not via:
        via = _copy_to_clipboard(text)
    if via:
        ui.say(f"copied {what} to clipboard ({len(text):,} chars via {via})")
    else:
        ui.warn("clipboard unavailable (install pbcopy/wl-copy/xclip, or run in an OSC 52 terminal)")


def _latest_qa(agent):
    """Return (last_prompt, last_answer) from agent state/messages."""
    from .compact import text_of

    answer = getattr(agent, "last_answer", "") or agent._find_last_answer()
    prompt = ""
    if getattr(agent, "tasks", None):
        prompt = str(agent.tasks[-1]).strip()
    if not prompt:
        for m in reversed(agent.messages):
            if m.get("role") == "user":
                t = text_of(m.get("content", "")).strip()
                if t and not t.startswith("Output:\n"):
                    prompt = t
                    break
    return prompt, answer


def _render_html_report(agent, sid):
    import html as _html
    from datetime import datetime
    from .compact import text_of

    bd = agent.context_breakdown()
    esc = _html.escape
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<title>waza session {esc(sid)}</title>",
        "<style>"
        ":root{color-scheme:light dark;--bg:#0f131a;--card:#171c26;--ink:#e6edf3;--dim:#9aa4b2;--acc:#22d3ee;--bdr:#2b3344;}"
        "@media(prefers-color-scheme:light){:root{--bg:#f6f7f9;--card:#fff;--ink:#111827;--dim:#4b5563;--acc:#0f766e;--bdr:#e5e7eb;}}"
        "body{margin:0;padding:32px 16px;background:var(--bg);color:var(--ink);font:15px/1.6 system-ui,-apple-system,sans-serif;}"
        "main{max-width:840px;margin:0 auto;}header{border-bottom:1px solid var(--bdr);padding-bottom:14px;margin-bottom:24px;}"
        "h1{margin:0 0 6px;font-size:20px;}header .meta{color:var(--dim);font-size:13px;}"
        ".turn{margin:16px 0;padding:14px 16px;border:1px solid var(--bdr);border-radius:8px;background:var(--card);}"
        ".turn.user{border-left:3px solid var(--acc);}.role{font-size:12px;font-weight:700;text-transform:uppercase;color:var(--dim);display:flex;justify-content:space-between;margin-bottom:8px;}"
        "pre{margin:8px 0 0;padding:12px;overflow:auto;border-radius:6px;background:rgba(127,127,127,.12);font:13px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;}"
        "details summary{cursor:pointer;color:var(--dim);font-size:13px;}button.cp{border:1px solid var(--bdr);background:transparent;color:var(--dim);border-radius:4px;padding:2px 8px;font-size:12px;cursor:pointer;}"
        "button.cp:hover{color:var(--ink);border-color:var(--acc);}.body{white-space:pre-wrap;}"
        "</style></head><body><main>",
        f"<header><h1>waza session <code>{esc(sid)}</code></h1>",
        f"<div class='meta'>Model: {esc(model_label(agent.model))} &middot; Exported: {datetime.now().strftime('%Y-%m-%d %H:%M')} "
        f"&middot; {k(bd['in'])} in ({bd['cache_pct']}% cached), {k(bd['out'])} out</div></header>",
    ]
    for m in agent.messages:
        role = m.get("role", "")
        txt = text_of(m.get("content", "")).strip()
        if not txt:
            continue
        if role == "user":
            if txt.startswith("Output:\n"):
                parts.append(f"<details><summary>Python output</summary><pre>{esc(txt[8:].strip())}</pre></details>")
            else:
                parts.append(f"<section class='turn user'><div class='role'><span>Prompt</span></div><div class='body'>{esc(txt)}</div></section>")
        elif role == "assistant":
            parts.append(
                "<section class='turn assistant'><div class='role'><span>Answer</span>"
                "<button class='cp' onclick='cp(this)'>Copy</button></div>"
                f"<div class='body'>{esc(txt)}</div></section>"
            )
    parts.append(
        "<script>function cp(b){const t=b.closest('.turn').querySelector('.body').textContent;"
        "navigator.clipboard.writeText(t).then(()=>{b.textContent='Copied';setTimeout(()=>b.textContent='Copy',1500);});}</script>"
        "</main></body></html>\n"
    )
    return "".join(parts)


def share_cmd(agent, ui, arg):
    """/share [answer|html [PATH]|gist]: copy shareable Q&A card, export standalone HTML, or create secret Gist."""
    import shutil
    from datetime import datetime
    from pathlib import Path

    words = arg.split(None, 1)
    mode = words[0].lower() if words else "answer"
    rest = words[1].strip() if len(words) > 1 else ""
    sid = getattr(agent, "session_id", None) or datetime.now().strftime("%Y%m%d-%H%M%S")

    if mode in ("answer", "card", "qa"):
        prompt, answer = _latest_qa(agent)
        if not answer:
            return ui.dim("no answer to share yet")
        card = f"### Prompt\n{prompt}\n\n### Answer\n{answer}\n" if prompt else f"{answer}\n"
        ui_copy = getattr(ui, "copy", None)
        via = ui_copy(card) if callable(ui_copy) else None
        if not via:
            via = _copy_to_clipboard(card)
        if via:
            ui.say(f"copied shareable Q&A card ({len(card):,} chars via {via})")
        else:
            ui.warn("clipboard unavailable; use `/share html` or `/export` instead")
        return

    if mode == "html":
        if not agent.messages:
            return ui.dim("nothing to share yet")
        target = Path(rest).expanduser() if rest else Path(f"waza-{sid}.html")
        try:
            _write_export(target, _render_html_report(agent, sid), overwrite=True)
            ui.say(f"exported standalone HTML report to {target}")
        except OSError as e:
            ui.warn(f"share html failed: {e}")
        return

    if mode == "gist":
        if not agent.messages:
            return ui.dim("nothing to share yet")
        if not shutil.which("gh"):
            return ui.warn("GitHub CLI `gh` not found (install gh and run `gh auth login`, or use `/share html`)")
        if getattr(ui, "interactive", False):
            ans = ui.line("upload conversation to an unlisted GitHub Gist (anyone with URL can read)? [y/N] ")
            if ans is None or ans.strip().lower() not in ("y", "yes"):
                return ui.dim("cancelled")
        import tempfile
        from .sandbox import clean_env

        md = _render_markdown_export(agent, sid)
        md = re.sub(r"\b(?:sk-ant-|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\S*", "[REDACTED]", md)
        try:
            with tempfile.TemporaryDirectory(prefix="waza-gist-") as tmpdir:
                tmp = Path(tmpdir) / f"waza-{sid}.md"
                tmp.write_text(md, encoding="utf-8")
                with _busy(ui):
                    ui.event("working", "gh gist create")
                    proc = subprocess.run(
                        ["gh", "gist", "create", "--desc", f"waza session {sid}", str(tmp)],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=clean_env(keep=("GH_TOKEN", "GITHUB_TOKEN")),
                        timeout=30,
                    )
        except (OSError, subprocess.SubprocessError) as e:
            return ui.warn(f"gh gist create failed: {e}")
        if proc.returncode != 0:
            return ui.warn((proc.stderr or f"gh gist create exited {proc.returncode}").strip())
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if not lines:
            return ui.warn("gh gist create returned no URL")
        url = lines[-1]
        ui_copy = getattr(ui, "copy", None)
        via = ui_copy(url) if callable(ui_copy) else _copy_to_clipboard(url)
        ui.say(f"created secret gist: {url}" + (f" (copied via {via})" if via else ""))
        return

    ui.warn("usage: /share [answer|html [PATH]|gist]")


def pin_cmd(agent, ui, arg):
    """/pin [NOTE|@file|rm N|clear]: pin persistent session context that survives /compact, /resume, and /fork."""
    text = arg.strip()
    if not text or text.lower() == "list":
        if not agent.pins:
            return ui.dim("no pinned context yet (/pin <note or @file> adds one)")
        for i, p in enumerate(agent.pins, 1):
            first = " ".join(p.splitlines()[0].split())[:96]
            ui.say(f"#{i}  {first}")
        ui.dim("/pin rm N removes one · /pin clear drops all")
        return
    words = text.split(None, 1)
    head = words[0].lower()
    if text.lower() == "clear":
        removed = agent.unpin(None)
        return ui.say(f"cleared {len(removed)} pin(s)" if removed else "no pins to clear")
    if head in ("rm", "del", "remove"):
        if len(words) > 1 and words[1].strip().lstrip("#").isdigit():
            idx = int(words[1].strip().lstrip("#"))
            removed = agent.unpin(idx)
            return ui.say(f"removed pin #{idx}" if removed else f"no pin #{idx}")
        return ui.warn("usage: /pin rm N  (/pin lists numbered pins)")
    expanded, attached, warnings = expand_at_mentions(text)
    for w in warnings:
        ui.warn(w)
    n = agent.pin(expanded)
    note = f" (attached {', '.join(attached)})" if attached else ""
    ui.say(f"pinned #{n}{note} — survives /compact, /resume, and /fork")


def checkpoint_cmd(agent, ui, arg):
    """/checkpoint [NAME]: save a named checkpoint of conversation, namespace, pins, and git tracked state."""
    cp = agent.checkpoint(arg or None)
    git_note = f" · git snapshot ({cp['changed_files']} changed)" if cp.get("git_ref") else ""
    refresh_subs = getattr(ui, "refresh_subs", None)
    if callable(refresh_subs):
        refresh_subs()
    ui.say(f"saved checkpoint #{cp['index']} {cp['name']!r} ({len(cp['messages'])} msgs{git_note})")


def rewind_cmd(agent, ui, arg):
    """/rewind [NAME|#N] [--files]: rewind conversation, pins, and namespace (and optionally git files)."""
    words = arg.split()
    restore_files = "--files" in words or "-f" in words
    rest = [w for w in words if w not in ("--files", "-f")]
    query = " ".join(rest)
    if not agent.checkpoints:
        return ui.dim("no checkpoints yet (/checkpoint [NAME] saves one)")
    if not query and not restore_files:
        for cp in reversed(agent.checkpoints):
            g = f" · git ({cp['changed_files']} files)" if cp.get("git_ref") else ""
            ui.say(f"#{cp['index']}  {cp['created']}  {cp['name']}  ({len(cp['messages'])} msgs{g})")
        ui.dim("/rewind NAME restores conversation & namespace · add --files to also restore git tracked files")
        return
    info = agent.rewind(query or "last", restore_files=restore_files)
    if info is None:
        return ui.warn(f"no checkpoint matching {query!r}")
    if hasattr(ui, "clear_prediction"):
        ui.clear_prediction()
    file_note = " · restored git files" if info["files_restored"] else ""
    summary = f"rewound to checkpoint #{info['index']} {info['name']!r} ({info['messages']} msgs{file_note})"
    warns = []
    if restore_files and not info["has_git_ref"]:
        warns.append("no git snapshot was stored for this checkpoint (outside a git repo)")
    elif restore_files and not info["files_restored"]:
        warns.append("git checkout failed; tracked files were not restored")
    if info["lost"]:
        warns.append("variables not restored: " + ", ".join(info["lost"]))
    _replay_or_sync(agent, ui, header=summary, warns=warns)


def rewind_picker(agent, ui):
    """/rewind in the terminal UI: pick a checkpoint (Enter rewinds conversation+namespace, Ctrl-F also restores git files)."""
    if not agent.checkpoints:
        return ui.dim("no checkpoints yet (/checkpoint [NAME] saves one)")
    options = []
    for cp in reversed(agent.checkpoints):
        g = f" · git {cp['changed_files']} files" if cp.get("git_ref") else ""
        options.append(
            {
                "title": f"#{cp['index']} {cp['name']}",
                "value": str(cp["index"]),
                "mark": "●" if cp is agent.checkpoints[-1] else "○",
                "note": f"{cp['created']} · {len(cp['messages'])} msgs{g}",
            }
        )
    picked = ui.pick(
        "rewind",
        options,
        hint=lambda _: "enter rewind state · ctrl-f rewind + git files · esc back",
        keys={"c-f": "files"},
    )
    if picked is None:
        return
    action, opt = picked
    rewind_cmd(agent, ui, f"{opt['value']} --files" if action == "files" else opt["value"])


def _detect_test_cmd(root: Path):
    """Auto-detect the project's local test command from standard config files."""
    import shutil

    if (root / "nsh.json").is_file() and shutil.which("nsh"):
        return ["nsh", "test"]
    if (root / "Cargo.toml").is_file() and shutil.which("cargo"):
        return ["cargo", "test"]
    if (root / "go.mod").is_file() and shutil.which("go"):
        return ["go", "test", "./..."]
    if (root / "pyproject.toml").is_file() or (root / "tests").is_dir():
        venv_pytest = root / ".venv" / "bin" / "pytest"
        venv_py = root / ".venv" / "bin" / "python"
        if venv_pytest.is_file():
            return [str(venv_pytest), "-q"]
        if (root / "pytest.ini").is_file() and shutil.which("pytest"):
            return ["pytest", "-q"]
        if (root / "tests").is_dir():
            py = str(venv_py) if venv_py.is_file() else sys.executable
            return [py, "-m", "unittest", "discover", "-s", "tests"]
        if shutil.which("pytest"):
            return ["pytest", "-q"]
    if (root / "package.json").is_file() and shutil.which("npm"):
        try:
            pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
            if isinstance(pkg, dict) and (pkg.get("scripts") or {}).get("test"):
                return ["npm", "test"]
        except (OSError, ValueError):
            pass
    return None


def _run_cmd_group(cmd, *, shell: bool = False, timeout: int = 60, env=None) -> tuple[int, str, str]:
    """Run a local command in its own process group, killing grandchildren cleanly on timeout or Ctrl-C."""
    import signal as _sig

    p = subprocess.Popen(
        cmd,
        shell=shell,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=(os.name != "nt"),
    )

    def _kill_group():
        try:
            if os.name != "nt":
                os.killpg(p.pid, _sig.SIGKILL)
            else:
                p.kill()
        except OSError:
            try:
                p.kill()
            except OSError:
                pass

    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        _kill_group()
        try:
            p.communicate(timeout=2)
        except Exception:
            pass
        raise
    except BaseException:
        _kill_group()
        try:
            p.communicate(timeout=2)
        except Exception:
            pass
        raise


def test_cmd(agent, ui, arg):
    """/test [ARGS|--fix]: auto-detect and run project tests locally (0 tokens); /fix fixes failures."""
    import shlex
    from .sandbox import clean_env

    try:
        tokens = shlex.split(arg) if arg.strip() else []
    except ValueError as e:
        return ui.warn(f"invalid /test arguments: {e}")
    auto_fix = "--fix" in tokens
    extra = [t for t in tokens if t != "--fix"]
    base = _detect_test_cmd(Path.cwd())
    if base is None:
        return ui.warn("couldn't detect a test runner here (run `!<test command>` directly)")
    argv = [*base, *extra]
    label = shlex.join(argv)
    t0 = time.monotonic()
    try:
        with _busy(ui):
            ui.event("working", ("Running tests", label[:48]))
            rc, stdout, stderr = _run_cmd_group(argv, shell=False, timeout=180, env=clean_env())
    except KeyboardInterrupt:
        return ui.warn("test interrupted")
    except subprocess.TimeoutExpired:
        return ui.warn("test timed out after 180s")
    except OSError as e:
        return ui.warn(f"test failed to start: {e}")
    dt = time.monotonic() - t0
    out = stdout
    if stderr:
        out = f"{out}\n{stderr}" if out else stderr
    out = out.rstrip("\n")
    if len(out) > 12_000:
        out = out[-12_000:]
    if out:
        ui.event("output", out)
    if rc == 0:
        agent.last_failure = None
        ui.say(f"tests passed ({label}) · {dt:.2f}s · 0 tokens")
    else:
        agent.last_failure = {"cmd": label, "returncode": rc, "output": out}
        ui.warn(f"tests failed (exit {rc} · {dt:.2f}s) — run /fix to diagnose and fix")
        if auto_fix:
            fix_cmd(agent, ui, "")


def fix_cmd(agent, ui, arg):
    """/fix [HINT]: hand the last failed /test or !<cmd> output directly to the model to fix."""
    fail = getattr(agent, "last_failure", None)
    if not fail:
        return ui.dim("no recent failed /test or !<cmd> recorded")
    hint = f"\nAdditional guidance: {arg.strip()}\n" if arg.strip() else ""
    snippet = fail["output"][-6000:] if fail.get("output") else "(no output)"
    prompt = (
        f"The command `{fail['cmd']}` failed with exit code {fail['returncode']}.\n"
        f"{hint}\n"
        f"Failure output:\n```text\n{snippet}\n```\n\n"
        "Diagnose the root cause, fix the code, and re-run the command to verify it passes."
    )
    run_task(agent, ui, prompt, detect_images=False)


def _render_markdown_export(agent, sid):
    from datetime import datetime
    from .compact import text_of

    bd = agent.context_breakdown()
    lines = [
        f"# waza session `{sid}`",
        "",
        f"- **Model**: `{model_label(agent.model)}`",
        f"- **Exported**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"- **Tokens**: {k(bd['in'])} in ({bd['cache_pct']}% cached), {k(bd['out'])} out",
    ]
    if getattr(agent, "active_skills", None):
        lines.append(f"- **Skills**: {', '.join(agent.active_skills.keys())}")
    lines.append("")
    for m in agent.messages:
        role = m.get("role", "")
        txt = text_of(m.get("content", "")).strip()
        if not txt:
            continue
        if role == "user":
            if txt.startswith("Output:\n"):
                lines += ["<details><summary>Python output</summary>", "", "```text", txt[8:].strip(), "```", "", "</details>", ""]
            else:
                lines += ["## User", "", txt, ""]
        elif role == "assistant":
            lines += ["## Assistant", "", txt, ""]
    return "\n".join(lines).rstrip() + "\n"


def export_cmd(agent, ui, arg):
    from datetime import datetime
    from pathlib import Path

    if not agent.messages:
        return ui.dim("nothing to export yet")
    sid = getattr(agent, "session_id", None) or datetime.now().strftime("%Y%m%d-%H%M%S")
    target = Path(arg.strip()).expanduser() if arg.strip() else Path(f"waza-{sid}.md")
    try:
        _write_export(target, _render_markdown_export(agent, sid), overwrite=True)
        ui.say(f"exported {len(agent.messages)} messages to {target}")
    except OSError as e:
        ui.warn(f"export failed: {e}")


def diff_cmd(ui, arg):
    import shlex
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

    if susp := git_dir_is_suspicious():
        return ui.warn(f"refused to run git: {susp}")

    try:
        extra = shlex.split(arg) if arg.strip() else []
    except ValueError as e:
        return ui.warn(f"invalid /diff arguments: {e}")
    git_env = clean_env()
    try:
        st = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "status", "-sb"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=5,
        )
        if st.returncode != 0:
            return ui.warn((st.stderr or "not a git repository").strip())
        diff = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "diff", "--no-ext-diff", *extra],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return ui.warn(f"git unavailable: {e}")
    status_lines = [ln for ln in st.stdout.splitlines() if ln.strip()]
    if status_lines:
        ui.dim("\n".join(status_lines[:30]))
    if diff.returncode != 0:
        return ui.warn((diff.stderr or f"git diff exited {diff.returncode}").strip())
    body = diff.stdout.strip()
    if not body:
        return ui.dim("working tree clean (use /diff --cached for staged changes)")
    all_lines = body.splitlines()
    shown = "\n".join(all_lines[:240])
    if len(all_lines) > 240:
        shown += f"\n… [{len(all_lines) - 240} more lines; use /diff --stat or /diff <path>]"
    if hasattr(ui, "show_diff"):
        ui.show_diff(shown)
    else:
        ui.say(shown)


def _unquote_diff_path(raw: str) -> str:
    s = raw.strip().split("\t", 1)[0].strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    if s.startswith(("a/", "b/")):
        s = s[2:]
    return s


def _strip_sensitive_diff(diff_text: str) -> tuple[str, list[str]]:
    """Drop diff sections touching sensitive credential files so /review and /commit never leak secrets."""
    if not diff_text:
        return "", []
    kept: list[str] = []
    skipped: list[str] = []
    cur_lines: list[str] = []
    cur_paths: list[str] = []

    def _flush():
        if not cur_lines:
            return
        for p in cur_paths:
            if p and p != "/dev/null" and _is_sensitive_path(Path(p)):
                if p not in skipped:
                    skipped.append(p)
                return
        kept.append("".join(cur_lines))

    in_header = True
    for ln in diff_text.splitlines(keepends=True):
        if ln.startswith("diff --git "):
            _flush()
            in_header = True
            cur_lines = [ln]
            cur_paths = []
            # Fallback parse from `diff --git a/... b/...` (handles spaces via ` b/` split).
            body = ln[len("diff --git ") :].strip()
            if ' "' in body or body.startswith('"'):
                import shlex

                try:
                    toks = shlex.split(body)
                except ValueError:
                    toks = body.split()
                for tok in toks[:2]:
                    cur_paths.append(_unquote_diff_path(tok))
            elif " b/" in body:
                left, _, right = body.partition(" b/")
                cur_paths.append(_unquote_diff_path(left))
                cur_paths.append(_unquote_diff_path("b/" + right))
            else:
                parts = body.split()
                for tok in parts[:2]:
                    cur_paths.append(_unquote_diff_path(tok))
        else:
            cur_lines.append(ln)
            if ln.startswith("@@ "):
                in_header = False
            elif in_header:
                for prefix in ("--- ", "+++ ", "rename from ", "rename to ", "copy from ", "copy to "):
                    if ln.startswith(prefix):
                        cand = _unquote_diff_path(ln[len(prefix) :])
                        if cand and cand != "/dev/null":
                            cur_paths.append(cand)
                        break
    _flush()
    return "".join(kept), skipped


def _collect_git_diff(diff_args: list[str], *, max_chars: int = 18_000) -> tuple[str, str, list[str], str | None]:
    """Return (status_text, diff_text, skipped_sensitive_paths, error_message)."""
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

    if susp := git_dir_is_suspicious():
        return "", "", [], f"refused to run git: {susp}"

    git_env = clean_env()
    try:
        st = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "status", "-sb"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=8,
        )
        if st.returncode != 0:
            return "", "", [], (st.stderr or "not a git repository").strip()
        diff = subprocess.run(
            [
                "git",
                *SAFE_GIT_FLAGS,
                "-c",
                "core.quotepath=false",
                "-c",
                "diff.mnemonicPrefix=false",
                "-c",
                "diff.noprefix=false",
                "diff",
                "--no-ext-diff",
                *diff_args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return "", "", [], f"git unavailable: {e}"
    if diff.returncode != 0:
        return st.stdout.strip(), "", [], (diff.stderr or f"git diff exited {diff.returncode}").strip()
    clean_diff, skipped = _strip_sensitive_diff(diff.stdout)
    if len(clean_diff) > max_chars:
        clean_diff = clean_diff[:max_chars] + f"\n\n... [diff truncated at {max_chars} chars; narrow with /review <path>]"
    return st.stdout.strip(), clean_diff.strip(), skipped, None


def _parse_portable_tool(text: str, filename_stem: str = "") -> tuple[str, str, str]:
    """Extract (name, fn_source, test_body) from a portable .py tool file without executing it."""
    import ast
    import textwrap

    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        raise ValueError(f"syntax error on line {e.lineno}: {e.msg}") from None

    lines = text.splitlines()
    top_funcs = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    tests = {n.name: n for n in top_funcs if n.name.startswith("test_")}
    candidates = [n for n in top_funcs if not n.name.startswith(("_", "test_"))]
    if not candidates:
        raise ValueError("no top-level tool function found (expected `def <name>(...)` and `def test_<name>():`)")

    fn_node = next((n for n in candidates if n.name == filename_stem), None)
    if fn_node is None:
        with_test = [n for n in candidates if f"test_{n.name}" in tests]
        if len(with_test) == 1:
            fn_node = with_test[0]
        elif len(candidates) == 1:
            fn_node = candidates[0]
        else:
            raise ValueError(f"multiple functions found ({', '.join(n.name for n in candidates)}); name file `<tool>.py`")

    name = fn_node.name
    test_node = tests.get(f"test_{name}")
    if test_node is None:
        raise ValueError(f"missing required `def test_{name}():` verification function")

    fn_start = (fn_node.decorator_list[0].lineno if fn_node.decorator_list else fn_node.lineno) - 1
    fn_end = fn_node.end_lineno or len(lines)
    fn_source = "\n".join(lines[fn_start:fn_end]).strip()

    if not test_node.body:
        raise ValueError(f"`test_{name}` has an empty body")
    if test_node.body[0].lineno == test_node.lineno:
        # Single-line suite: `def test_foo(): assert foo(1) == 2`
        test_body = "\n".join(ast.unparse(stmt) for stmt in test_node.body).strip()
    else:
        tb_start = test_node.body[0].lineno - 1
        tb_end = test_node.end_lineno or len(lines)
        test_body = textwrap.dedent("\n".join(lines[tb_start:tb_end])).strip()
    return name, fn_source, test_body


def _write_export(path: Path, text: str, *, overwrite: bool) -> None:
    """Write an exported file without following a symlink at (or a symlinked directory on the way to) the target.

    Sandboxed code can write the workspace, so it can plant `./NAME.py -> ~/.zshrc` and wait for an export.
    """
    import secrets
    import stat

    parent = path.parent
    real_parent = parent.resolve()
    if not path.is_absolute() and Path(os.path.abspath(parent)) != real_parent:
        cwd = Path.cwd().resolve()
        if real_parent != cwd and cwd not in real_parent.parents:
            raise OSError(f"refused: {parent} leads through a symlink to {real_parent}, outside the workspace")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise OSError(f"refused to write through symlink {path}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"refused: {path} exists and is not a regular file")
        if not overwrite:
            raise FileExistsError(f"{path} already exists")
    parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if not overwrite:
        with os.fdopen(os.open(real_parent / path.name, flags, 0o666), "wb") as f:
            f.write(data)
        return
    # Write a fresh file and rename it over the target: rename replaces a symlink, it never writes through one.
    tmp = real_parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    try:
        with os.fdopen(os.open(tmp, flags, 0o666), "wb") as f:
            f.write(data)
        os.replace(tmp, real_parent / path.name)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def tools_export_file(tb, name: str, target: str = "", *, force: bool = False) -> Path:
    if not name or not name.isidentifier():
        raise ValueError(f"{name!r} is not a valid tool name")
    try:
        content = tb.read_tool(name)
    except OSError:
        raise FileNotFoundError(f"no tool named {name}") from None
    out_path = Path(target).expanduser() if target else Path(f"{name}.py")
    if out_path.is_dir():
        out_path = out_path / f"{name}.py"
    try:
        _write_export(out_path, content, overwrite=force)
    except FileExistsError:
        try:
            same = not out_path.is_symlink() and out_path.read_text(encoding="utf-8") == content
        except (OSError, UnicodeDecodeError):
            same = False
        if not same:
            raise FileExistsError(f"{out_path} already exists (add --force to overwrite it)") from None
    return out_path


def tools_import_file(session, source_path: str) -> tuple[bool, str, str]:
    """Parse a .py tool file and verify+install it inside the sandboxed session via make_tool."""
    p = Path(source_path).expanduser()
    if p.is_symlink() or not p.is_file():
        return False, "", f"file not found: {source_path}"
    if _is_sensitive_path(p):
        return False, "", f"refused sensitive file: {p.name}"
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as e:
        return False, "", f"could not read {p}: {e}"
    try:
        name, fn_source, test_body = _parse_portable_tool(raw, p.stem)
    except ValueError as e:
        return False, "", str(e)
    before_new = len(getattr(session, "new", ()))
    code = (
        f"{fn_source}\n\n"
        "_waza_import_res = None\n"
        "try:\n"
        f"    _waza_import_res = make_tool({name}, {test_body!r})\n"
        "    if isinstance(_waza_import_res, str) and _waza_import_res:\n"
        "        print(_waza_import_res)\n"
        "finally:\n"
        "    globals().pop('_waza_import_res', None)\n"
    )
    res = session.run(code)
    out = res[0] if isinstance(res, tuple) and len(res) >= 1 else ""
    msg = (out or "").strip()
    if getattr(session, "error", None):
        return False, name, msg or str(session.error)
    added = list(getattr(session, "new", ()))[before_new:]
    if name in added:
        return True, name, msg or f"kept {name}"
    return False, name, msg or f"tool {name} was not kept"


def tools_slash_cmd(agent, ui, arg: str):
    """/tools [show|test|approve|rm|export|import]: inspect, test, approve, retire, export, or import made tools (0 tokens)."""
    import shlex
    from .toolbox import Toolbox, approve_sources

    tb = Toolbox(agent.session.home / "tools")
    raw = arg.strip()
    if not raw:
        names = tb.names()
        if not names:
            return ui.say("no tools made yet")
        stats = tb.stats()
        unapproved = set(getattr(getattr(agent.session, "toolbox", None), "unapproved", ()))
        rows = [f"{len(names)} tools in {tb.root}"]
        for n in tb.ranked(names):
            sig, doc = outline(tb.path(n), n)
            s = stats.get(n, {})
            tier = tb.tier(s, stats.get("_tasks", 0))
            unapp = f" · unapproved (/tools approve {n})" if n in unapproved else ""
            rows.append(f"  {sig}\n      {doc}  [{tier} · used {s.get('uses', 0)}, failed {s.get('fails', 0)}, v{s.get('version', 1)}{unapp}]")
        return ui.say("\n".join(rows))

    try:
        toks = shlex.split(raw)
    except ValueError as e:
        return ui.warn(f"invalid /tools arguments: {e}")
    sub, rest = toks[0].lower(), toks[1:]

    if sub == "show":
        if not rest or not rest[0].isidentifier():
            return ui.warn("usage: /tools show NAME")
        try:
            text = tb.read_tool(rest[0])
        except OSError:
            return ui.warn(f"no tool named {rest[0]}")
        return ui.say(text.rstrip())

    if sub == "rm":
        if not rest or not rest[0].isidentifier():
            return ui.warn("usage: /tools rm NAME")
        ok = tb.retire(rest[0])
        if ok:
            if hasattr(agent.session, "made") and isinstance(agent.session.made, dict):
                agent.session.made.pop(rest[0], None)
            if hasattr(agent.session, "_listing_cache"):
                agent.session._listing_cache = None
            try:
                agent.session.run(f"globals().pop({rest[0]!r}, None)")
            except Exception:
                pass
            agent.refresh_system()
            refresh_subs = getattr(ui, "refresh_subs", None)
            if callable(refresh_subs):
                refresh_subs()
            ui.say(f"retired tool `{rest[0]}`")
        else:
            ui.warn(f"no tool named {rest[0]}")
        return

    if sub == "test":
        target = rest[0] if rest else None
        if target and not target.isidentifier():
            return ui.warn("usage: /tools test [NAME]")
        t0 = time.monotonic()
        try:
            with _busy(ui):
                ui.event("working", ("Testing tools", target or "all"))
                results = agent.session.check_all()
        except Exception as e:
            return ui.warn(f"tool test error: {e}")
        if target:
            results = [(n, err) for n, err in results if n == target]
            if not results:
                return ui.warn(f"no tool named {target}")
        if not results:
            return ui.say("no tools made yet")
        lines = []
        failed = 0
        for n, err in results:
            failed += bool(err)
            lines.append(f"{'FAIL' if err else 'ok  '} {n}")
            if err:
                lines.extend("     " + ln for ln in err.splitlines()[-6:])
        dt = time.monotonic() - t0
        summary = f"{len(results) - failed}/{len(results)} tool tests passed · {dt:.2f}s · 0 tokens"
        if failed:
            ui.warn("\n".join(lines) + f"\n{summary}")
        else:
            ui.say("\n".join(lines) + f"\n{summary}")
        return

    if sub == "export":
        if not rest:
            return ui.warn("usage: /tools export NAME [PATH] [--force]")
        force = any(t in ("--force", "-f") for t in rest)
        rest = [t for t in rest if t not in ("--force", "-f")]
        if not rest:
            return ui.warn("usage: /tools export NAME [PATH] [--force]")
        try:
            out_path = tools_export_file(tb, rest[0], rest[1] if len(rest) > 1 else "", force=force)
        except (ValueError, FileNotFoundError, OSError) as e:
            return ui.warn(f"export failed: {e}")
        return ui.say(f"exported tool `{rest[0]}` to {out_path}")

    if sub == "import":
        if not rest:
            return ui.warn("usage: /tools import PATH")
        try:
            with _busy(ui):
                ui.event("working", ("Verifying tool", rest[0]))
                ok, name, msg = tools_import_file(agent.session, rest[0])
        except Exception as e:
            return ui.warn(f"import failed: {e}")
        if ok:
            if hasattr(agent.session, "_listing_cache"):
                agent.session._listing_cache = None
            refresh_subs = getattr(ui, "refresh_subs", None)
            if callable(refresh_subs):
                refresh_subs()
            ui.say(f"imported `{name}` (sandbox tests passed): {msg}")
        else:
            ui.warn(f"tool import rejected{f' (`{name}`)' if name else ''}: {msg}")
        return

    if sub == "history":
        if len(rest) > 1:
            return ui.warn("usage: /tools history [NAME]")
        target = rest[0] if rest else None
        if target and not target.isidentifier():
            return ui.warn("usage: /tools history [NAME]")
        entries = tb.history(target, limit=25)
        if not entries:
            return ui.dim(f"no tool history recorded{f' for `{target}`' if target else ''}")
        return ui.say(_format_tool_history(entries))

    if sub == "rollback":
        if not rest or len(rest) > 2 or not rest[0].isidentifier():
            return ui.warn("usage: /tools rollback NAME [VERSION]")
        if not sync_permission(agent, ui):
            return
        if getattr(agent.policy, "read_only", False):
            return ui.warn("cannot roll back tools in read-only sandbox; run /sandbox on first")
        target = rest[0]
        ver = None
        if len(rest) == 2:
            ver = _parse_tool_version(rest[1])
            if ver is None:
                return ui.warn("version must be a positive integer (e.g. `1` or `v1`)")
        try:
            with _busy(ui):
                ui.event("working", ("Verifying rollback", target))
                ok, msg = agent.session.rollback_tool(target, version=ver)
        except Exception as e:
            return ui.warn(f"rollback failed: {e}")
        if ok:
            if hasattr(agent.session, "_listing_cache"):
                agent.session._listing_cache = None
            agent.refresh_system(notice=f"rolled back tool `{target}`; updated version is loaded in Python")
            refresh_subs = getattr(ui, "refresh_subs", None)
            if callable(refresh_subs):
                refresh_subs()
            ui.say(msg)
        else:
            ui.warn(msg)
        return

    if sub == "approve":
        if not rest or any(not n.isidentifier() for n in rest):
            return ui.warn("usage: /tools approve NAME [NAME...]")
        sources: list[tuple[str, str]] = []
        for target in rest:
            try:
                sources.append((target, tb.read_tool(target)))
            except (OSError, UnicodeDecodeError):
                return ui.warn(f"no readable tool named {target}")
        try:
            approve_sources([src for _, src in sources])
        except OSError as e:
            return ui.warn(f"could not save approval: {e}")
        approved_names: list[str] = []
        session_tb = getattr(agent.session, "toolbox", None)
        for target, _ in sources:
            if session_tb is not None and hasattr(agent.session, "repl"):
                session_tb.unapproved.discard(target)
                loaded = session_tb.load(agent.session.repl.ns, target)
                if loaded and hasattr(agent.session, "made") and isinstance(agent.session.made, dict):
                    agent.session.made.update(loaded)
            approved_names.append(target)
        if hasattr(agent.session, "_listing_cache"):
            agent.session._listing_cache = None
        agent.refresh_system(notice=f"approved tool(s): {', '.join(approved_names)}; they can now be called in Python")
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say("approved tool" + ("s" if len(approved_names) != 1 else "") + ": " + ", ".join(f"`{n}`" for n in approved_names))

    ui.warn("usage: /tools [show NAME | test [NAME] | history [NAME] | rollback NAME [V] | approve NAME | rm NAME | export NAME [PATH] [--force] | import PATH]")


def plan_cmd(agent, ui, arg: str):
    """/plan [TASK|go|clear]: read-only planning mode before making edits; /plan go executes the plan."""
    raw = arg.strip()
    if not raw:
        active = getattr(agent, "active_plan", None)
        if not active:
            return ui.dim("no active plan — use `/plan <task>` to draft a read-only plan, then `/plan go` to execute")
        ui.say(f"Active plan for: {active['task']}\n\n{active['plan']}")
        ui.dim("run `/plan go [extra note]` to execute, or `/plan clear` to drop")
        return

    low = raw.lower()
    if low == "clear":
        agent.active_plan = None
        return ui.say("cleared active plan")

    if low == "go" or low.startswith("go "):
        active = getattr(agent, "active_plan", None)
        if not active:
            return ui.warn("no active plan to execute — run `/plan <task>` first")
        extra = raw[2:].strip()
        extra_note = f"\n\nAdditional user guidance before execution:\n{extra}" if extra else ""
        prompt = (
            "Execute the approved implementation plan below. Make the edits cleanly, "
            "run verification tests, and report concrete results.\n\n"
            f"Original task: {active['task']}\n\n"
            f"Approved plan:\n{active['plan']}"
            f"{extra_note}"
        )
        r = run_task(agent, ui, prompt, detect_images=False)
        if r is not None and r.completed:
            agent.active_plan = None
        return

    prompt = (
        "PLAN MODE (READ-ONLY — DO NOT MODIFY, WRITE, OR DELETE ANY WORKSPACE FILES).\n"
        "Inspect the relevant code and files using read-only Python/search, then produce a crisp, concrete implementation plan:\n"
        "1. Files to modify or create (exact paths)\n"
        "2. Key design decisions and edge cases\n"
        "3. Ordered implementation steps\n"
        "4. Verification commands/tests\n\n"
        f"Task to plan:\n{raw}"
    )
    r = run_task(agent, ui, prompt, readonly=True)
    new_answer = (r.answer if r is not None and r.completed and r.answer else "").strip()
    if new_answer:
        agent.active_plan = {"task": raw, "plan": new_answer}
        ui.dim("plan saved — review above, then run `/plan go` to execute or `/plan clear` to drop")


def review_cmd(agent, ui, arg: str):
    """/review [BASE|--staged|PATH]: review git changes for bugs, edge cases, and security issues."""
    import shlex

    try:
        toks = shlex.split(arg) if arg.strip() else []
    except ValueError as e:
        return ui.warn(f"invalid /review arguments: {e}")

    staged = "--staged" in toks or "--cached" in toks
    extra = [t for t in toks if t not in ("--staged", "--cached")]
    if staged:
        diff_args = ["--cached", *extra]
        scope = "staged changes" + (f" ({' '.join(extra)})" if extra else "")
    elif extra:
        # If the first arg looks like an existing workspace path rather than a git ref, diff vs HEAD.
        if len(extra) == 1 and not extra[0].startswith("-") and Path(extra[0]).exists():
            diff_args = ["HEAD", "--", extra[0]]
        else:
            diff_args = extra
        scope = " ".join(extra)
    else:
        diff_args = ["HEAD"]
        scope = "uncommitted changes vs HEAD"

    status_text, diff_text, skipped, err = _collect_git_diff(diff_args)
    if err and (diff_args == ["HEAD"] or (len(diff_args) == 3 and diff_args[:2] == ["HEAD", "--"])):
        # Repo with no commits yet: fall back to staged/unstaged diff.
        fallback_tail = diff_args[2:] if len(diff_args) == 3 else []
        status_text, diff_text, skipped, err = _collect_git_diff(["--cached", "--", *fallback_tail] if fallback_tail else ["--cached"])
        if not err and not diff_text:
            status_text, diff_text, skipped, err = _collect_git_diff(["--", *fallback_tail] if fallback_tail else [])
    if err:
        return ui.warn(err)
    if skipped:
        ui.dim(f"skipped sensitive file(s) from diff: {', '.join(skipped)}")
    untracked = [ln[3:].strip() for ln in status_text.splitlines() if ln.startswith("?? ")] if (not staged and not extra) else []
    if not diff_text and not untracked:
        return ui.dim(f"nothing to review ({scope} is clean)")
    untracked_note = (
        "\n\nUntracked files (inspect with read() if relevant):\n" + "\n".join(f"- {u}" for u in untracked[:30])
        if untracked
        else ""
    )

    prompt = (
        f"Perform a rigorous code review of {scope}. Do NOT modify any files.\n"
        "Report only concrete findings ordered by severity (P0 / P1 / P2) with exact file paths, line context, "
        "impact, and specific fix. Focus on correctness bugs, edge cases, regressions, concurrency/resource leaks, "
        "and security/sandbox risks. If the diff looks solid, say so concisely without filler.\n\n"
        f"Git status:\n```text\n{status_text[:2000]}\n```\n\n"
        f"Git diff:\n```diff\n{diff_text or '(no tracked diff)'}\n```"
        f"{untracked_note}"
    )
    run_task(agent, ui, prompt, readonly=True, detect_images=False)


def _draft_commit_message(agent, diff_text: str, status_text: str, hint: str = "") -> str:
    """Single-shot text call to draft a conventional commit message without running any code."""
    system = (
        "You write concise, accurate git commit messages in Conventional Commits format "
        "(e.g. `feat(cli): add /review and /commit commands`, `fix(tui): replace stale banner art`).\n"
        "Rules:\n"
        "- Output ONLY the raw commit message text (no markdown fences, no commentary).\n"
        "- Subject line <= 72 chars, imperative mood, lowercase type.\n"
        "- Add a short bullet body ONLY if multiple distinct changes need clarification.\n"
        "- Base the message strictly on the provided diff."
    )
    hint_line = f"\nUser hint: {hint}\n" if hint else ""
    user_msg = f"{hint_line}Git status:\n{status_text[:1500]}\n\nStaged diff:\n{diff_text}"
    reply = agent.model(system, [{"role": "user", "content": user_msg}])
    reply_usage = getattr(reply, "usage", None)
    if isinstance(reply_usage, dict) and reply_usage:
        for uk, uv in reply_usage.items():
            if isinstance(uv, (int, float)):
                agent.total[uk] = agent.total.get(uk, 0) + uv
        try:
            agent.emit("usage", reply_usage)
        except Exception:
            pass
    text = (getattr(reply, "text", None) or str(reply or "")).strip()
    if text.startswith("```"):
        body_lines = text.splitlines()
        if body_lines and body_lines[0].startswith("```"):
            body_lines = body_lines[1:]
        if body_lines and body_lines[-1].strip() == "```":
            body_lines = body_lines[:-1]
        text = "\n".join(body_lines).strip()
    return text


def commit_cmd(agent, ui, arg: str):
    """/commit [-a|--all] [HINT]: draft a commit message from git diff and commit only on explicit approval."""
    import shlex
    import subprocess
    from .sandbox import clean_env

    if isinstance(agent.model, models.Unconnected):
        return ui.warn(waiting_line(agent.model))

    try:
        toks = shlex.split(arg) if arg.strip() else []
    except ValueError as e:
        return ui.warn(f"invalid /commit arguments: {e}")

    stage_all = False
    hint_parts = []
    for t in toks:
        if t in ("-a", "--all"):
            stage_all = True
        else:
            hint_parts.append(t)
    hint = " ".join(hint_parts).strip()

    diff_args = ["HEAD"] if stage_all else ["--cached"]
    status_text, diff_text, skipped, err = _collect_git_diff(diff_args, max_chars=14_000)
    if err and stage_all:
        # Unborn repository (no HEAD yet): inspect staged changes first, then unstaged.
        status_text, diff_text, skipped, err = _collect_git_diff(["--cached"], max_chars=14_000)
        if not err and not diff_text:
            status_text, diff_text, skipped, err = _collect_git_diff([], max_chars=14_000)
    if err:
        return ui.warn(err)
    if skipped:
        ui.dim(f"omitted sensitive file(s) from commit prompt: {', '.join(skipped)}")
    if not diff_text:
        if status_text:
            ui.dim(status_text)
        return ui.warn("nothing staged to commit — run `git add ...` or `/commit -a` to include tracked modifications")

    try:
        with _busy(ui):
            ui.event("working", ("Drafting commit", "git diff"))
            msg = _draft_commit_message(agent, diff_text, status_text, hint)
    except KeyboardInterrupt:
        return ui.warn("commit draft cancelled")
    except Exception as e:
        return ui.warn(f"could not draft commit message: {type(e).__name__}: {e}")

    if not msg:
        return ui.warn("model returned an empty commit message")

    ui.say(f"Proposed commit message{' (will stage tracked changes with -a)' if stage_all else ''}:\n\n{msg}")

    action = None
    if hasattr(ui, "pick"):
        picked = ui.pick(
            "commit",
            [
                {"title": "Commit with this message", "value": "commit", "group": "action", "mark": "●", "note": "run git commit"},
                {"title": "Edit commit message", "value": "edit", "group": "action", "mark": " ", "note": "replace message before committing"},
                {"title": "Cancel", "value": "cancel", "group": "action", "mark": " ", "note": "abort without committing"},
            ],
            current="commit",
            hint=lambda _: "enter select · esc cancel",
        )
        action = picked[1]["value"] if picked is not None else "cancel"
    elif hasattr(ui, "line"):
        ans = (ui.line("Commit? [y/edit/N] ") or "").strip().lower()
        if ans in ("y", "yes"):
            action = "commit"
        elif ans in ("e", "edit"):
            action = "edit"
        else:
            action = "cancel"
    else:
        return ui.dim("non-interactive UI: copy the message above and run `git commit` manually")

    if action == "edit":
        subject, _, body = msg.partition("\n")
        edited = (ui.line("Commit message: ", default=subject) or "").strip() if hasattr(ui, "line") else ""
        if not edited:
            return ui.dim("commit cancelled")
        # The prompt is prefilled with the subject only; keep the drafted body unless a full message was typed.
        keep_body = bool(body.strip()) and "\n" not in edited
        msg = edited + (f"\n\n{body.strip()}" if keep_body else "")
        if keep_body:
            ui.dim("kept the drafted message body below the edited subject")
        action = "commit"

    if action != "commit":
        return ui.dim("commit cancelled")

    from .sandbox import git_dir_is_suspicious

    if susp := git_dir_is_suspicious():
        return ui.warn(f"refused to run git commit: {susp}")

    git_env = clean_env(
        keep=(
            "GIT_AUTHOR_NAME",
            "GIT_AUTHOR_EMAIL",
            "GIT_AUTHOR_DATE",
            "GIT_COMMITTER_NAME",
            "GIT_COMMITTER_EMAIL",
            "GIT_COMMITTER_DATE",
            "SSH_AUTH_SOCK",
            "GPG_TTY",
        )
    )
    try:
        commit_args = ["git", "-c", "core.fsmonitor=false", "-c", "core.pager=cat", "commit"]
        if stage_all:
            commit_args.append("-a")
        commit_args.extend(["-F", "-"])
        with _busy(ui):
            ui.event("working", ("Committing", msg.splitlines()[0][:48]))
            cp = subprocess.run(
                commit_args,
                input=msg + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=git_env,
                timeout=30,
            )
    except KeyboardInterrupt:
        return ui.warn("git commit interrupted")
    except (OSError, subprocess.SubprocessError) as e:
        return ui.warn(f"git commit failed: {e}")

    if cp.returncode != 0:
        return ui.warn((cp.stderr or cp.stdout or f"git commit exited {cp.returncode}").strip())
    first_line = (cp.stdout or "").strip().splitlines()[0] if (cp.stdout or "").strip() else "committed"
    ui.say(first_line)


def init_cmd(agent, ui, arg: str):
    """/init [--force] [WAZA.md|AGENTS.md]: inspect repository and generate concise project instructions."""
    import shlex

    try:
        toks = shlex.split(arg) if arg.strip() else []
    except ValueError as e:
        return ui.warn(f"invalid /init arguments: {e}")

    force = "--force" in toks or "-f" in toks
    names = [t for t in toks if t not in ("--force", "-f")]
    target_name = names[0] if names else "WAZA.md"
    if Path(target_name).name != target_name or target_name not in ("WAZA.md", "AGENTS.md", "CLAUDE.md"):
        return ui.warn("target must be WAZA.md, AGENTS.md, or CLAUDE.md in the workspace root")

    target = Path.cwd() / target_name
    if target.is_symlink():
        return ui.warn(f"refused to overwrite symlink {target_name}")
    if target.exists() and not force:
        return ui.warn(f"{target_name} already exists — pass `/init --force {target_name}` to regenerate")

    top_entries = sorted(p.name + ("/" if p.is_dir() else "") for p in Path.cwd().iterdir() if not p.name.startswith("."))[:40]
    detected_test = _detect_test_cmd(Path.cwd())
    test_hint = " ".join(detected_test) if detected_test else "(inspect project config)"
    prompt = (
        f"Inspect this repository (read key manifests like pyproject.toml, package.json, Cargo.toml, go.mod, Makefile, "
        f"README, and CI workflows) and write a crisp, factual `{target_name}` in the workspace root.\n"
        "Keep it under 80 lines, concrete and immediately useful for coding agents:\n"
        "- Architecture & key directories\n"
        "- Exact setup, build, test, and lint commands (verified from repo configs)\n"
        "- Code conventions and common pitfalls\n"
        "No generic boilerplate or filler.\n\n"
        f"Top-level entries: {', '.join(top_entries)}\n"
        f"Detected test runner: {test_hint}"
    )
    run_task(agent, ui, prompt, detect_images=False)
    if target.is_file() and not target.is_symlink():
        from .agent import project_instructions

        fresh = project_instructions()
        agent._instructions = fresh
        agent.refresh_system(notice=f"reloaded project instructions from {target_name}\n{fresh.strip()}" if fresh.strip() else "")
        ui.dim(f"{target_name} ready and loaded into this session")


def memory_cmd(agent, ui, arg: str):
    """/memory [list|add TEXT|global TEXT|search QUERY|rm ID|clear [project|global|all]]: persistent cross-session memory (0 tokens)."""
    from . import memory

    raw = arg.strip()
    home = agent.session.home
    if not raw or raw.lower() == "list":
        proj, glob = memory.load_all(home)
        if not proj and not glob:
            return ui.dim("no saved memories yet — use `/memory add <fact>` or `/memory global <preference>`")
        lines: list[str] = []
        if proj:
            lines.append(f"project memories ({tilde(memory.project_path(home))}):")
            for it in proj:
                lines.append(f"  [p{it['id']}] {it['text']}")
        if glob:
            lines.append(f"global memories ({tilde(memory.global_path())}):")
            for it in glob:
                lines.append(f"  [g{it['id']}] {it['text']}")
        ui.say("\n".join(lines))
        ui.dim("/memory add TEXT · /memory global TEXT · /memory rm p1|g1 · /memory search QUERY")
        return

    parts = raw.split(None, 1)
    sub = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    def _add_note(scope: str, text: str):
        entry, created = memory.add(home, text, scope=scope)
        pref = "g" if scope == "global" else "p"
        agent.reload_memory(f"remembered [{pref}{entry['id']}]: {entry['text']}" if created else "")
        return ui.say(
            f"remembered [{pref}{entry['id']}] ({scope}): {entry['text']}"
            if created
            else f"already remembered [{pref}{entry['id']}]: {entry['text']}"
        )

    if sub in ("add", "project"):
        if not rest:
            return ui.warn("usage: /memory add <fact or rule>")
        return _add_note("project", rest)

    if sub == "global":
        if not rest:
            return ui.warn("usage: /memory global <preference or fact>")
        return _add_note("global", rest)

    if sub in ("rm", "remove", "del", "delete"):
        if not rest:
            return ui.warn("usage: /memory rm <p1|g1|ID|text>")
        removed = memory.remove(home, rest)
        if removed is None:
            return ui.warn(f"no memory matching {rest!r}")
        prefix = "g" if removed["scope"] == "global" else "p"
        agent.reload_memory(f"forgot [{prefix}{removed['id']}]: {removed['text']}")
        return ui.say(f"forgot [{prefix}{removed['id']}] ({removed['scope']}): {removed['text']}")

    if sub in ("search", "find"):
        hits = memory.search(home, rest)
        if not hits:
            return ui.dim(f"no memories matching {rest!r}")
        return ui.say("\n".join(f"[{'g' if h['scope'] == 'global' else 'p'}{h['id']}] ({h['scope']}) {h['text']}" for h in hits))

    if sub == "clear":
        if rest and rest.lower() not in ("project", "global", "all"):
            return ui.warn("usage: /memory clear [project|global|all]")
        scope = rest.lower() if rest else "project"
        n = memory.clear(home, scope=scope)
        if n:
            agent.reload_memory(f"cleared {n} {scope} memories")
            return ui.say(f"cleared {n} {scope} memor{'y' if n == 1 else 'ies'}")
        return ui.dim(f"no {scope} memories to clear")

    # Shorthand: `/memory <text>` adds directly to project memory.
    _add_note("project", raw)


def mcp_slash_cmd(agent, ui, arg: str):
    """/mcp [list|tools [SERVER]|trust NAME|add [--global] NAME CMD [ARGS...]|rm NAME|reload]: manage external MCP servers (0 tokens)."""
    import shlex
    from . import mcp_client

    raw = arg.strip()
    home = agent.session.home
    hub = getattr(agent, "_mcp_hub", None)
    if not raw or raw.lower() == "list":
        configs = mcp_client.load_servers(home)
        if not configs:
            return ui.dim(
                "no external MCP servers configured — run `/mcp add <name> <command> [args...]` "
                "or edit .waza/mcp.json / ~/.config/waza/mcp.json"
            )
        lines = [f"{len(configs)} external MCP server{'s' if len(configs) != 1 else ''}:"]
        untrusted: list[str] = []
        for name in sorted(configs):
            c = configs[name]
            cmd_s = " ".join([c["command"], *c["args"]])
            trusted = bool(c.get("trusted", True))
            if not trusted:
                untrusted.append(name)
            state = f"{c['scope']} · untrusted" if not trusted else c["scope"]
            lines.append(f"  {name} ({state})  {cmd_s}")
        ui.say("\n".join(lines))
        if untrusted:
            ui.dim(f"waiting for approval: {', '.join(untrusted)} · review its command, then run `/mcp trust {untrusted[0]}`")
        else:
            ui.dim("/mcp tools [SERVER] inspects tools · call from Python via mcp_call(server, tool, args)")
        return

    try:
        toks = shlex.split(raw)
    except ValueError as e:
        return ui.warn(f"invalid /mcp arguments: {e}")
    sub, rest = toks[0].lower(), toks[1:]

    if sub == "tools":
        target = rest[0] if rest else ""
        if hub is None:
            return ui.warn("MCP client hub is not attached to this agent")
        try:
            with _busy(ui):
                ui.event("working", ("Querying MCP", target or "all servers"))
                out = hub.list_tools(target)
        except Exception as e:
            return ui.warn(f"MCP error: {e}")
        return ui.say(out)

    if sub == "add":
        scope = "project"
        args_list = list(rest)
        if args_list and args_list[0] in ("--global", "-g"):
            scope = "global"
            args_list = args_list[1:]
        if len(args_list) < 2:
            return ui.warn("usage: /mcp add [--global] NAME COMMAND [ARGS...]")
        sname, cmd_bin, cmd_args = args_list[0], args_list[1], args_list[2:]
        try:
            cfg_path = mcp_client.add_server(home, sname, cmd_bin, cmd_args, scope=scope)
        except (ValueError, OSError) as e:
            return ui.warn(f"could not add MCP server: {e}")
        if hub is not None:
            hub.reload()
        agent.refresh_system(notice=f"added MCP server '{sname}'; inspect with mcp_tools('{sname}') and call with mcp_call('{sname}', tool, args)")
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say(f"added MCP server `{sname}` ({scope}) in {tilde(cfg_path)}; run `/mcp tools {sname}` to inspect")

    if sub in ("rm", "remove", "del"):
        if not rest:
            return ui.warn("usage: /mcp rm NAME")
        removed_scope = mcp_client.remove_server(home, rest[0])
        if removed_scope is None:
            return ui.warn(f"no MCP server named {rest[0]!r}")
        if hub is not None:
            hub.reload()
        agent.refresh_system(notice=f"removed MCP server '{rest[0]}'")
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say(f"removed MCP server `{rest[0]}` ({removed_scope})")

    if sub == "trust":
        if not rest:
            pending = hub.untrusted() if hub is not None else sorted(n for n, c in mcp_client.load_servers(home).items() if not c.get("trusted", True))
            hint = f" (waiting for approval: {', '.join(pending)})" if pending else ""
            return ui.warn(f"usage: /mcp trust NAME{hint}")
        target = rest[0]
        try:
            if hub is not None:
                cfg = hub.trust(target)
            else:
                configs = mcp_client.load_servers(home)
                if target not in configs:
                    avail = ", ".join(sorted(configs)) or "(none configured)"
                    raise KeyError(f"unknown MCP server {target!r}; configured: {avail}")
                cfg = configs[target]
                mcp_client.trust_server(home, target, cfg)
        except (KeyError, OSError) as e:
            return ui.warn(f"could not approve MCP server: {e}")
        cmd_s = " ".join([cfg["command"], *cfg.get("args", ())])
        env_keys = sorted((cfg.get("env") or {}).keys())
        env_note = f" (env keys: {', '.join(env_keys)})" if env_keys else ""
        agent.refresh_system(notice=f"approved MCP server '{target}'; inspect with mcp_tools('{target}') and call with mcp_call('{target}', tool, args)")
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say(f"approved MCP server `{target}`: {cmd_s}{env_note}; run `/mcp tools {target}` to inspect")

    if sub == "reload":
        names = hub.reload() if hub is not None else sorted(mcp_client.load_servers(home))
        agent.refresh_system()
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say("reloaded MCP servers: " + (", ".join(names) if names else "(none)"))

    ui.warn("usage: /mcp [list | tools [SERVER] | trust NAME | add [--global] NAME CMD [ARGS...] | rm NAME | reload]")


def _git_primary_root() -> tuple[Path | None, str | None]:
    """Return the primary git repository root (works even from inside a linked worktree)."""
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

    if susp := git_dir_is_suspicious():
        return None, f"refused to run git: {susp}"

    git_env = clean_env()
    try:
        top = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=5,
        )
        if top.returncode != 0:
            return None, (top.stderr or "not inside a git repository").strip()
        common = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"git unavailable: {e}"
    top_path = Path(top.stdout.strip()).resolve()
    if common.returncode == 0 and common.stdout.strip():
        cd = Path(common.stdout.strip())
        if not cd.is_absolute():
            cd = (Path.cwd() / cd).resolve()
        else:
            cd = cd.resolve()
        if cd.name == ".git":
            return cd.parent, None
    return top_path, None


def _list_git_worktrees() -> tuple[list[dict], str | None]:
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

    if susp := git_dir_is_suspicious():
        return [], f"refused to run git: {susp}"

    try:
        cp = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env(),
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return [], f"git unavailable: {e}"
    if cp.returncode != 0:
        return [], (cp.stderr or "not inside a git repository").strip()
    items: list[dict] = []
    cur: dict = {}
    for ln in cp.stdout.splitlines():
        if not ln.strip():
            if cur.get("path"):
                items.append(cur)
            cur = {}
        elif ln.startswith("worktree "):
            cur["path"] = Path(ln[len("worktree ") :].strip()).resolve()
        elif ln.startswith("HEAD "):
            cur["head"] = ln[len("HEAD ") :].strip()[:8]
        elif ln.startswith("branch "):
            ref = ln[len("branch ") :].strip()
            cur["branch"] = ref.removeprefix("refs/heads/")
        elif ln.strip() == "bare":
            cur["bare"] = True
        elif ln.strip() == "detached":
            cur["branch"] = "(detached)"
    if cur.get("path"):
        items.append(cur)
    return items, None


def _create_or_open_worktree(name: str = "") -> tuple[Path | None, str, bool, str | None]:
    """Create (or reuse) an isolated git worktree under `<primary>/.waza/worktrees/<slug>`.

    Returns (wt_path, branch, created, error).
    """
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env

    primary, err = _git_primary_root()
    if err or primary is None:
        return None, "", False, err or "not inside a git repository"
    raw = name.strip()
    if raw:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-.")[:48]
        if not slug:
            return None, "", False, f"invalid worktree name {name!r}"
    else:
        slug = time.strftime("wt-%Y%m%d-%H%M%S")
    branch = f"waza/{slug}"
    wt_root = primary / ".waza" / "worktrees"
    wt_path = (wt_root / slug).resolve()
    existing, _ = _list_git_worktrees()
    for item in existing:
        if item["path"] == wt_path:
            return wt_path, item.get("branch") or branch, False, None
    wt_root.mkdir(parents=True, exist_ok=True)
    from .agent import keep_private

    keep_private(primary / ".waza")
    git_env = clean_env()
    try:
        # Check if branch already exists.
        chk = subprocess.run(
            ["git", *SAFE_GIT_FLAGS, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=primary,
            env=git_env,
            timeout=5,
        )
        cmd = (
            ["git", *SAFE_GIT_FLAGS, "worktree", "add", str(wt_path), branch]
            if chk.returncode == 0
            else ["git", *SAFE_GIT_FLAGS, "worktree", "add", "-b", branch, str(wt_path)]
        )
        cp = subprocess.run(
            cmd,
            cwd=primary,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None, "", False, f"git worktree failed: {e}"
    if cp.returncode != 0:
        return None, "", False, (cp.stderr or cp.stdout or "git worktree add failed").strip()
    return wt_path, branch, True, None


def _rebind_local_policy(pol, old_cwd: Path, new_cwd: Path):
    """Replace only the old workspace dir in a local Policy.write list, keeping custom writable dirs intact."""
    from dataclasses import replace

    old_res = old_cwd.resolve()
    new_res = new_cwd.resolve()
    new_write = [new_res if p.resolve() == old_res else p for p in pol.write]
    if new_res not in [p.resolve() for p in new_write]:
        new_write.insert(0, new_res)
    return replace(pol, write=new_write)


def _switch_workspace_dir(agent, ui, target: Path) -> str | None:
    """Switch cwd and rebind local OS sandbox write permissions to target worktree (leaving cloud sandboxes intact)."""
    from .agent import project_instructions
    from .sandbox import Policy

    old_cwd = Path.cwd()
    os.chdir(target)
    if isinstance(agent.policy, Policy) and not agent.policy.is_remote:
        try:
            with _busy(ui):
                ui.event("working", ("Switching worktree", target.name))
                new_pol = _rebind_local_policy(agent.policy, old_cwd, target)
                lost = agent.set_sandbox(new_pol)
            if lost:
                ui.warn("these variables couldn't move to the new worktree sandbox: " + ", ".join(lost))
        except Exception as e:
            return f"switched directory, but could not rebind sandbox: {e}"
    saved_pol = getattr(agent, "_saved_policy", None)
    if isinstance(saved_pol, Policy) and not saved_pol.is_remote:
        agent._saved_policy = _rebind_local_policy(saved_pol, old_cwd, target)
    agent._instructions = project_instructions()
    agent.refresh_system()
    refresh = getattr(ui, "refresh_files", None)
    if callable(refresh):
        refresh()
    push = getattr(ui, "push_status", None)
    if callable(push):
        push(force=True)
    return None


def worktree_cmd(agent, ui, arg: str):
    """/worktree [list|new [NAME]|switch NAME|rm NAME [--force]]: isolate changes in a git worktree (0 tokens)."""
    import shlex
    import subprocess
    from .sandbox import SAFE_GIT_FLAGS, clean_env

    raw = arg.strip()
    if not raw or raw.lower() == "list":
        items, err = _list_git_worktrees()
        if err:
            return ui.warn(err)
        if not items:
            return ui.dim("no git worktrees found")
        cur = Path.cwd().resolve()
        lines = [f"{len(items)} git worktree{'s' if len(items) != 1 else ''}:"]
        for i, it in enumerate(items):
            mark = "●" if it["path"] == cur else " "
            tag = " (main)" if i == 0 else ""
            lines.append(f"  {mark} {it.get('branch', '?'):24} {tilde(it['path'])}{tag}")
        ui.say("\n".join(lines))
        ui.dim("/worktree new [NAME] · /worktree switch NAME|main · /worktree rm NAME [--force]")
        return

    try:
        toks = shlex.split(raw)
    except ValueError as e:
        return ui.warn(f"invalid /worktree arguments: {e}")
    sub, rest = toks[0].lower(), toks[1:]

    if sub in ("new", "add", "create"):
        name = rest[0] if rest else ""
        wt_path, branch, created, err = _create_or_open_worktree(name)
        if err or wt_path is None:
            return ui.warn(err or "could not create worktree")
        sb_err = _switch_workspace_dir(agent, ui, wt_path)
        if sb_err:
            ui.warn(sb_err)
        verb = "created and switched to" if created else "switched to existing"
        return ui.say(f"{verb} worktree `{branch}` at {tilde(wt_path)}")

    def _find_worktree(items: list[dict], query: str) -> tuple[int, dict] | None:
        ql = query.strip().lower()
        for i, it in enumerate(items):
            br = (it.get("branch") or "").lower()
            if br == ql or br == f"waza/{ql}" or it["path"].name.lower() == ql:
                return i, it
        return None

    if sub in ("switch", "use", "cd"):
        if not rest:
            return ui.warn("usage: /worktree switch <NAME|main>")
        q = rest[0].strip()
        items, err = _list_git_worktrees()
        if err:
            return ui.warn(err)
        if q.lower() in ("main", "root", "primary") and items:
            chosen = items[0]
        else:
            hit = _find_worktree(items, q)
            chosen = hit[1] if hit else None
        if chosen is None:
            return ui.warn(f"no worktree matching {q!r}; run `/worktree list`")
        sb_err = _switch_workspace_dir(agent, ui, chosen["path"])
        if sb_err:
            ui.warn(sb_err)
        return ui.say(f"switched to worktree `{chosen.get('branch', '?')}` at {tilde(chosen['path'])}")

    if sub in ("rm", "remove", "delete"):
        force = "--force" in rest or "-f" in rest
        names = [t for t in rest if t not in ("--force", "-f")]
        if not names:
            return ui.warn("usage: /worktree rm NAME [--force]")
        items, err = _list_git_worktrees()
        if err:
            return ui.warn(err)
        cur = Path.cwd().resolve()
        hit = _find_worktree(items, names[0])
        if hit is None:
            return ui.warn(f"no worktree matching {names[0]!r}")
        idx, target = hit
        if idx == 0:
            return ui.warn("refused to remove the primary repository worktree")
        if target["path"] == cur:
            return ui.warn("switch away first (`/worktree switch main`) before removing the active worktree")
        cmd = ["git", *SAFE_GIT_FLAGS, "worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(str(target["path"]))
        try:
            cp = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=clean_env(),
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return ui.warn(f"git worktree remove failed: {e}")
        if cp.returncode != 0:
            return ui.warn((cp.stderr or cp.stdout or "git worktree remove failed").strip())
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        return ui.say(f"removed worktree `{target.get('branch', target['path'].name)}`")

    ui.warn("usage: /worktree [list | new [NAME] | switch NAME|main | rm NAME [--force]]")


def context_cmd(agent, ui):
    bd = agent.context_breakdown()
    pct = min(100, round(100 * bd["used"] / bd["budget"])) if bd["budget"] > 0 else 0
    filled = round(pct / 5)
    bar = "█" * filled + "░" * (20 - filled)
    lines = [
        f"context  [{bar}] {pct}%  ({k(bd['used'])} / {k(bd['budget'])})",
        f"  system prompt     {k(bd['system']):>7}  (skills: {k(bd['skills'])})",
        f"  user prompts      {k(bd['user']):>7}  ({bd['user_turns']} turns)",
        f"  assistant prose   {k(bd['assistant']):>7}  ({bd['assistant_turns']} turns)",
        f"  python blocks     {k(bd['code']):>7}",
        f"  python outputs    {k(bd['outputs']):>7}  ({bd['output_turns']} blocks)",
        f"  archived (disk)   {k(bd['archived']):>7}  ({bd['archived_count']} msgs · {bd['compactions']}× compacted)",
        f"  prompt cache      {k(bd['cached']):>7} / {k(bd['in'])} in ({bd['cache_pct']}% cached)",
    ]
    if pct >= 65:
        lines.append("  tip: run /compact to reclaim context while keeping all Python variables")
    ui.say("\n".join(lines))


def undo_cmd(agent, ui, arg=""):
    to_draft = (arg or "").strip() == "--to-draft"
    info = agent.undo()
    if info is None:
        return ui.dim("nothing to undo")
    if hasattr(ui, "clear_prediction"):
        ui.clear_prediction()
    preview = info["prompt"].splitlines()[0][:64] if info["prompt"] else ""
    summary = f"undid last turn ({preview!r} · removed {info['removed']} messages)"
    _replay_or_sync(agent, ui, header=summary)
    if to_draft and info.get("prompt") and hasattr(ui, "set_draft"):
        ui.set_draft(info["prompt"])


def retry_cmd(agent, ui, arg=""):
    """Roll back the last turn cleanly (when recorded) and re-run the last user prompt."""
    from .compact import text_of

    task = getattr(agent, "last_task", None)
    recorded = bool(getattr(agent, "_last_task_recorded", False))
    if not task:
        # Support /retry right after /resume by reading the latest user prompt from conversation history.
        from .agent import SYNTHETIC_USER_PREFIXES, _GOAL_MSG_PREFIXES

        _skip_prefixes = ("[", *SYNTHETIC_USER_PREFIXES, *_GOAL_MSG_PREFIXES)
        for m in reversed(getattr(agent, "messages", ()) or ()):
            if m.get("role") == "user":
                cand = text_of(m.get("content", "")).strip()
                if cand and not cand.startswith(_skip_prefixes):
                    task = cand
                    recorded = True
                    break
    if not task:
        return ui.dim("nothing to retry yet")
    undone_images: list[dict] | None = None
    if recorded and agent.messages:
        undone = agent.undo()
        if isinstance(undone, dict) and undone.get("images"):
            undone_images = list(undone["images"])
        sync_blocks = getattr(ui, "sync_code_blocks", None)
        if callable(sync_blocks):
            sync_blocks(agent.messages)
    nudge = (arg or "").strip()
    retry_prompt = f"{task}\n\n{nudge}" if nudge else task
    texts, readonly, detect = getattr(agent, "_last_task_opts", None) or ((), False, False)
    same = task.strip() in texts
    run_task(agent, ui, retry_prompt, readonly=same and readonly, images=undone_images, detect_images=same and detect)


def learn_cmd(agent, ui, arg):
    norm = " ".join(arg.strip().lower().split())
    if norm in ("auto on", "on"):
        agent.defer_learn = False
        config.update(auto_learn=True)
        return ui.say("auto-learn: on (tool reflection runs automatically after recurring tasks)")
    if norm in ("auto off", "off"):
        agent.defer_learn = True
        config.update(auto_learn=False)
        return ui.say("auto-learn: off (prompt never blocked; run /learn anytime)")
    if norm in ("", "now"):
        if isinstance(agent.model, models.Unconnected):
            return ui.warn(waiting_line(agent.model))
        if not agent.messages:
            return ui.dim("nothing in this conversation to learn from yet")
        if not sync_permission(agent, ui):
            return
        try:
            with _busy(ui):
                made = agent.learn_now()
        except KeyboardInterrupt:
            return ui.warn("interrupted")
        if made:
            ui.say("learned tool(s): " + ", ".join(made))
        else:
            ui.dim("no new reusable tool extracted")
        return
    ui.warn("usage: /learn [now|auto on|auto off]")


def shell_cmd(ui, cmd, agent=None):
    """!<cmd>: run a shell command directly in the current workspace without spending tokens."""
    if not cmd:
        return ui.dim("usage: !<shell command>  (runs directly in the workspace, 0 tokens)")
    from .sandbox import clean_env

    t0 = time.monotonic()
    try:
        with _busy(ui):
            ui.event("working", ("Running shell", cmd[:48]))
            rc, stdout, stderr = _run_cmd_group(cmd, shell=True, timeout=60, env=clean_env())
    except KeyboardInterrupt:
        return ui.warn("! interrupted")
    except subprocess.TimeoutExpired:
        return ui.warn("! timed out after 60s")
    except OSError as e:
        return ui.warn(f"! {e}")
    dt = time.monotonic() - t0
    out = stdout
    if stderr:
        out = f"{out}\n{stderr}" if out else stderr
    out = out.rstrip("\n")
    if len(out) > 12_000:
        out = out[:12_000] + f"\n... [truncated {len(out) - 12_000} chars]"
    if out:
        ui.event("output", out)
    if rc == 0:
        if agent is not None:
            agent.last_failure = None
        refresh = getattr(ui, "refresh_files", None)
        if callable(refresh):
            refresh()
        ui.dim(f"! exit 0 · {dt:.2f}s · 0 tokens")
    else:
        if agent is not None:
            agent.last_failure = {"cmd": cmd, "returncode": rc, "output": out}
        ui.warn(f"! exit {rc} · {dt:.2f}s (/fix to diagnose)")


def _parse_inventory_vars(inv_text):
    """Extract (name, description) rows from Session.inventory() text."""
    rows = []
    for ln in (inv_text or "").splitlines():
        if ln.startswith("- ") and ": " in ln and not ln.startswith("- …"):
            name, _, desc = ln[2:].partition(": ")
            if name.isidentifier():
                rows.append((name, desc))
    return rows


def py_cmd(agent, ui, code):
    """/py CODE: execute Python directly inside waza's persistent namespace (respects active sandbox, 0 tokens)."""
    if not code:
        return ui.dim("usage: /py <python expression or statement>  (runs in live namespace, 0 tokens)")
    if not sync_permission(agent, ui):
        return
    t0 = time.monotonic()
    ui.event("working", f"/py {code[:48]}")
    if hasattr(agent, "reset_llm_budget"):
        agent.reset_llm_budget(None)
    prev_allow = getattr(agent, "_allow_progress", False)
    agent._allow_progress = True
    try:
        with _busy(ui):
            raw_out, submitted, value = agent.session.run(code)
    except KeyboardInterrupt:
        return ui.warn("py interrupted")
    except Exception as e:
        return ui.warn(f"py error: {type(e).__name__}: {e}")
    finally:
        agent._allow_progress = prev_allow
    dt_ms = int((time.monotonic() - t0) * 1000)
    out = (raw_out or "").rstrip("\n")
    if submitted:
        val = repr(value)
        out = f"{out}\n{val}".strip() if out else val
    if agent.session.error:
        ui.warn(out or "python error")
    elif out:
        ui.event("output", out)
    else:
        ui.dim("(no output)")
    agent._ns_dirty = True
    if agent.session_id:
        agent.save_session(include_namespace=True, background=bool(getattr(agent, "async_save", False)))
    ui.dim(f"py · {dt_ms}ms · 0 tokens · {sandbox_label(agent)}")


def vars_cmd(agent, ui, arg):
    """/vars [NAME]: inspect live user variables in waza's persistent Python namespace (0 tokens)."""
    name = arg.strip()
    if not name:
        inv = (agent.session.inventory() or "").strip()
        if not inv or inv == "(empty)":
            return ui.dim("namespace is empty (no user variables yet)")
        ui.say(inv)
        ui.dim("/vars NAME inspects one · /py EXPR evaluates in this namespace")
        return
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return ui.warn("usage: /vars [VALID_PYTHON_NAME]")
    snippet = (
        f"if {name!r} not in globals():\n"
        f"    print('not defined:', {name!r})\n"
        "else:\n"
        "    try:\n"
        f"        _v = globals()[{name!r}]\n"
        "        _parts = [f'type: {type(_v).__module__}.{type(_v).__qualname__}']\n"
        "        if hasattr(_v, 'shape'):\n"
        "            _parts.append(f'shape: {getattr(_v, \"shape\")}')\n"
        "        if hasattr(_v, '__len__'):\n"
        "            try:\n"
        "                _parts.append(f'len: {len(_v)}')\n"
        "            except Exception:\n"
        "                pass\n"
        "        if isinstance(_v, dict):\n"
        "            _ks = list(_v.keys())[:12]\n"
        "            _parts.append(f'keys: {_ks!r}' + (' …' if len(_v) > 12 else ''))\n"
        "        elif hasattr(_v, 'columns'):\n"
        "            try:\n"
        "                _parts.append(f'columns: {list(_v.columns)[:16]!r}')\n"
        "            except Exception:\n"
        "                pass\n"
        "        elif callable(_v):\n"
        "            import inspect as _ins\n"
        "            try:\n"
        "                _parts.append(f'signature: {_ins.signature(_v)}')\n"
        "            except Exception:\n"
        "                pass\n"
        "            _doc = (_ins.getdoc(_v) or '').splitlines()\n"
        "            if _doc:\n"
        "                _parts.append(f'doc: {_doc[0][:120]}')\n"
        "        _rep = repr(_v)\n"
        "        if len(_rep) > 1600:\n"
        "            _rep = _rep[:1600] + '…'\n"
        "        _parts.append(f'value: {_rep}')\n"
        "        print('\\n'.join(_parts))\n"
        "    finally:\n"
        "        for _tmp in ('_v', '_parts', '_ks', '_ins', '_doc', '_rep', '_tmp'):\n"
        "            globals().pop(_tmp, None)\n"
    )
    raw_out, _, _ = agent.session.run(snippet)
    out = (raw_out or "").rstrip("\n")
    if agent.session.error:
        ui.warn(out or f"couldn't inspect {name}")
    else:
        ui.say(out or f"{name}: (empty)")


def jobs_cmd(agent, ui, arg):
    """/jobs [cancel ID|all]: list or cancel background REPL jobs started with bg() (0 tokens)."""
    words = arg.split()
    if words and words[0].lower() == "cancel":
        target = words[1] if len(words) > 1 else ""
        if not target:
            return ui.warn("usage: /jobs cancel <ID|all>")
        if target.lower() == "all":
            snippet = "print(len(cancel_job()), 'cancelled')"
        elif target.lstrip("#").isdigit():
            jid = int(target.lstrip("#"))
            snippet = f"print('cancelled #{jid}' if cancel_job({jid}) else 'not running')"
        else:
            return ui.warn("usage: /jobs cancel <ID|all>")
        raw_out, _, _ = agent.session.run(snippet)
        out = (raw_out or "").strip()
        return ui.say(out or "done")
    raw_out, _, _ = agent.session.run("print(jobs())")
    out = (raw_out or "").strip()
    if agent.session.error:
        ui.warn(out or "couldn't list background jobs")
    elif not out or out == "(no background jobs)":
        ui.dim("no background jobs (start one with bg(fn) in Python or /py)")
    else:
        ui.say(out)


def fork_cmd(agent, ui, arg):
    """/fork [TITLE]: branch this conversation + live Python namespace into a new session."""
    info = agent.fork(arg or None)
    if info is None:
        return ui.dim("nothing to fork yet")
    parent = info["parent"] or "(new)"
    ui.say(f"forked {parent} → {info['id']} · {info['title']}")
    ui.dim("original session stays untouched in /resume")


def rename_cmd(agent, ui, arg):
    """/rename TITLE: set a custom title for this session."""
    title = arg.strip()
    if not title and hasattr(ui, "line"):
        raw = ui.line("session title: ")
        if raw is None:
            return
        title = raw.strip()
    if not title:
        return ui.warn("usage: /rename TITLE")
    saved = agent.rename_session(title)
    if saved:
        ui.say(f"session title: {saved}")


def search_cmd(agent, ui, arg):
    """/search QUERY: search across saved sessions by title, task, and messages."""
    from . import sessions

    query = arg.strip()
    if not query and hasattr(ui, "line"):
        raw = ui.line("search sessions: ")
        if raw is None:
            return
        query = raw.strip()
    if not query:
        return ui.warn("usage: /search QUERY")
    hits = sessions.search_sessions(agent.session.home, query)
    if not hits:
        return ui.dim(f"no saved sessions matching {query!r}")
    if hasattr(ui, "pick"):
        options = []
        for h in hits:
            when = sessions.relative_time(h["updated_ts"])
            t_unit = "task" if h["tasks_count"] == 1 else "tasks"
            snip = f" · {h['snippet'][:56]}" if h.get("snippet") else ""
            options.append(
                {
                    "title": h["title"],
                    "value": h["id"],
                    "mark": "●" if h["id"] == agent.session_id else " ",
                    "note": f"{h['tasks_count']} {t_unit} · {when}{snip}",
                }
            )
        picked = ui.pick("search", options, current=agent.session_id, hint=lambda _: "enter resume · esc back")
        if picked is not None:
            resume_apply(agent, ui, picked[1]["value"])
        return
    for i, h in enumerate(hits[:15], 1):
        when = sessions.relative_time(h["updated_ts"])
        ui.say(f"#{i:<2} {h['id']}  {when} · {h['title']}")
        if h.get("snippet"):
            ui.dim(f"    {h['snippet']}")
    if len(hits) > 15:
        ui.dim(f"… and {len(hits) - 15} more matches (refine query to narrow)")


# Built-in USD rates per 1M tokens: (input, cached_input, output)
_MODEL_RATES: tuple[tuple[str, tuple[float, float, float]], ...] = (
    ("claude-opus-5", (5.0, 0.50, 25.0)),
    ("claude-opus-4-6", (5.0, 0.50, 25.0)),
    ("claude-opus-4-5", (5.0, 0.50, 25.0)),
    ("claude-opus", (15.0, 1.50, 75.0)),
    ("claude-sonnet", (3.0, 0.30, 15.0)),
    ("claude-haiku-5", (1.0, 0.10, 5.0)),
    ("claude-haiku-4-5", (1.0, 0.10, 5.0)),
    ("claude-haiku", (0.80, 0.08, 4.0)),
    ("gpt-5-nano", (0.05, 0.005, 0.40)),
    ("gpt-5-mini", (0.25, 0.025, 2.0)),
    ("gpt-5", (1.25, 0.125, 10.0)),
    ("gpt-4.1-nano", (0.10, 0.025, 0.40)),
    ("gpt-4.1-mini", (0.40, 0.10, 1.60)),
    ("gpt-4.1", (2.0, 0.50, 8.0)),
    ("gpt-4o-mini", (0.15, 0.075, 0.60)),
    ("gpt-4o", (2.50, 1.25, 10.0)),
    ("o4-mini", (1.10, 0.275, 4.40)),
    ("o3-mini", (1.10, 0.275, 4.40)),
    ("o3", (2.0, 0.50, 8.0)),
    ("deepseek-reasoner", (0.55, 0.14, 2.19)),
    ("deepseek-r1", (0.55, 0.14, 2.19)),
    ("deepseek", (0.27, 0.07, 1.10)),
    ("gemini-2.5-pro", (1.25, 0.31, 10.0)),
    ("gemini-2.5-flash", (0.15, 0.0375, 0.60)),
    ("gemini-2.0-flash", (0.10, 0.025, 0.40)),
    ("qwen", (0.40, 0.10, 1.20)),
    ("kimi", (0.60, 0.15, 2.50)),
    ("moonshot", (0.60, 0.15, 2.50)),
    ("glm", (0.50, 0.10, 2.0)),
)


def estimate_cost(model_name, tok_in, tok_cached, tok_out):
    """Estimate (cost_usd, saved_usd, matched_rate) from built-in per-1M pricing."""
    low = str(model_name or "").lower().replace(".", "-")
    raw_low = str(model_name or "").lower()
    rates = next((r for pat, r in _MODEL_RATES if pat in raw_low or pat in low), None)
    if rates is None:
        return None, None, None
    r_in, r_cache, r_out = rates
    cached = min(max(0, int(tok_cached or 0)), max(0, int(tok_in or 0)))
    fresh_in = max(0, int(tok_in or 0) - cached)
    out = max(0, int(tok_out or 0))
    cost = (fresh_in * r_in + cached * r_cache + out * r_out) / 1_000_000.0
    saved = (cached * max(0.0, r_in - r_cache)) / 1_000_000.0
    return cost, saved, rates


def _fmt_usd(amount):
    if amount is None:
        return "n/a"
    if amount < 0.01 and amount > 0:
        return f"${amount:.4f}"
    return f"${amount:.3f}" if amount < 1.0 else f"${amount:.2f}"


def cost_text(agent):
    """Session & all-time USD cost summary with prompt-cache savings."""
    model_name = getattr(agent.model, "served", None) or getattr(agent.model, "name", "")
    t = agent.total
    s_in, s_c, s_out = t.get("in", 0), t.get("cached", 0), t.get("out", 0)
    s_cost, s_saved, rates = estimate_cost(model_name, s_in, s_c, s_out)
    lines = [f"model        {model_label(agent.model)}"]
    if rates is not None:
        lines.append(f"rates (/1M)  in ${rates[0]:.2f} · cached ${rates[1]:.3f} · out ${rates[2]:.2f} (est.)")
    else:
        lines.append("rates (/1M)  unknown rate (local or custom model)")
    cache_pct = f" ({int(round(100 * s_c / s_in))}% cached)" if s_in and s_c else ""
    saved_note = f"  · saved {_fmt_usd(s_saved)} via cache" if s_saved else ""
    lines.append(f"session      {_fmt_usd(s_cost)}{saved_note}  [{k(s_in)} in{cache_pct}, {k(s_out)} out]")
    rows = load_log(agent.session.home)
    if rows:
        tot_cost, tot_saved, known = 0.0, 0.0, 0
        tot_in = sum(r.get("in", 0) for r in rows)
        tot_c = sum(r.get("cached", 0) for r in rows)
        tot_out = sum(r.get("out", 0) for r in rows)
        for r in rows:
            c, sv, _ = estimate_cost(r.get("model") or model_name, r.get("in", 0), r.get("cached", 0), r.get("out", 0))
            if c is not None:
                tot_cost += c
                tot_saved += sv or 0.0
                known += 1
        if known:
            all_saved = f"  · saved {_fmt_usd(tot_saved)} via cache" if tot_saved else ""
            lines.append(
                f"all time     {_fmt_usd(tot_cost)}{all_saved}  [{len(rows)} log entries · {k(tot_in)} in, {k(tot_c)} cached, {k(tot_out)} out]"
            )
    return "\n".join(lines)


def doctor_text(agent, ui):
    """Fast local health & environment diagnostics (0 tokens)."""
    from . import nsh_host, sandbox, sessions, skills
    from .agent import project_python

    py_ver = sys.version.split()[0]
    proj_py = project_python()
    py_line = f"Python {py_ver}" + (f" · project venv: {tilde(proj_py)}" if proj_py else "")
    ui_kind = type(ui).__name__
    host = nsh_host.find_host()
    ssh = bool(os.environ.get("SSH_TTY") or os.environ.get("SSH_CONNECTION"))
    compat_note = ""
    if host is not None and nsh_host._compat_marker(host, "incompatible").is_file():
        compat_note = " (incompatible with host glibc; using classic TUI)"
    tui_line = (
        f"{ui_kind} · nsh host v{nsh_host.NSH_VERSION}: {tilde(host) if host else 'not cached (auto-downloads on run)'}"
        + compat_note
        + (" · SSH" if ssh else "")
    )
    sb_backend = sandbox.backend() or "none"
    from .cloud_sandbox import provider_status

    e2b_s = provider_status("e2b")["summary"]
    dt_s = provider_status("daytona")["summary"]
    sb_line = f"{sandbox_label(agent)} (local: {sb_backend} · e2b: {e2b_s} · daytona: {dt_s})"
    providers = ", ".join(keys.connected()) or "none"
    effort = effort_of(agent.model)
    model_line = f"{model_label(agent.model)}{f' ({effort})' if effort else ''} · providers: {providers}"
    saved_n = len(sessions.list_sessions(agent.session.home, limit=200))
    skills_all = skills.discover()
    active_sk = list(getattr(agent, "active_skills", {}).keys())
    sk_line = f"{len(skills_all)} discovered" + (f" · active: {', '.join(active_sk)}" if active_sk else "")
    from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

    git_line = "not a git repo"
    git_env = clean_env()
    if susp := git_dir_is_suspicious():
        git_line = f"suspicious git dir ({susp})"
    else:
        try:
            br = subprocess.run(
                ["git", *SAFE_GIT_FLAGS, "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=git_env,
                timeout=0.4,
            )
            if br.returncode == 0:
                st = subprocess.run(
                    ["git", *SAFE_GIT_FLAGS, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=git_env,
                    timeout=0.4,
                )
                dirty = len([ln for ln in st.stdout.splitlines() if ln.strip()]) if st.returncode == 0 else 0
                git_line = f"branch {br.stdout.strip()} · {'clean' if dirty == 0 else f'{dirty} changed'}"
        except (OSError, subprocess.SubprocessError):
            pass
    from . import mcp_client, updater

    cached_upd = updater.cached_update()
    upd_tag = f" (update available: {cached_upd['latest']} · /update)" if cached_upd else ""
    try:
        inv_str = f"{len(_parse_inventory_vars(agent.session.inventory()))} live vars"
    except Exception:
        inv_str = "worker unavailable"
    unapp_n = len(getattr(getattr(agent.session, "toolbox", None), "unapproved", ()))
    unapp_tag = f" ({unapp_n} unapproved)" if unapp_n else ""
    try:
        mcp_cfgs = mcp_client.load_servers(agent.session.home)
        mcp_untrusted = sum(1 for c in mcp_cfgs.values() if not c.get("trusted", True))
        mcp_line = f"{len(mcp_cfgs)} configured" + (f" ({mcp_untrusted} awaiting /mcp trust)" if mcp_untrusted else "")
    except Exception:
        mcp_line = "unavailable"
    rows = [
        f"waza         {__version__}{upd_tag} · {py_line}",
        f"tui          {tui_line}",
        f"sandbox      {sb_line} · permission: {getattr(ui, 'permission', 'auto' if getattr(ui, 'always', False) else 'ask')}",
        f"model        {model_line}",
        f"workspace    {tilde(Path.cwd())} · {git_line}",
        f"data         {tilde(agent.session.home)} · {len(agent.session.made)} tools{unapp_tag} · {inv_str} · {saved_n} sessions"
        + (f" · {len(agent.pins)} pins" if getattr(agent, "pins", None) else "")
        + (f" · {len(agent.checkpoints)} checkpoints" if getattr(agent, "checkpoints", None) else ""),
        f"mcp          {mcp_line}",
        f"skills       {sk_line}",
    ]
    return "\n".join(rows)


def perf_text(agent):
    """Live harness performance & accelerator telemetry (0 tokens)."""
    p = getattr(agent, "perf", None) or {}
    calls = int(p.get("calls", 0) or 0)
    ttft_n = int(p.get("ttft_count", 0) or 0)
    ttft_avg = (p.get("ttft_sum", 0.0) / ttft_n) if ttft_n else None
    gen_s = float(p.get("gen_s", 0.0) or 0.0)
    out_tok = int(p.get("out_tok", 0) or 0)
    tok_s = (out_tok / gen_s) if (out_tok >= 4 and gen_s >= 0.05) else None
    exec_n = int(p.get("exec_count", 0) or 0)
    exec_s = float(p.get("exec_s", 0.0) or 0.0)
    early_cuts = int(p.get("early_cuts", 0) or 0)
    spec_runs = int(p.get("spec_runs", 0) or 0)
    spec_saved = float(p.get("spec_saved_s", 0.0) or 0.0)
    llm_calls = int(p.get("llm_calls", 0) or 0)

    tok_in = int(agent.total.get("in", 0) or 0)
    tok_cached = int(agent.total.get("cached", 0) or 0)
    cache_pct = min(100, round(100 * tok_cached / tok_in)) if tok_in and tok_cached else 0

    ttft_str = (
        f"{int(round(ttft_avg * 1000))}ms avg ({ttft_n} calls)"
        if ttft_avg is not None and ttft_avg < 1.0
        else (f"{ttft_avg:.2f}s avg ({ttft_n} calls)" if ttft_avg is not None else "no streamed turns yet")
    )
    tput_str = f"{tok_s:.1f} tok/s ({k(out_tok)} out in {gen_s:.1f}s)" if tok_s is not None else "—"
    cache_str = f"{cache_pct}% hit ({k(tok_cached)} / {k(tok_in)} in)" if tok_in else "no token usage yet"
    exec_str = (
        f"{exec_n} block{'s' if exec_n != 1 else ''} · {(exec_s / exec_n) * 1000:.1f}ms avg ({exec_s:.2f}s total)"
        if exec_n
        else "0 blocks"
    )
    early_on = os.environ.get("WAZA_EARLY_CUT", "1").strip().lower() not in ("0", "false", "no", "off")
    spec_on = agent.speculative_exec_enabled
    fast_m = models.fast_model_for(agent.model) if isinstance(agent.model, (models.Anthropic, models.OpenAI)) else "—"
    spec_detail = f"on ({spec_runs} overlapped, {spec_saved * 1000:.0f}ms saved)" if spec_runs else ("on" if spec_on else "off (in-proc or ask mode)")
    rows = [
        f"model        {model_label(agent.model)} · fast-route: {fast_m}",
        f"ttft         {ttft_str}",
        f"throughput   {tput_str}",
        f"prompt cache {cache_str}",
        f"code exec    {exec_str}",
        f"early cut    {'on' if early_on else 'off'} ({early_cuts} cut{'s' if early_cuts != 1 else ''})",
        f"speculative  {spec_detail}",
        f"session I/O  {'async background' if getattr(agent, 'async_save', False) else 'sync'} · dirty-ns cache · {calls} model call{'s' if calls != 1 else ''}"
        + (f" · {llm_calls} sub-llm" if llm_calls else ""),
    ]
    return "\n".join(rows)


def update_cmd(ui, arg=""):
    """/update [check|now] and `waza update [--check|-y]`: check for new waza releases and self-upgrade."""
    from . import updater

    tokens = arg.strip().split() if isinstance(arg, str) else list(arg)
    check_only = False
    auto_yes = False
    for tok in tokens:
        low = tok.lower()
        if low in ("check", "--check", "-c"):
            check_only = True
        elif low in ("now", "-y", "--yes", "install"):
            auto_yes = True
        else:
            ui.warn("usage: /update [check|now]")
            return 2

    def _working(verb, detail=""):
        ev = getattr(ui, "event", None)
        if callable(ev):
            ev("working", (verb, detail))

    try:
        with _busy(ui):
            _working("Checking for updates", "pypi / github")
            res = updater.check_latest(force=True)
    except KeyboardInterrupt:
        ui.warn("interrupted")
        return 130

    if res.get("error"):
        ui.warn(f"couldn't check for updates: {res['error']}")
        return 1

    notify = getattr(ui, "notify_update", None)
    cur = res["current"]
    latest = res["latest"]
    method = res["method"]
    display = res["command_display"]

    if not res["has_update"]:
        if callable(notify):
            notify(None)
        if res.get("ahead"):
            ui.say(f"waza {cur} is ahead of the latest published release ({latest}) · installed via {method}")
        else:
            ui.say(f"waza {cur} is up to date ({method})")
        return 0

    if callable(notify):
        notify(res, silent=True)
    ui.say(f"update available: waza {cur} → {latest} ({method})")
    if res.get("notes"):
        ui.dim(f"  {res['notes']}")
    ui.dim(f"  {res['release_url']}")
    if check_only:
        ui.dim(f"run /update now or `{display}` to upgrade")
        return 0

    if not auto_yes and getattr(ui, "interactive", False):
        ans = ui.line(f"upgrade via `{display}`? [Y/n] ")
        if ans is None or ans.strip().lower() in ("n", "no"):
            ui.dim("cancelled")
            return 0

    try:
        with _busy(ui):
            _working("Updating waza", display)
            up = updater.run_update(method=method, command=res["command"])
    except KeyboardInterrupt:
        ui.warn("interrupted")
        return 130

    if not up["ok"]:
        ui.warn(up["error"] or f"{display} failed")
        if up.get("output"):
            ui.dim(up["output"])
        return 1

    if callable(notify):
        notify(None)
    new_ver = up.get("new_version") or latest
    ui.say(f"updated waza to {new_ver} via `{display}`")
    if getattr(ui, "interactive", False):
        ui.dim("restart waza (/exit) to run the new version")
    return 0


def command(agent, ui, line):
    """Run a slash command. Returns False when the chat should end."""
    parts = line.strip().split(None, 1)
    name = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    if name in ("/exit", "/quit"):
        return False
    if name in ("/stop", "/cancel"):
        if agent.goal is not None:
            agent.clear_goal()
            if hasattr(ui, "push_status"):
                ui.push_status()
            ui.say("stopped and cleared active goal")
        else:
            ui.dim("nothing running")
        return True
    if name == "/help":
        ui.help() if hasattr(ui, "help") else ui.say(help_text())
    elif name == "/tools":
        tools_slash_cmd(agent, ui, arg)
    elif name == "/plan":
        plan_cmd(agent, ui, arg)
    elif name == "/review":
        review_cmd(agent, ui, arg)
    elif name == "/commit":
        commit_cmd(agent, ui, arg)
    elif name == "/init":
        init_cmd(agent, ui, arg)
    elif name in ("/memory", "/mem"):
        memory_cmd(agent, ui, arg)
    elif name == "/mcp":
        mcp_slash_cmd(agent, ui, arg)
    elif name in ("/worktree", "/wt"):
        worktree_cmd(agent, ui, arg)
    elif name == "/usage":
        ui.say(usage_text(agent))
    elif name == "/cost":
        ui.say(cost_text(agent))
    elif name == "/py":
        py_cmd(agent, ui, arg)
    elif name in ("/vars", "/var"):
        vars_cmd(agent, ui, arg)
    elif name == "/jobs":
        jobs_cmd(agent, ui, arg)
    elif name == "/fork":
        fork_cmd(agent, ui, arg)
    elif name == "/rename":
        rename_cmd(agent, ui, arg)
    elif name == "/search":
        search_cmd(agent, ui, arg)
    elif name == "/doctor":
        ui.say(doctor_text(agent, ui))
    elif name == "/update":
        update_cmd(ui, arg)
    elif name == "/compact":
        try:
            with _busy(ui):
                res = agent.compact(arg)
            if res is None:
                ui.say("nothing to compact yet")
        except KeyboardInterrupt:
            ui.warn("interrupted")
    elif name == "/goal":
        goal_cmd(agent, ui, arg)
    elif name == "/sandbox":
        sandbox_picker(agent, ui) if not arg and hasattr(ui, "pick") else sandbox_cmd(agent, ui, arg)
    elif name == "/swarm":
        if arg:
            run_task(agent, ui, SWARM.format(task=arg), detect_images=False)
        else:
            ui.warn("usage: /swarm TASK")
    elif name == "/model":
        model_picker(agent, ui) if not arg and hasattr(ui, "pick") else model_cmd(agent, ui, arg.split())
    elif name == "/connect":
        connect_picker(agent, ui) if not arg and hasattr(ui, "pick") else connect_cmd(ui, arg.split(), agent)
    elif name == "/disconnect":
        disconnect_cmd(ui, arg.split(), agent)
    elif name in ("/permission", "/permissions"):
        permission_picker(agent, ui) if not arg and hasattr(ui, "pick") else permission_cmd(agent, ui, arg)
    elif name == "/code":
        code_cmd(ui, arg)
    elif name == "/theme":
        theme_picker(ui) if not arg and hasattr(ui, "pick") else theme_cmd(ui, arg)
    elif name == "/resume":
        resume_picker(agent, ui) if not arg and hasattr(ui, "pick") else resume_cmd(agent, ui, arg)
    elif name in ("/skills", "/skill"):
        skills_picker(agent, ui) if not arg and hasattr(ui, "pick") else skills_cmd(agent, ui, arg)
    elif name == "/import":
        import_picker(agent, ui) if not arg and hasattr(ui, "pick") else import_cmd(agent, ui, arg)
    elif name == "/learn":
        learn_cmd(agent, ui, arg)
    elif name == "/copy":
        copy_cmd(agent, ui, arg)
    elif name == "/share":
        share_cmd(agent, ui, arg)
    elif name == "/export":
        export_cmd(agent, ui, arg)
    elif name in ("/pin", "/pins"):
        pin_cmd(agent, ui, arg)
    elif name == "/checkpoint":
        checkpoint_cmd(agent, ui, arg)
    elif name == "/rewind":
        rewind_picker(agent, ui) if not arg and hasattr(ui, "pick") else rewind_cmd(agent, ui, arg)
    elif name == "/test":
        test_cmd(agent, ui, arg)
    elif name == "/fix":
        fix_cmd(agent, ui, arg)
    elif name == "/diff":
        diff_cmd(ui, arg)
    elif name == "/context":
        context_cmd(agent, ui)
    elif name in ("/perf", "/speed"):
        ui.say(perf_text(agent))
    elif name == "/retry":
        retry_cmd(agent, ui, arg)
    elif name == "/undo":
        undo_cmd(agent, ui, arg)
    elif name == "/clear":
        agent.clear()
        if hasattr(ui, "clear"):
            ui.clear(agent)
        else:
            ui.say("new conversation; variables and tools stay, earlier turns are in `transcript`")
    else:
        import difflib

        close = difflib.get_close_matches(name, COMMANDS.keys(), n=2, cutoff=0.55)
        if close:
            ui.warn(f"unknown command {name} — did you mean {', '.join(close)}? (/help lists all)")
        else:
            ui.warn(f"unknown command {name}; /help lists them")
    return True


# --- models ---------------------------------------------------------------------------------


def model_label(model):
    """The model's name, and the one that answered when a gateway such as magpie routed it elsewhere."""
    name, served = getattr(model, "name", "?"), getattr(model, "served", None)
    return f"{name} → {served}" if served and not name.endswith(f"/{served}") else name


def effort_of(model):
    """The reasoning effort the model is sent, or None."""
    effort = getattr(model, "effort", None)
    return effort if effort and getattr(model, "thinking", True) else None


def model_listing(limit=12):
    """The models of every connected provider, a few each, or empty when none says."""
    rows = []
    for provider in keys.connected():
        specs = models.listing(provider)
        if not specs:
            rows.append(f"{provider}: no list; /model {provider}/<model>")
            continue
        rows.append(f"{provider} · {len(specs)} models")
        rows += [f"  {spec}" for spec in specs[:limit]]
        if len(specs) > limit:
            rows.append(f"  … {len(specs) - limit} more: Tab completes /model {provider}/")
    return "\n".join(rows)


def model_cmd(agent, ui, args):
    """/model: list the models, switch to one (a new conversation), or set the reasoning effort (the same one)."""
    if not args:
        effort = effort_of(agent.model)
        ui.say(model_label(agent.model) + (f" · effort {effort}" if effort else ""))
        if getattr(agent.model, "levels", None):
            ui.dim(f"efforts it takes: {', '.join(agent.model.levels)}  (/model LEVEL)")
        listing = model_listing()
        ui.dim(listing or "no provider connected; /connect adds one")
        return
    spec, level = (
        (None, args[0]) if len(args) == 1 and args[0] in models.LEVELS else (args[0], args[1] if len(args) > 1 else None)
    )
    if len(args) > 2 or (level is not None and level not in models.LEVELS):
        ui.warn(f"usage: /model [provider/model] [effort], the effort one of {', '.join(models.LEVELS)}")
        return
    if spec:
        provider = models.provider(spec)
        if keys.missing(provider):
            ui.warn(f"{provider} isn't connected; /connect {provider} adds it")
            return
        try:
            agent.switch_model(spec)
        except Exception as e:  # not a model the provider has, a gateway that isn't running
            ui.warn(f"can't switch: {type(e).__name__}: {e}{connect_hint(provider, e)}")
            return
        if hasattr(ui, "sync_code_blocks"):
            ui.sync_code_blocks([])
        if hasattr(ui, "clear_prediction"):
            ui.clear_prediction()
    if level:
        try:
            level = models.set_effort(agent.model, level)
        except ValueError as e:
            ui.warn(str(e))
            level = None
    config.update(model=spec, effort=level)  # the next waza starts the same way
    effort = effort_of(agent.model)
    if spec:
        ui.say(f"now using {agent.model.name}" + (f" · effort {effort}" if effort else "") + "; the conversation starts over")
    elif level:
        closest = "" if level == args[0] else f", the nearest {agent.model.name} takes"
        ui.say(f"effort {level} from the next request{closest}")


def models_cmd():
    """waza models: every connected provider's models, as specs for -m."""
    specs = [spec for provider in keys.connected() for spec in models.listing(provider)]
    if not specs:
        print("waza: no models to list; `waza connect` adds a provider", file=sys.stderr)
        return 1
    print("\n".join(specs))
    return 0


# --- providers ------------------------------------------------------------------------------


def _default_provider_name(url):
    """Derive a clean provider name from a custom endpoint URL (e.g. https://api.my-proxy.com/v1 -> my-proxy)."""
    from urllib.parse import urlparse

    parsed = urlparse(url or "")
    hostname = (parsed.hostname or "").lower()
    if hostname in ("localhost", "127.0.0.1", "::1"):
        cand = f"local-{parsed.port}" if parsed.port else "local"
    elif re.match(r"^\d+(?:\.\d+){3}$", hostname):
        cand = f"custom-{hostname.replace('.', '-')}"
    else:
        parts = [p for p in hostname.split(".") if p]
        while len(parts) > 1 and parts[0] in ("api", "llm", "ai", "gateway", "proxy", "www"):
            parts.pop(0)
        cand = parts[0] if parts else "custom"
    cand = re.sub(r"[^a-z0-9._-]+", "-", cand).strip("._-") or "custom"
    if not keys.NAME.match(cand) or cand in keys.RESERVED:
        return "custom"
    return cand


def _parse_api_proto(raw, default="openai"):
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in ("o", "openai"):
        return "openai"
    if val in ("a", "anthropic", "claude"):
        return "anthropic"
    return None


def connect(ui, name, url=None, api=None, ask_url=False, ask_api=False):
    """Connect a provider: ask for what it needs (a key, unechoed; a URL when it has none or ask_url is set)
    and save it. Returns whether it can be used now."""
    spec = keys.info(name)
    saved_entry = keys.saved(name) or {}
    if name == "magpie" and not url and not ask_url:  # this computer's gateway: nothing to ask, only to check it answers
        from . import magpie

        if magpie.hello() is None:
            ui.warn(magpie.status())
            return False
        keys.save("magpie", None, None)
        models._listed.pop("magpie", None)
        ui.say("connected " + magpie.status())
        return True
    if ask_url and not url:
        current_url = saved_entry.get("base_url") or spec["url"] or ""
        hint = f"Enter for {current_url}" if current_url else "Enter to cancel"
        raw_url = ui.line(f"{spec['label']} API endpoint URL ({hint}) › ")
        if raw_url is None:
            ui.dim("nothing saved")
            return False
        url_in = raw_url.strip()
        if url_in.lower() in ("default", "reset"):
            url = None
        elif url_in:
            if not keys.looks_like_url(url_in):
                ui.warn("that isn't a URL; nothing saved")
                return False
            url = None if url_in == spec["url"] else url_in
        elif saved_entry.get("base_url"):
            url = saved_entry["base_url"]
        elif not spec["url"]:
            ui.dim("nothing saved")
            return False
    elif not url and not spec["url"]:
        raw_url = ui.line(f"{name}: base URL of its API (Enter to cancel): ")
        if raw_url is None:
            ui.dim("nothing saved")
            return False
        url = raw_url.strip()
        if not url:
            ui.dim("nothing saved")
            return False
    if url and not keys.looks_like_url(url):
        ui.warn("that isn't a URL; nothing saved")  # not repeated: it may be a key pasted in the wrong place
        return False
    if ask_api and api is None and name not in keys.PROVIDERS and name not in keys.PRESETS and name not in keys.SANDBOX_SERVICES:
        cur_api = saved_entry.get("api") or "openai"
        raw_proto = ui.line(f"API protocol [openai/anthropic] (Enter for {cur_api}) › ")
        if raw_proto is None:
            ui.dim("nothing saved")
            return False
        api = _parse_api_proto(raw_proto.strip(), default=cur_api)
        if api is None:
            ui.warn("API protocol must be openai or anthropic; nothing saved")
            return False
    if api is None and saved_entry.get("api") in ("anthropic", "openai"):
        api = saved_entry["api"]
    if url and in_the_clear(url):
        ui.warn(f"{host(url)} is reached over plain http, so its key crosses the network unencrypted")
    key = None
    if not spec["keyless"]:
        what = "gateway key (Gateway → Gateway keys)" if name == "magpie" else "API key"
        optional = name not in keys.PROVIDERS and name not in keys.PRESETS and name not in keys.SANDBOX_SERVICES  # a server of your own may take none
        keep_existing = bool(saved_entry.get("key")) and ask_url
        if keep_existing:
            prompt = f"{spec['label']} {what} (Enter to keep current) › "
        else:
            prompt = f"{spec['label']} {what}{' (Enter if none)' if optional else ''} › "
        raw_key = ui.secret(prompt)
        if raw_key is None:
            ui.dim("nothing saved")
            return False
        key = raw_key.strip()
        if not key:
            if keep_existing:
                key = saved_entry["key"]
            elif not optional:
                ui.dim("nothing saved")
                return False
    keys.save(name, key, url, api=api)
    models._listed.pop(name, None)
    refresh_subs = getattr(ui, "refresh_subs", None)
    if callable(refresh_subs):
        refresh_subs()
    ui.say(f"connected {name}: " + keys.status(name).partition(": ")[2])
    if keys.credentials(name)[1] == "environment":
        ui.warn(f"{', '.join(keys.environment(name))} in the environment still comes first; unset it to use this key")
    return True


def _connect_custom(agent, ui, initial_url=None, initial_api=None):
    """Guided setup for a custom API endpoint URL + API key (OpenAI- or Anthropic-compatible)."""
    url = (initial_url or "").strip()
    if not url:
        raw_url = ui.line("API endpoint URL (e.g. https://api.example.com/v1) › ")
        if raw_url is None:
            ui.dim("nothing saved")
            return False
        url = raw_url.strip()
        if not url:
            ui.dim("nothing saved")
            return False
    if not keys.looks_like_url(url):
        ui.warn("that isn't a URL (expected http:// or https://); nothing saved")
        return False
    suggested = _default_provider_name(url)
    raw_name = ui.line(f"provider name (Enter for {suggested}) › ")
    if raw_name is None:
        ui.dim("nothing saved")
        return False
    name = raw_name.strip() or suggested
    try:
        keys.check(name)
    except ValueError as e:
        ui.warn(str(e))
        return False
    api = initial_api
    if api is None and name not in keys.PROVIDERS and name not in keys.PRESETS:
        raw_proto = ui.line("API protocol [openai/anthropic] (Enter for openai) › ")
        if raw_proto is None:
            ui.dim("nothing saved")
            return False
        api = _parse_api_proto(raw_proto.strip(), default="openai")
        if api is None:
            ui.warn("API protocol must be openai or anthropic; nothing saved")
            return False
    if not connect(ui, name, url=url, api=api):
        return False
    reload_model(ui, agent, name)
    specs = models.listing(name)
    if specs and agent is not None and hasattr(ui, "pick"):
        model_picker(agent, ui, name)
    elif specs:
        ui.dim(f"{len(specs)} models; /model {specs[0]} uses one, /model lists them")
    elif agent is not None and (hasattr(ui, "pick") or getattr(ui, "interactive", False)):
        raw_mid = ui.line(f"default model ID for {name} (Enter to skip, later /model {name}/<id>) › ")
        mid = raw_mid.strip() if raw_mid is not None else ""
        if mid:
            model_cmd(agent, ui, [mid if "/" in mid else f"{name}/{mid}"])
        else:
            ui.dim(f"/model {name}/<model> uses one of its models")
    else:
        ui.dim(f"/model {name}/<model> uses one of its models")
    return True


def in_the_clear(url):
    """Whether a URL sends what it is given unencrypted to another computer: http, and not this one."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1")


def reload_model(ui, agent, provider):
    """The same model with the provider's new key; the conversation goes on. A model that was waiting for
    this provider is ready now."""
    if agent is None or models.provider(getattr(agent.model, "spec", None) or "") != provider:
        return
    if isinstance(agent.model, models.Unconnected):
        try:
            agent.switch_model(agent.model.spec)  # nothing has been asked yet, so nothing is lost
            ui.say(f"{agent.model.name} is ready")
        except Exception as e:
            agent.model.why = f"{type(e).__name__}: {e}"
            ui.warn(setup_hint(agent.model))
        return
    try:
        agent.model = models.resolve(agent.model.spec)
    except Exception as e:  # e.g. the provider just forgotten was the only way to it
        ui.warn(f"{agent.model.name} keeps the key it started with: {type(e).__name__}: {e}")


def setup_hint(model, connect="/connect", pick="/model"):
    """What to do when the model can't run yet: connect its provider, or pick a model of one that is connected."""
    connected = keys.connected()
    if model.spec is None:
        if connected:
            return f"No model yet. {pick} picks one of {', '.join(connected)}'s."
        return f"No model provider yet. {connect} adds one, {pick} picks its model."
    provider = models.provider(model.spec)
    others = [p for p in connected if p != provider]
    if model.why:
        return f"{model.spec} can't be used: {model.why}. {pick} picks another."
    if not connected:
        return f"No model provider yet. {connect} adds one, {pick} picks its model."
    return f"{provider} isn't connected. {connect} {provider} adds it, or {pick} picks a model of {', '.join(others)}."


def waiting_line(model):
    """One line for a task asked of a model that can't run yet."""
    if model.spec is None:
        return "no model yet · /model" if keys.connected() else "nothing connected yet · /connect"
    provider = models.provider(model.spec)
    if model.why:
        return f"{model.spec} can't be used · /model"
    return (
        f"{provider} isn't connected · /connect {provider} or /model" if keys.connected() else "nothing connected yet · /connect"
    )


def connect_cmd(ui, args, agent=None):
    """/connect and `waza connect`: the providers waza can use and can add, or add one. Returns an exit status."""
    if not args:
        names = keys.connected()
        for provider in names:
            ui.say(keys.status(provider))
        if not names:
            ui.say("no provider connected yet")
        from . import magpie

        more = [p for p in [*keys.PROVIDERS, *keys.PRESETS, *keys.SANDBOX_SERVICES] if p not in names and (p != "magpie" or magpie.installed())]
        ui.dim(f"can connect: {', '.join(more)}; or a custom endpoint: /connect NAME URL [openai|anthropic]")
        if not getattr(ui, "interactive", False):
            return 0
        raw_args = ui.line("connect which? (provider name or endpoint URL; Enter to skip) ")
        if raw_args is None:
            return 0
        args = raw_args.split()
        if not args:
            return 0
    if keys.looks_like_url(args[0]):
        if len(args) > 2:
            ui.warn("usage: /connect URL [openai|anthropic]; the key is asked for, and not shown")
            return 2
        proto = _parse_api_proto(args[1], default=None) if len(args) == 2 else None
        if len(args) == 2 and proto is None:
            ui.warn("usage: /connect URL [openai|anthropic]; the key is asked for, and not shown")
            return 2
        return 0 if _connect_custom(agent, ui, initial_url=args[0], initial_api=proto) else 1
    name, rest = args[0], args[1:]
    proto = None
    if len(rest) == 2:
        proto = _parse_api_proto(rest[1], default=None)
    if len(rest) > 2 or (rest and not keys.looks_like_url(rest[0])) or (len(rest) == 2 and proto is None):
        # Never take the key itself as an argument: it would stay in shell or chat history.
        ui.warn(f"usage: /connect {name} [URL]; the key is asked for, and not shown")
        return 2
    try:
        keys.check(name)
    except ValueError as e:
        ui.warn(str(e))
        return 2
    if not connect(ui, name, rest[0] if rest else None, api=proto):
        return 1
    if name in keys.SANDBOX_SERVICES:
        ui.dim(f"run /sandbox {name} to switch your Python workbench to {keys.info(name)['label']}")
        return 0
    reload_model(ui, agent, name)
    specs = models.listing(name)
    if specs:
        ui.dim(f"{len(specs)} models; /model {specs[0]} uses one, /model lists them")
    else:
        ui.dim(f"/model {name}/<model> uses one of its models")
    return 0


def disconnect_cmd(ui, args, agent=None):
    """/disconnect and `waza disconnect`: forget a provider. Returns an exit status."""
    if len(args) != 1:
        ui.warn("usage: /disconnect NAME")
        return 2
    name = args[0]
    if keys.remove(name):
        models._listed.pop(name, None)
        refresh_subs = getattr(ui, "refresh_subs", None)
        if callable(refresh_subs):
            refresh_subs()
        ui.say(f"forgot {name}")
        reload_model(ui, agent, name)
    elif keys.environment(name):
        ui.say(f"{name} comes from the environment ({', '.join(keys.environment(name))}); unset it there")
    else:
        ui.say(f"{name} isn't saved")
    return 0


# --- pickers, in the terminal UI -------------------------------------------------------------

OTHER = "+"  # the row for a server of your own


def host(url):
    """The host of a URL (without user:pass credentials), as a list shows where a provider is: api.deepseek.com."""
    if not url:
        return ""
    from urllib.parse import urlparse

    p = urlparse(url)
    if not p.hostname:
        return ""
    return f"{p.hostname}:{p.port}" if p.port else p.hostname


def provider_options():
    """/connect's rows: the connected providers first (● and how each is reached), then those to add (○ and where
    each one is), then a server of your own."""
    from . import magpie

    connected = keys.connected()
    names = [
        *keys.PROVIDERS,
        *keys.PRESETS,
        *(p for p in keys.load() if p not in keys.PROVIDERS and p not in keys.PRESETS and p not in keys.SANDBOX_SERVICES),
    ]
    on, off = [], []
    for name in names:
        if name == "magpie" and not magpie.installed():
            continue  # nothing about magpie for those without it
        label = keys.info(name)["label"]
        if name in connected:
            on.append({"title": label, "value": name, "group": "connected", "mark": "●", "note": keys.summary(name)})
        else:
            where = "running on this computer" if name == "magpie" and magpie.available() else host(keys.info(name)["url"])
            off.append({"title": label, "value": name, "group": "add", "mark": "○", "note": where or "this computer"})
    sandboxes = []
    for sname in keys.SANDBOX_SERVICES:
        slabel = keys.info(sname)["label"]
        is_on = not keys.missing(sname)
        sandboxes.append(
            {
                "title": slabel,
                "value": sname,
                "group": "sandbox",
                "mark": "●" if is_on else "○",
                "note": keys.summary(sname) if is_on else host(keys.info(sname)["url"]),
            }
        )
    other = {
        "title": "Custom API endpoint",
        "value": OTHER,
        "group": "add",
        "mark": "+",
        "note": "custom OpenAI / Anthropic URL + API key",
    }
    return [*on, other, *sandboxes, *off]


def connect_keys_hint(option):
    name = option["value"]
    if name == OTHER:
        return "enter set custom endpoint URL & API key · esc back"
    action = "use sandbox" if name in keys.SANDBOX_SERVICES else "models"
    if option.get("mark") == "●":
        if keys.saved(name) is not None:
            return f"enter {action} · ctrl-k edit URL / key · ctrl-x disconnect · esc back"
        return f"enter {action} · from {keys.summary(name)} · esc back"
    return "enter connect (API key + optional URL) · esc back"


def connect_picker(agent, ui):
    """/connect in the terminal UI: connect a provider and go on to its models, or look after a connected one."""
    picked = ui.pick("connect", provider_options(), hint=connect_keys_hint, keys={"c-k": "key", "c-x": "off"})
    if picked is None:
        return
    action, option = picked
    name = option["value"]
    if name == OTHER:
        _connect_custom(agent, ui)
        return
    is_sandbox_svc = name in keys.SANDBOX_SERVICES
    is_custom = name not in keys.PROVIDERS and name not in keys.PRESETS and not is_sandbox_svc
    if option.get("mark") == "●":
        if action == "take":
            if is_sandbox_svc and agent is not None:
                return sandbox_cmd(agent, ui, name)
            return model_picker(agent, ui, name)
        if keys.saved(name) is None:
            return ui.say(f"{name} comes from {keys.summary(name)}; change it there")
        if action == "off":
            return disconnect_cmd(ui, [name], agent)
    elif action == "off":
        return
    ask_url = name != "magpie" and not keys.info(name)["keyless"]
    if connect(ui, name, ask_url=ask_url, ask_api=is_custom):
        if is_sandbox_svc:
            ui.dim(f"run /sandbox {name} to use {keys.info(name)['label']}")
            return
        reload_model(ui, agent, name)
        if models.listing(name):
            model_picker(agent, ui, name)
        elif agent is not None:
            raw_mid = ui.line(f"default model ID for {name} (Enter to skip, later /model {name}/<id>) › ")
            mid = (raw_mid or "").strip()
            if mid:
                model_cmd(agent, ui, [mid if "/" in mid else f"{name}/{mid}"])
            else:
                ui.dim(f"/model {name}/<model> uses one of its models")


def model_picker(agent, ui, provider=None):
    """/model in the terminal UI: one list of the connected providers' models; ←→ set the effort of the one
    under the cursor, Enter uses both."""
    current = getattr(agent.model, "spec", None)
    effort = effort_of(agent.model)
    wanted = models.effort_setting("high")
    from . import magpie

    notes = {f"magpie/{m['id']}": m.get("magpie_label") or m.get("display_name") or "" for m in magpie.cached()}
    providers = [provider] if provider else keys.connected()
    uncached = [p for p in providers if p not in models._listed]
    if uncached:
        from concurrent.futures import ThreadPoolExecutor

        with _busy(ui):
            ui.event("working", ("Loading", "models"))
            if len(uncached) == 1:
                models.listing(uncached[0])
            else:
                with ThreadPoolExecutor(max_workers=min(6, len(uncached))) as pool:
                    list(pool.map(models.listing, uncached))
    rows = []
    for p in providers:
        for spec in models.listing(p):
            levels = models.levels_for(spec) or None
            level = None
            if levels:
                level = effort if spec == current and effort in levels else models.nearest(wanted, levels)
            mark = "●" if spec == current else " "
            title = spec.partition("/")[2]
            rows.append(
                {
                    "title": title,
                    "value": spec,
                    "group": p,
                    "mark": mark,
                    "note": notes.get(spec, ""),
                    "levels": levels,
                    "level": level,
                }
            )
    if not rows:
        if provider:
            return ui.warn(f"{provider} gave no list of its models; /model {provider}/MODEL names one")
        return ui.warn("no provider connected; /connect adds one")

    def hint(option):
        effort_keys = " · ←→ effort" if option.get("levels") else ""
        return f"enter use{effort_keys} · esc back"

    picked = ui.pick("model", rows, current=current, hint=hint)
    if picked is None:
        return
    spec, level = picked[1]["value"], picked[1].get("level")
    if spec != current:
        model_cmd(agent, ui, [spec, level] if level else [spec])
    elif level and level != effort:
        model_cmd(agent, ui, [level])


def connect_hint(model_or_provider, error, command="/connect"):
    """A pointer to /connect (or `waza connect`) when an error looks like a missing or rejected key."""
    provider = model_or_provider
    if not isinstance(provider, str):
        provider = models.provider(getattr(provider, "spec", None) or "")
    said = f"{type(error).__name__} {error}".lower()
    if provider and provider != "mock" and any(w in said for w in ("authentication", "api_key", "api key", "401")):
        return f" ({command} {provider} adds a key of your own)"
    return ""


def chat(agent, ui, on_start=None):
    from .sandbox import git_dir_is_suspicious

    ui.banner(agent)
    if on_start is not None:
        on_start(ui)
    if susp := git_dir_is_suspicious():
        ui.warn(f"warning: {susp}")
    if isinstance(agent.model, models.Unconnected):
        ui.say(setup_hint(agent.model))
    last_ctrl_c = 0.0
    while True:
        if getattr(ui, "_disconnected", False):
            return 0
        try:
            line = ui.read().strip()
            last_ctrl_c = 0.0
        except KeyboardInterrupt:
            if getattr(ui, "_disconnected", False):
                return 0
            now = time.monotonic()
            if now - last_ctrl_c < 1.5:
                return 0
            last_ctrl_c = now
            ui.dim("press Ctrl-C again (or Ctrl-D) to exit")
            continue
        except EOFError:
            return 0
        if not line:
            continue
        if line.startswith("!"):
            try:
                shell_cmd(ui, line[1:].strip(), agent=agent)
            except KeyboardInterrupt:
                if getattr(ui, "_disconnected", False):
                    return 0
                ui.warn("interrupted")
            except Exception as e:
                ui.warn(f"{type(e).__name__}: {e}")
        elif line.startswith("/"):
            try:
                if not command(agent, ui, line):
                    return 0
            except KeyboardInterrupt:
                if getattr(ui, "_disconnected", False):
                    return 0
                ui.warn("interrupted")
            except Exception as e:
                ui.warn(f"{type(e).__name__}: {e}")
        else:
            try:
                run_task(agent, ui, line)
            except KeyboardInterrupt:
                if getattr(ui, "_disconnected", False):
                    return 0
                ui.warn("interrupted")
            except Exception as e:
                ui.warn(f"{type(e).__name__}: {e}")


def _format_tool_history(entries: list[dict]) -> str:
    lines = []
    for rec in entries:
        ts = str(rec.get("ts") or "")
        act = str(rec.get("action") or "?")
        tname = str(rec.get("name") or "?")
        ver = f"v{rec.get('version')}" if rec.get("version") else ""
        extra = f" (from v{rec['restored_from']})" if rec.get("restored_from") else ""
        sha = str(rec.get("sha256") or "")[:8]
        lines.append(f"  {ts}  {act:<8}  {tname:<20} {ver:<4}{extra}  {sha}")
    return "\n".join(lines)


def _parse_tool_version(raw: str) -> int | None:
    m = re.fullmatch(r"[vV]?([1-9][0-9]*)", raw or "")
    return int(m.group(1)) if m else None


def _write_output_last_message(path_str: str | None, text: str) -> None:
    if not path_str:
        return
    raw_dst = Path(path_str).expanduser()
    # Reject symlinked target or any non-system symlinked parent directory (blocks sandboxed workspace symlink escape).
    abs_dst = raw_dst if raw_dst.is_absolute() else (Path.cwd() / raw_dst)
    system_links = {Path("/"), Path("/tmp"), Path("/var"), Path("/etc")}
    for anc in (abs_dst, *abs_dst.parents):
        if anc in system_links:
            continue
        if anc.is_symlink():
            raise OSError(f"refusing to write --output-last-message through symlink: {anc}")
    abs_dst.parent.mkdir(parents=True, exist_ok=True)
    if abs_dst.parent.is_symlink():
        raise OSError(f"refusing to write --output-last-message through symlink: {abs_dst.parent}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(abs_dst), flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _read_piped_stdin(limit: int = 200_000) -> str:
    """Read piped or file-redirected stdin context when non-interactive (skips TTYs and /dev/null)."""
    import stat as _stat

    if sys.stdin is None or sys.stdin.closed:
        return ""
    try:
        if sys.stdin.isatty():
            return ""
    except (OSError, ValueError):
        return ""
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError, AttributeError):
        fd = None
    if fd is not None:
        try:
            st = os.fstat(fd)
        except OSError:
            return ""
        if _stat.S_ISREG(st.st_mode):
            if st.st_size == 0:
                return ""
        elif not _stat.S_ISFIFO(st.st_mode):
            return ""
    try:
        raw = sys.stdin.read(limit + 1)
    except OSError:
        return ""
    if not raw or not raw.strip():
        return ""
    if len(raw) > limit:
        raw = raw[:limit] + f"\n[stdin truncated at {limit} chars]"
    return raw


def goal_shot(agent, goal, rounds, as_json=False, output_file: str | None = None, piped_stdin: str = ""):
    """waza --goal: the evidence goes to stdout when the goal is met; exit 1 when it isn't."""
    full_goal = f"{goal}\n\n<stdin>\n{piped_stdin.rstrip()}\n</stdin>" if piped_stdin else goal
    try:
        g = agent.pursue(full_goal, rounds=rounds)
    except KeyboardInterrupt:
        print("waza: interrupted", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"waza: {type(e).__name__}: {e}{connect_hint(agent.model, e, 'waza connect')}", file=sys.stderr)
        return 1
    last_msg = g.evidence if g.met else (g.left or "")
    write_err: OSError | None = None
    if output_file:
        try:
            _write_output_last_message(output_file, str(last_msg))
        except OSError as e:
            write_err = e
    if as_json:
        record = {"event": "goal_result", "met": g.met, "rounds": g.rounds, "evidence": g.evidence, "left": g.left}
        print(json.dumps(record, default=repr), flush=True)
        if write_err is not None:
            print(f"waza: failed to write {output_file}: {write_err}", file=sys.stderr)
            return 1
        return 0 if g.met else 1
    if write_err is not None:
        print(f"waza: failed to write {output_file}: {write_err}", file=sys.stderr)
        return 1
    if g.met:
        print(g.evidence)
        return 0
    print(f"waza: goal not met after {g.rounds} rounds; left: {g.left}", file=sys.stderr)
    return 1


def one_shot(agent, prompt, as_json=False, output_file: str | None = None, piped_stdin: str = ""):
    try:
        prompt, _, warnings, imgs = expand_at_mentions_full(prompt)
        for w in warnings:
            if as_json:
                print(json.dumps({"event": "warning", "data": w}), flush=True)
            else:
                print(f"waza: {w}", file=sys.stderr)
        if piped_stdin:
            prompt = f"{prompt}\n\n<stdin>\n{piped_stdin.rstrip()}\n</stdin>"
        r = agent.run(prompt, images=imgs or None)
    except KeyboardInterrupt:
        print("waza: interrupted", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"waza: {type(e).__name__}: {e}{connect_hint(agent.model, e, 'waza connect')}", file=sys.stderr)
        return 1
    rendered = None if r.answer is None else (r.answer if isinstance(r.answer, str) else json.dumps(r.answer, default=repr))
    write_err: OSError | None = None
    if output_file and (rendered is not None or r.completed):
        try:
            _write_output_last_message(output_file, "" if rendered is None else rendered)
        except OSError as e:
            write_err = e
    if as_json:
        print(json.dumps(result_record(r), default=repr), flush=True)
        if write_err is not None:
            print(f"waza: failed to write {output_file}: {write_err}", file=sys.stderr)
            return 1
    else:
        if write_err is not None:
            print(f"waza: failed to write {output_file}: {write_err}", file=sys.stderr)
            return 1
        if rendered is not None:
            print(rendered)
    return 0 if r.completed else 1


# --- waza tools -------------------------------------------------------------------------------


_OUTLINE_CACHE: dict[str, tuple[tuple[int, int, int], tuple[str, str]]] = {}
_LOG_CACHE: dict[str, tuple[int, int, int, bool, list[dict]]] = {}  # path -> (ino, mtime_ns, size, ends_nl, rows)


def outline(path, name):
    """Signature and first docstring line of a tool, read without running it."""
    import stat as _stat
    from .toolbox import Toolbox

    key = str(path)
    try:
        st = os.lstat(path)
    except OSError:
        return f"{name}(?)", "unreadable"
    if not _stat.S_ISREG(st.st_mode):
        return f"{name}(?)", "unreadable"
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _OUTLINE_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    try:
        text = Toolbox._read_no_follow(Path(path))
    except OSError:
        return f"{name}(?)", "unreadable"
    # Fast path for standard single-line def + plain docstring (avoids full AST parse & ast.unparse).
    result = None
    head_prefix = f"def {name}("
    pos = text.find(head_prefix)
    if pos == 0 or (pos > 0 and text[pos - 1] == "\n"):
        nl = text.find("\n", pos)
        header = text[pos : nl if nl != -1 else len(text)]
        close = header.rfind(")")
        if close != -1 and header.rstrip().endswith(":") and "->" not in header[len(head_prefix) : close]:
            args_str = header[len(head_prefix) : close]
            if ":" not in args_str and "(" not in args_str and "[" not in args_str and "{" not in args_str:
                doc = ""
                ok = True
                if nl != -1:
                    rest = text[nl + 1 :].lstrip(" \t")
                    if rest.startswith(("#", "\n", "\r", 'r"', "r'", 'u"', "u'", 'f"', "f'", 'b"', "b'")):
                        ok = False
                    else:
                        for q in ('"""', "'''", '"', "'"):
                            if rest.startswith(q):
                                end_q = rest.find(q, len(q))
                                after = rest[end_q + len(q) :].split("\n", 1)[0].strip() if end_q != -1 else ""
                                if end_q == -1 or "\\" in rest[len(q) : end_q] or (after and not after.startswith("#")):
                                    ok = False
                                else:
                                    doc = rest[len(q) : end_q].strip().split("\n")[0]
                                break
                if ok:
                    result = (f"{name}({args_str})", doc)
    if result is None:
        import ast

        try:
            for node in ast.parse(text).body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    doc = (ast.get_docstring(node) or "").split("\n")[0]
                    result = (f"{name}({ast.unparse(node.args)})", doc)
                    break
        except SyntaxError:
            pass
    if result is None:
        result = (f"{name}(?)", "unreadable")
    if len(_OUTLINE_CACHE) >= 2048:
        _OUTLINE_CACHE.clear()
    _OUTLINE_CACHE[key] = (sig, result)
    return result


def _parse_jsonl_chunk(raw):
    lines = [line for line in raw.splitlines() if line.strip()]
    if not lines:
        return []
    try:
        parsed = json.loads("[" + ",".join(lines) + "]")
        if isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict)]
    except ValueError:
        pass
    rows = []
    for line in lines:
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            pass  # a torn or hand-edited line costs only itself
    return rows


def load_log(home):
    """Rows of log.jsonl: one per task, plus one per compaction asked for between tasks."""
    p = home / "log.jsonl"
    key = str(p)
    try:
        st = os.stat(p)
    except OSError:
        _LOG_CACHE.pop(key, None)
        return []
    cached = _LOG_CACHE.get(key)
    if cached is not None and cached[0] == st.st_ino:
        if cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return list(cached[4])
        if cached[3] and st.st_size > cached[2]:
            try:
                with open(p, "rb") as f:
                    f.seek(cached[2])
                    tail_bytes = f.read()
                tail = tail_bytes.decode("utf-8", errors="replace")
                rows = cached[4] + _parse_jsonl_chunk(tail)
                _LOG_CACHE[key] = (st.st_ino, st.st_mtime_ns, cached[2] + len(tail_bytes), tail_bytes.endswith(b"\n"), rows)
                return list(rows)
            except OSError:
                return []
    try:
        raw_bytes = p.read_bytes()
    except OSError:
        return []
    rows = _parse_jsonl_chunk(raw_bytes.decode("utf-8", errors="replace"))
    if len(_LOG_CACHE) >= 64:
        _LOG_CACHE.clear()
    _LOG_CACHE[key] = (st.st_ino, st.st_mtime_ns, st.st_size, raw_bytes.endswith(b"\n"), rows)
    return list(rows)


def trend(rows):
    if not rows:
        return ""
    reused = sum(1 for r in rows if r.get("used")) / len(rows)
    text = f"{len(rows)} tasks · {reused:.0%} reused a made tool"
    n = min(10, len(rows) // 2)
    if n >= 3:
        avg = lambda rs: sum(r.get("actions", 0) for r in rs) / len(rs)  # noqa: E731
        text += f" · code blocks per task: first {n} {avg(rows[:n]):.1f} → last {n} {avg(rows[-n:]):.1f}"
    return text


def tools_cmd(args, home, policy=None, python=None, *, force=False):
    from .toolbox import Toolbox, approve_sources

    tb = Toolbox(home / "tools")
    names = tb.names()
    if not args:
        summary = trend([r for r in load_log(home) if "task" in r])
        print(f"{len(names)} tools in {tb.root}" + (f" · {summary}" if summary else ""))
        stats = tb.stats()
        for n in tb.ranked(names):
            sig, doc = outline(tb.path(n), n)
            s = stats.get(n, {})
            tier = tb.tier(s, stats.get("_tasks", 0))
            print(f"  {sig}\n      {doc}  [{tier} · used {s.get('uses', 0)}, failed {s.get('fails', 0)}, v{s.get('version', 1)}]")
        return 0
    cmd, rest = args[0], args[1:]
    if cmd in ("show", "rm") and rest and not rest[0].isidentifier():
        print(f"{rest[0]!r} is not a tool name", file=sys.stderr)
        return 1
    if cmd == "approve" and rest:
        bad = next((n for n in rest if not n.isidentifier()), None)
        if bad is not None:
            print(f"{bad!r} is not a tool name", file=sys.stderr)
            return 1
        sources: list[str] = []
        for n in rest:
            try:
                sources.append(tb.read_tool(n))
            except (OSError, UnicodeDecodeError):
                print(f"no readable tool named {n}", file=sys.stderr)
                return 1
        try:
            approve_sources(sources)
        except OSError as e:
            print(f"could not save approval: {e}", file=sys.stderr)
            return 1
        for n in rest:
            print(f"approved {n}")
        return 0
    if cmd == "show" and rest:
        try:
            text = tb.read_tool(rest[0])
        except OSError:
            print(f"no tool named {rest[0]}", file=sys.stderr)
            return 1
        print(text, end="")
        return 0
    if cmd == "rm" and rest:
        ok = tb.retire(rest[0])
        print(f"retired {rest[0]}" if ok else f"no tool named {rest[0]}", file=sys.stderr)
        return 0 if ok else 1
    if cmd == "history":
        if len(rest) > 1:
            print("usage: waza tools history [NAME]", file=sys.stderr)
            return 1
        target = rest[0] if rest else None
        if target and not target.isidentifier():
            print(f"{target!r} is not a tool name", file=sys.stderr)
            return 1
        entries = tb.history(target, limit=30)
        if not entries:
            print(f"no tool history recorded{f' for {target}' if target else ''}")
            return 0
        print(_format_tool_history(entries))
        return 0
    if cmd == "rollback" and rest:
        if len(rest) > 2:
            print("usage: waza tools rollback NAME [VERSION]", file=sys.stderr)
            return 1
        target = rest[0]
        if not target.isidentifier():
            print(f"{target!r} is not a tool name", file=sys.stderr)
            return 1
        if getattr(policy, "read_only", False):
            print("cannot roll back tools in read-only sandbox; drop --sandbox read-only", file=sys.stderr)
            return 1
        ver = None
        if len(rest) == 2:
            ver = _parse_tool_version(rest[1])
            if ver is None:
                print("version must be a positive integer (e.g. 1 or v1)", file=sys.stderr)
                return 1
        from .agent import BUILTIN, open_session

        session = open_session(home, dict(BUILTIN), 600, policy, python)
        try:
            ok, msg = session.rollback_tool(target, version=ver)
        finally:
            session.close()
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if cmd == "test":
        from .agent import BUILTIN, open_session

        session = open_session(home, dict(BUILTIN), 600, policy, python)  # tool code runs in the sandbox like any other
        try:
            results = session.check_all()
        finally:
            session.close()
        failed = 0
        for n, error in results:
            failed += bool(error)
            print(f"{'FAIL' if error else 'ok  '} {n}")
            if error:
                print("\n".join("     " + line for line in error.splitlines()[-6:]))
        return 1 if failed else 0
    if cmd == "export" and rest:
        try:
            out_path = tools_export_file(tb, rest[0], rest[1] if len(rest) > 1 else "", force=force)
        except (ValueError, FileNotFoundError, OSError) as e:
            print(f"export failed: {e}", file=sys.stderr)
            return 1
        print(f"exported {rest[0]} to {out_path}")
        return 0
    if cmd == "import" and rest:
        from .agent import BUILTIN, open_session

        session = open_session(home, dict(BUILTIN), 600, policy, python)
        try:
            ok, name, msg = tools_import_file(session, rest[0])
        finally:
            session.close()
        print(msg, file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    print(USAGE, file=sys.stderr)
    return 2


# --- main ------------------------------------------------------------------------------------


def main(argv=None, *, _handoff_done=False):
    # Credentials handed over by the process that started this one; else, for the command itself (not a caller in
    # Python), start again with them out of the starting environment.
    if not _handoff_done and not handoff.take() and argv is None:
        handoff.restart_clean(sys.argv[1:])
    p = argparse.ArgumentParser(prog="waza", usage=USAGE, description="An agent that acts in Python and makes its own tools.")
    p.add_argument("command", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("-p", "--prompt", help="run one task and print the answer")
    p.add_argument("-r", "--resume", nargs="?", const="last", metavar="ID", help="resume a saved session (default: latest)")
    p.add_argument("-w", "--worktree", nargs="?", const="", metavar="NAME", help="work in an isolated git worktree (.waza/worktrees/NAME)")
    p.add_argument("--goal", help="work in rounds until a check shows the goal is met; print the evidence")
    p.add_argument("--rounds", type=int, default=GOAL_ROUNDS, help="at most this many rounds for --goal (default 10)")
    p.add_argument("-m", "--model", help="provider/model, e.g. anthropic/claude-opus-5-5 or openai/<model>")
    p.add_argument("-y", "--yes", action="store_true", help="run code without asking first")
    p.add_argument("--bypass", action="store_true", help="bypass permission prompts and the OS sandbox")
    p.add_argument("--no-learn", action="store_true", help="don't ask for reusable tools after a task")
    p.add_argument("--plain", action="store_true", help="line mode instead of the terminal UI")
    p.add_argument("--json", action="store_true", help="with -p or --goal: print every event as a JSON line on stdout")
    p.add_argument("--timeout", type=int, default=600, help="seconds a code block may run (default 600)")
    p.add_argument("--max-turns", type=int, default=100, help="model turns per task (default 100)")
    p.add_argument("--python", help="interpreter sandboxed code runs under (default: the project's .venv or active virtualenv)")
    p.add_argument("--net", action="store_true", help="let local sandboxed code use the network")
    p.add_argument("--sandbox", choices=("local", "read-only", "e2b", "daytona", "off"), default=None, help="sandbox backend: local OS, read-only OS, e2b, daytona, or off (env: WAZA_SANDBOX)")
    p.add_argument("--sandbox-template", default=None, help="custom E2B template or Daytona snapshot/image (env: WAZA_SANDBOX_TEMPLATE)")
    p.add_argument("--add-dir", action="append", default=[], metavar="DIR", help="grant local sandbox write access to an extra directory outside the workspace (repeatable)")
    p.add_argument("-o", "--output-last-message", metavar="FILE", help="with -p or --goal: write the final answer to FILE (works alongside --json)")
    p.add_argument("--ephemeral", action="store_true", help="do not persist session history or log.jsonl to disk")
    p.add_argument("--no-sandbox", action="store_true", help="run code in waza's own process, with your permissions")
    p.add_argument("--home", help="where tools and the log live (default ./.waza if present, else ~/.waza)")
    p.add_argument("--force", action="store_true", help="with `tools export`: overwrite an existing file")
    p.add_argument("--tui", choices=("nsh", "classic", "auto"), default=None, help="terminal UI backend (default: nsh; classic for prompt_toolkit fallback)")
    p.add_argument("-c", "--check", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--version", action="version", version=f"waza {__version__}")
    a = p.parse_args(argv)
    # Fast-dispatch subcommands that never spawn a sandboxed worker before loading sandbox/agent.
    if a.command[:1] == ["connect"]:
        return connect_cmd(Ui(sys.stderr), a.command[1:])
    if a.command[:1] == ["disconnect"]:
        return disconnect_cmd(Ui(sys.stderr), a.command[1:])
    if a.command == ["models"]:
        return models_cmd()
    if a.command[:1] == ["update"]:
        cli_ui = Ui(sys.stdout)
        cli_ui.interactive = bool(
            sys.stdin and not sys.stdin.closed and sys.stdin.isatty() and sys.stdout and not sys.stdout.closed and sys.stdout.isatty()
        )
        upd_args = list(a.command[1:])
        if a.check:
            upd_args.append("check")
        if a.yes:
            upd_args.append("now")
        return update_cmd(cli_ui, upd_args)
    home = find_home(a.home)
    wt_notice: str | None = None
    if a.worktree is not None:
        wt_path, wt_branch, wt_created, wt_err = _create_or_open_worktree(a.worktree)
        if wt_err or wt_path is None:
            print(f"waza: --worktree failed: {wt_err}", file=sys.stderr)
            return 1
        os.chdir(wt_path)
        wt_notice = f"{'created' if wt_created else 'using'} git worktree `{wt_branch}` at {tilde(wt_path)}"
    if a.command[:1] == ["tools"] and a.command[1:2] not in (["test"], ["import"], ["rollback"]):
        return tools_cmd(a.command[1:], home, force=a.force)
    policy = None
    saved_bypass_policy = None
    sb_choice = "off" if a.no_sandbox else (a.sandbox or os.environ.get("WAZA_SANDBOX") or "local").strip().lower()
    sb_template = (a.sandbox_template or os.environ.get("WAZA_SANDBOX_TEMPLATE") or "").strip()
    if sb_choice in ("e2b", "daytona"):
        from .sandbox import Policy

        cloud_pol = Policy.cloud(sb_choice, template=sb_template)
        if a.bypass:
            saved_bypass_policy = cloud_pol
        else:
            policy = cloud_pol
    elif sb_choice != "off":
        from .sandbox import Policy, backend

        if backend():
            try:
                local_pol = Policy.default(home, network=a.net, read_only=(sb_choice == "read-only"), extra_write=a.add_dir)
            except ValueError as e:
                print(f"waza: --add-dir: {e}", file=sys.stderr)
                return 1
            if a.bypass:
                saved_bypass_policy = local_pol
            else:
                policy = local_pol
        elif not a.bypass:
            print(
                "waza: no OS sandbox on this system (on Linux, install bubblewrap); code runs in waza's own process (or pass --sandbox e2b|daytona)",
                file=sys.stderr,
            )
    from .agent import Agent, project_instructions, project_python

    python = a.python or project_python()
    if a.python and not policy and not saved_bypass_policy:
        print("waza: --python applies only with the sandbox; code runs in waza's own process", file=sys.stderr)
    if a.command[:1] == ["tools"]:
        return tools_cmd(a.command[1:], home, policy, python)
    if a.command[:1] == ["mcp"]:
        from .mcp import serve

        return serve(home, policy, python)
    if a.command:
        p.error(f"unknown command {a.command[0]!r}")
    if a.prompt is not None and a.goal is not None:
        p.error("use either -p/--prompt or --goal, not both")
    if a.add_dir and sb_choice in ("off", "read-only", "e2b", "daytona"):
        print(f"waza: --add-dir ignored with --sandbox {sb_choice}", file=sys.stderr)
    piped_stdin = ""
    if a.prompt == "-":
        a.prompt = sys.stdin.read()
    elif a.goal == "-":
        a.goal = sys.stdin.read()
    elif a.prompt is not None or a.goal is not None:
        piped_stdin = _read_piped_stdin()

    headless = a.prompt is not None or a.goal is not None
    if a.output_last_message and not headless:
        print("waza: -o/--output-last-message applies only with -p or --goal", file=sys.stderr)
    tui_mode = (a.tui or os.environ.get("WAZA_TUI") or "nsh").strip().lower()
    interactive_tty = not headless and sys.stdin.isatty() and sys.stdout.isatty() and not a.plain
    want_nsh = interactive_tty and tui_mode in ("nsh", "auto")
    if headless and a.json:
        ui = JsonUi()
    elif interactive_tty and not want_nsh:
        from .tui import Tui

        ui = Tui(home, ephemeral=a.ephemeral)
    else:
        ui = Ui(sys.stderr if headless else sys.stdout)
    events = ui.event
    if a.prompt is not None and not a.json:
        events = lambda kind, data: kind != "answer" and ui.event(kind, data)  # noqa: E731  the answer goes to stdout
    confirm = ui.confirm if sys.stdin.isatty() and not a.json else None  # nobody to ask when input is piped
    if a.bypass:
        ui.permission = "bypass"
    else:
        ui.always = a.yes or policy is not None  # the sandbox bounds what a block can do, so waza doesn't ask
    spec = a.model or models.chosen_spec()
    if spec is None and not keys.missing("anthropic"):
        spec = models.DEFAULT  # the default model, when its provider is there; with nothing connected, no model
    provider = models.provider(spec) if spec else None
    model = a.model
    if spec is None or keys.missing(provider):
        model = models.Unconnected(spec)  # the chat starts, and says to /connect
        if headless:  # nobody to /connect: say what would
            print(f"waza: {setup_hint(model, 'waza connect', '-m')}", file=sys.stderr)
            return 1
    elif not headless:
        try:
            model = models.resolve(spec)
        except Exception as e:  # a gateway that isn't running, an SDK that won't start: say so in the chat
            model = models.Unconnected(spec, f"{type(e).__name__}: {e}")
    try:
        agent = Agent(
            model,
            home=home,
            learn=not a.no_learn,
            max_turns=a.max_turns,
            timeout=a.timeout,
            confirm=confirm,
            on_event=events,
            sandbox=policy,
            instructions=project_instructions(),
            check_done=a.prompt is not None,  # nobody is there to say "keep going"; --goal has its own check
            python=python,
            defer_worker=True,
            ephemeral=a.ephemeral,
        )
    except ImportError as e:
        print(f"waza: {e.name} is not installed; pip install {e.name}", file=sys.stderr)
        return 1
    except Exception as e:  # unknown provider, missing key, a sandbox that won't start
        print(f"waza: {type(e).__name__}: {e}{connect_hint(provider, e, 'waza connect')}", file=sys.stderr)
        return 1
    agent._saved_policy = saved_bypass_policy
    if not headless:
        agent.async_save = True
        auto_learn_env = os.environ.get("WAZA_AUTO_LEARN", "").strip().lower()
        if auto_learn_env in ("1", "true", "yes", "on"):
            agent.defer_learn = False
        elif auto_learn_env in ("0", "false", "no", "off"):
            agent.defer_learn = True
        else:
            agent.defer_learn = not bool(config.get("auto_learn"))
    try:
        on_start = None
        if a.resume is not None:
            info = agent.resume(a.resume)
            if info is None:
                if headless:
                    print(f"waza: no saved session matching {a.resume!r}", file=sys.stderr)
                    return 1
                resume_query = a.resume
                on_start = lambda target_ui: target_ui.warn(f"no saved session matching {resume_query!r}")  # noqa: E731
            elif not headless:
                def _announce_resume(target_ui, _info=info):
                    t_label = f"{_info['tasks']} task{'s' if _info['tasks'] != 1 else ''}"
                    summary = f"resumed {_info['id']} · {t_label} · {_info['messages']} messages"
                    lost_warn = ("these variables couldn't be restored: " + ", ".join(_info["lost"])) if _info["lost"] else ""
                    _replay_or_sync(
                        agent, target_ui, header=summary, warns=[lost_warn] if lost_warn else [], preview=_info["preview"], dim_header=True
                    )

                on_start = _announce_resume
        if interactive_tty:
            prev_on_start = on_start

            def _on_start(target_ui):
                if prev_on_start is not None:
                    prev_on_start(target_ui)
                if wt_notice:
                    target_ui.dim(wt_notice)
                starter = getattr(target_ui, "start_update_check", None)
                if callable(starter):
                    starter()

            on_start = _on_start
        if a.goal is not None:
            return goal_shot(agent, a.goal, a.rounds, a.json, output_file=a.output_last_message, piped_stdin=piped_stdin)
        if a.prompt is not None:
            return one_shot(agent, a.prompt, a.json, output_file=a.output_last_message, piped_stdin=piped_stdin)
        if want_nsh:
            from . import nsh_host

            auto_dl = os.environ.get("WAZA_NSH_NO_DOWNLOAD", "").strip().lower() not in ("1", "true", "yes")
            extra = {"force": True} if a.tui == "nsh" else {}
            rc = nsh_host.run_nsh_tui(agent, ui, home=home, auto_download=auto_dl, on_start=on_start, **extra)
            if rc is not None:
                return rc
            # Seamless fallback to classic prompt_toolkit TUI if nsh-tui-host is unavailable.
            from .tui import Tui

            fallback_ui = Tui(home, ephemeral=a.ephemeral)
            if a.bypass:
                fallback_ui.permission = "bypass"
            else:
                fallback_ui.always = a.yes or policy is not None
            agent.emit = fallback_ui.event
            agent.confirm = fallback_ui.confirm
            ui = fallback_ui
        attach = getattr(ui, "attach", None)
        if attach:
            attach(agent)
        warm = getattr(agent.model, "warm", None)
        if interactive_tty and callable(warm):
            import threading

            threading.Thread(target=warm, name="waza-sdk-warm", daemon=True).start()
        return chat(agent, ui, on_start=on_start)
    finally:
        agent.close()
