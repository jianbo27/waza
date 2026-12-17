"""The terminal UI, the default when a person is at the terminal.

Replies, code and output scroll above; below sits one input line with slash-command completion,
history and a status bar.
"""

import math
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.application.current import get_app
from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition, has_completions
from prompt_toolkit.history import FileHistory, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import AfterInput, BeforeInput, ConditionalProcessor
from prompt_toolkit.styles import DynamicStyle
from prompt_toolkit.utils import get_cwidth
from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.pretty import Pretty
from rich.table import Table
from rich.text import Text

from . import __version__, keys, magpie, models, themes
from .agent import BLOCK, extract
from .cli import (
    COMMANDS,
    PERMISSIONS,
    _scan_workspace_files,
    code_preview,
    compacted,
    effort_of,
    goal_line,
    k,
    masked,
    model_label,
    sandbox_label,
    tilde,
)

_DEFAULT_THEME = themes.get("default")
STYLE = _DEFAULT_THEME.pt_style()


def truncate_cwidth(text, limit):
    """Truncate text to at most `limit` terminal display columns (CJK-aware)."""
    if limit <= 0:
        return ""
    if get_cwidth(text) <= limit:
        return text
    if limit == 1:
        return "…"
    out, cols = [], 0
    for ch in text:
        w = max(0, get_cwidth(ch))
        if cols + w > limit - 1:
            break
        out.append(ch)
        cols += w
    return "".join(out).rstrip() + "…"


_FILES_CACHE: tuple[str, float, list[str]] | None = None
_FILES_REFRESHING: set[str] = set()


def _workspace_files(cwd=None, limit=2000):
    """Fast cached list of project files for @path completion (never blocks typing once warm)."""
    global _FILES_CACHE
    root = str(Path(cwd or Path.cwd()).resolve())
    now = time.monotonic()
    cached = _FILES_CACHE
    if cached is not None and cached[0] == root:
        if now - cached[1] < 10.0:
            return cached[2]
        if root not in _FILES_REFRESHING:
            _FILES_REFRESHING.add(root)

            def _bg():
                global _FILES_CACHE
                try:
                    _FILES_CACHE = (root, time.monotonic(), _scan_workspace_files(root, limit))
                finally:
                    _FILES_REFRESHING.discard(root)

            threading.Thread(target=_bg, daemon=True).start()
        return cached[2]
    files = _scan_workspace_files(root, limit)
    _FILES_CACHE = (root, now, files)
    return files


def _at_fragment(text_before_cursor):
    """Return the active `@path` fragment right before the cursor, or None if not completing a file mention."""
    if not text_before_cursor or "@" not in text_before_cursor:
        return None
    at = text_before_cursor.rfind("@")
    if at > 0 and not text_before_cursor[at - 1].isspace():
        return None
    frag = text_before_cursor[at + 1 :]
    return None if any(c.isspace() for c in frag) else frag


class Slash(Completer):
    _MODEL_LIMIT = 200  # keep inline dropdown snappy while surfacing all common models; `/model` opens the full fuzzy picker

    def __init__(self, tui=None):
        self.tui = tui
        self._magpie_labels_cache: tuple[int, int, dict[str, str]] | None = None
        self._skills_cache: tuple[float, list[Any]] | None = None
        self._sessions_cache: tuple[float, list[dict[str, Any]]] | None = None

    def _magpie_labels(self):
        items = magpie.cached()
        cache = self._magpie_labels_cache
        if cache is not None and cache[0] == id(items) and cache[1] == len(items):
            return cache[2]
        labels = {f"magpie/{m['id']}": m.get("magpie_label") or "" for m in items}
        self._magpie_labels_cache = (id(items), len(items), labels)
        return labels

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text:
            return
        if not text.startswith("/"):
            frag = _at_fragment(text)
            if frag is not None:
                low = frag.lower()
                slash_low = f"/{low}"
                r0, r1, r2 = [], [], []
                for rel in _workspace_files():
                    rl = rel.lower()
                    if not low or rl.startswith(low):
                        r0.append(rel)
                        if len(r0) >= 80:
                            break
                    elif len(r0) + len(r1) < 80 and slash_low in rl:
                        r1.append(rel)
                    elif len(r0) + len(r1) + len(r2) < 80 and low in rl:
                        r2.append(rel)
                for rel in (r0 + r1 + r2)[:80]:
                    yield Completion(rel, start_position=-len(frag), display_meta="file")
            return
        if " " not in text:
            for cmd, help in COMMANDS.items():
                if cmd.startswith(text):
                    yield Completion(cmd, start_position=-len(text), display_meta=help.split("  ")[-1])
        elif text.startswith("/model ") and "\n" not in text:
            if self.tui is not None:
                self.tui._ensure_listings_warm()
            rest = text[len("/model ") :]
            parts = rest.split()
            ends_space = rest.endswith(" ")
            typed = "" if ends_space else (parts[-1] if parts else "")
            in_effort = (len(parts) >= 2) or (len(parts) == 1 and ends_space)
            if in_effort:
                known = models.levels_for(parts[0])
                choices = list(dict.fromkeys([*(known or ()), *models.LEVELS]))
            else:
                choices = [*models.LEVELS, *models.cached_listings()]
            labels = self._magpie_labels()
            low = typed.lower()
            shown = 0
            for choice in choices:  # the listings are read in the background on demand
                is_effort = in_effort or choice in models.LEVELS
                if choice.startswith(low) if is_effort else low in choice.lower():
                    meta = "reasoning effort" if is_effort else labels.get(choice, "")
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
                    shown += 1
                    if shown >= self._MODEL_LIMIT:
                        break
        elif text.startswith("/sandbox ") and "\n" not in text:
            typed = text[len("/sandbox ") :].lower()
            for choice, meta in (
                ("net on", "enable OS sandbox with network access"),
                ("net off", "enable OS sandbox without network access"),
                ("on", "enable OS sandbox"),
                ("off", "disable OS sandbox (full host access)"),
                ("e2b", "switch to E2B cloud microVM sandbox"),
                ("daytona", "switch to Daytona cloud sandbox"),
                ("sync", "upload workspace files to active cloud sandbox"),
                ("pull", "download file from active cloud sandbox"),
            ):
                if choice.startswith(typed) or typed in choice:
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith(("/skills ", "/skill ")) and "\n" not in text:
            from . import skills

            typed = text.split(" ", 1)[1].lower()
            for choice, meta in (
                ("list", "list all discovered skills"),
                ("show", "show active skill body"),
                ("off", "deactivate active skills"),
            ):
                if choice.startswith(typed):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
            now = time.monotonic()
            if self._skills_cache is None or now - self._skills_cache[0] > 2.0:
                self._skills_cache = (now, skills.discover())
            for sk in self._skills_cache[1]:
                if typed in sk.name.lower() or typed in sk.description.lower():
                    yield Completion(sk.name, start_position=-len(typed), display_meta=sk.description[:52])
        elif text.startswith("/import ") and text.count(" ") == 1:
            typed = text.split(" ", 1)[1].lower()
            for choice, meta in (
                ("claude", "import a Claude Code session"),
                ("codex", "import a Codex CLI session"),
                ("last", "import most recent Claude/Codex session"),
            ):
                if choice.startswith(typed):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith(("/connect ", "/disconnect ")) and text.count(" ") == 1:
            typed = text.split(" ", 1)[1]
            names = keys.load() if text.startswith("/disconnect") else {**keys.PROVIDERS, **keys.PRESETS, **keys.SANDBOX_SERVICES}
            for name in names:
                if name.startswith(typed):
                    yield Completion(name, start_position=-len(typed), display_meta=keys.info(name)["label"])
        elif text.startswith("/code ") and text.count(" ") == 1:
            typed = text.split(" ", 1)[1]
            for choice, meta in (
                ("fold", "collapse Python blocks while running"),
                ("expand", "show full Python blocks while running"),
                ("list", "pick any previous Python block to view"),
            ):
                if choice.startswith(typed):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith("/resume ") and text.count(" ") == 1:
            from . import sessions

            typed = text.split(" ", 1)[1]
            if "last".startswith(typed):
                yield Completion("last", start_position=-len(typed), display_meta="most recent session")
            agent = getattr(self.tui, "agent", None)
            if agent is not None:
                now = time.monotonic()
                if self._sessions_cache is None or now - self._sessions_cache[0] > 2.0:
                    self._sessions_cache = (now, sessions.list_sessions(agent.session.home, limit=100))
                for s in self._sessions_cache[1]:
                    if typed in s["id"] or typed.lower() in s["title"].lower():
                        yield Completion(s["id"], start_position=-len(typed), display_meta=s["title"][:48])
        elif text.startswith("/theme ") and text.count(" ") == 1:
            typed = text.split(" ", 1)[1].lower()
            for name, th in themes.THEMES.items():
                if typed in name or typed in th.label.lower():
                    yield Completion(name, start_position=-len(typed), display_meta=f"{th.label} ({th.mode}) · {th.note}")
        elif text.startswith(("/permission ", "/permissions ")) and text.count(" ") == 1:
            typed = text.split(" ", 1)[1].lower()
            for choice, meta in (
                ("ask", "ask before each code block"),
                ("auto", "run without asking (keeps sandbox)"),
                ("bypass", "bypass prompts and OS sandbox"),
            ):
                if choice.startswith(typed):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith("/learn ") and "\n" not in text:
            typed = text[len("/learn ") :].lower()
            for choice, meta in (
                ("now", "extract a tested tool from recent work"),
                ("auto on", "enable automatic post-task tool reflection"),
                ("auto off", "only run tool reflection on /learn"),
            ):
                if choice.startswith(typed) or typed in choice:
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith("/sandbox ") and "\n" not in text:
            typed = text[len("/sandbox ") :]
            tlow = typed.lower()
            for choice, meta in _STATIC_SUBCOMMANDS.get("/sandbox", ()):
                if choice.lower().startswith(tlow):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.startswith(("/vars ", "/var ")) and text.count(" ") == 1:
            from .cli import _parse_inventory_vars

            typed = text.split(" ", 1)[1].lower()
            agent = getattr(self.tui, "agent", None)
            if agent is not None:
                for var, desc in _parse_inventory_vars(agent.session.inventory()):
                    if typed in var.lower():
                        yield Completion(var, start_position=-len(typed), display_meta=desc[:48])
        elif text.count(" ") == 1:
            base, typed = text.split(" ", 1)
            tlow = typed.lower()
            for choice, meta in _STATIC_SUBCOMMANDS.get(base.lower(), ()):
                if choice.lower().startswith(tlow):
                    yield Completion(choice, start_position=-len(typed), display_meta=meta)
        elif text.count(" ") == 2 and "\n" not in text:
            base, sub, typed = text.split(" ", 2)
            blow, slow, tlow = base.lower(), sub.lower(), typed.lower()
            agent = getattr(self.tui, "agent", None)
            if agent is not None:
                if blow == "/mcp" and slow in ("trust", "tools", "rm", "remove", "del"):
                    from . import mcp_client

                    for sname, cfg in sorted(mcp_client.load_servers(agent.session.home).items()):
                        if tlow in sname.lower():
                            meta = "untrusted" if not cfg.get("trusted", True) else cfg.get("scope", "")
                            yield Completion(sname, start_position=-len(typed), display_meta=meta)
                elif blow == "/tools" and slow in ("show", "test", "history", "rollback", "approve", "rm", "export"):
                    from .toolbox import Toolbox

                    tb = Toolbox(agent.session.home / "tools")
                    unapp = set(getattr(getattr(agent.session, "toolbox", None), "unapproved", ()))
                    active = set(tb.names())
                    cand_names = list(tb.names())
                    if slow in ("history", "rollback"):
                        for rec in tb.history(limit=200):
                            rn = str(rec.get("name") or "")
                            if rn and rn not in active and rn not in cand_names:
                                cand_names.append(rn)
                    for tname in cand_names:
                        if tlow in tname.lower():
                            meta = "retired" if tname not in active else ("unapproved" if tname in unapp else "tool")
                            yield Completion(tname, start_position=-len(typed), display_meta=meta)
                elif blow in ("/worktree", "/wt") and slow in ("switch", "rm", "remove"):
                    from .cli import _list_git_worktrees

                    wts, _ = _list_git_worktrees()
                    for idx, wt in enumerate(wts):
                        name = "main" if idx == 0 else (wt.get("branch") or wt["path"].name)
                        if tlow in name.lower():
                            yield Completion(name, start_position=-len(typed), display_meta=str(wt["path"].name))


_STATIC_SUBCOMMANDS: dict[str, tuple[tuple[str, str], ...]] = {
    "/tools": (
        ("show", "print a saved tool's source"),
        ("test", "run saved tool test suites (0 tokens)"),
        ("history", "show the tool mutation journal"),
        ("rollback", "restore a prior verified version of a tool"),
        ("approve", "approve a saved tool to run outside the sandbox"),
        ("rm", "retire a saved tool"),
        ("export", "export a tool as a portable .py file"),
        ("import", "verify in sandbox and import a .py tool"),
    ),
    "/plan": (("go", "execute the active approved plan"), ("clear", "clear the active plan")),
    "/review": (("--staged", "review staged changes only"), ("HEAD~1", "review the latest commit")),
    "/commit": (("-a", "include modified tracked files in draft and commit"), ("--all", "include modified tracked files in draft and commit")),
    "/init": (("--force", "overwrite existing WAZA.md"), ("WAZA.md", "generate WAZA.md instructions"), ("AGENTS.md", "generate AGENTS.md instructions")),
    "/memory": (
        ("list", "list project and global memories"),
        ("add", "save a project memory across sessions"),
        ("global", "save a global memory across all projects"),
        ("search", "search saved memories"),
        ("rm", "remove a memory by ID (p1 / g1)"),
        ("clear", "clear memories (project, global, or all)"),
    ),
    "/mcp": (
        ("list", "list configured external MCP servers"),
        ("tools", "inspect tools exposed by MCP servers"),
        ("trust", "approve a project MCP server from .waza/mcp.json"),
        ("add", "register an external stdio MCP server"),
        ("rm", "remove an external MCP server"),
        ("reload", "reload configured MCP servers"),
    ),
    "/worktree": (
        ("list", "list active git worktrees"),
        ("new", "create and switch to an isolated git worktree"),
        ("switch", "switch to a worktree or main"),
        ("rm", "remove an inactive git worktree"),
    ),
    "/copy": (("answer", "copy the latest answer to clipboard"), ("code", "copy the latest Python code block to clipboard")),
    "/update": (("check", "check latest release without installing"), ("now", "check and upgrade immediately")),
    "/share": (
        ("answer", "copy shareable Q&A Markdown card to clipboard"),
        ("html", "export standalone dark/light HTML report"),
        ("gist", "publish secret GitHub Gist and copy URL"),
    ),
    "/pin": (("list", "list pinned notes"), ("clear", "drop all pins"), ("rm", "remove pin by number")),
    "/test": (("--fix", "fix test failures automatically"),),
    "/rewind": (("--files", "also restore tracked git files"),),
    "/jobs": (("cancel all", "cancel all background jobs"),),
    "/diff": (("--stat", "compact git diff summary"), ("--cached", "staged changes")),
    "/goal": (("clear", "clear the active goal"),),
    "/sandbox": (
        ("on", "enable local OS sandbox (workspace writable)"),
        ("read-only", "OS-enforced read-only local sandbox (workspace writes blocked)"),
        ("off", "disable sandbox (full host access)"),
        ("net on", "enable network inside local OS sandbox"),
        ("net off", "disable network inside local OS sandbox"),
        ("e2b", "switch to remote E2B cloud microVM sandbox"),
        ("daytona", "switch to remote Daytona cloud workspace sandbox"),
        ("sync", "upload workspace files to active cloud sandbox"),
        ("pull", "download file from active cloud sandbox"),
    ),
}
_STATIC_SUBCOMMANDS["/mem"] = _STATIC_SUBCOMMANDS["/memory"]
_STATIC_SUBCOMMANDS["/wt"] = _STATIC_SUBCOMMANDS["/worktree"]
_STATIC_SUBCOMMANDS["/pins"] = _STATIC_SUBCOMMANDS["/pin"]


class History(FileHistory):
    """The input history, minus /connect lines: whatever follows /connect stays out of the file."""

    def store_string(self, string):
        if not string.lstrip().lower().startswith("/connect"):
            super().store_string(string)


_CTRL_O_SEQS = (
    ("c-o",),
    ("escape", "[", "1", "1", "1", ";", "5", "u"),  # CSI-u Ctrl+o
    ("escape", "[", "7", "9", ";", "5", "u"),  # CSI-u Ctrl+O
    ("escape", "[", "7", "9", ";", "6", "u"),  # CSI-u Ctrl+Shift+O
    ("escape", "[", "1", "1", "1", ";", "6", "u"),  # CSI-u Ctrl+Shift+o
    ("escape", "[", "2", "7", ";", "5", ";", "1", "1", "1", "~"),  # modifyOtherKeys Ctrl+o
    ("escape", "[", "2", "7", ";", "6", ";", "7", "9", "~"),  # modifyOtherKeys Ctrl+Shift+O
)


def newline_bindings():
    kb = KeyBindings()

    @kb.add("escape", "enter")  # Esc then Enter (or Alt+Enter) inserts a newline; Enter sends
    @kb.add("escape", "[", "1", "3", ";", "2", "u")  # CSI-u Shift+Enter
    @kb.add("escape", "[", "2", "7", ";", "2", ";", "1", "3", "~")  # modifyOtherKeys Shift+Enter
    def _(event):
        event.current_buffer.insert_text("\n")

    return kb


class _NextSuggest(AutoSuggest):
    """Inline suffix ghost-text when the user starts typing the predicted next sentence."""

    def __init__(self, tui):
        self.tui = tui

    def get_suggestion(self, buffer, document):
        pred = self.tui._prediction
        if not pred:
            return None
        text = document.text
        if not text or text.startswith("/"):
            return None
        if pred.lower().startswith(text.lower()) and len(pred) > len(text):
            return Suggestion(pred[len(text) :])
        return None


class Tui:
    def __init__(self, home, input=None, output=None, console=None, theme=None, *, ephemeral=False):
        # Bind the real stdout now: code blocks redirect sys.stdout while they run.
        self.console = console or Console(file=sys.stdout, highlight=False)
        self.theme = themes.get(theme) if theme else themes.current()
        self._predict_lock = threading.Lock()
        self._prediction: str = ""
        self._predict_seq: int = 0
        self._predict_timer: threading.Timer | None = None
        self.predictor: Any = models.predict_next
        self._staged_images: list[dict[str, Any]] = []
        self._saved_vdiscard: Any = None
        self._confirm_code: str = ""
        if ephemeral:
            history = InMemoryHistory()
        else:
            try:
                home.mkdir(parents=True, exist_ok=True)
                hist_path = home / "history"
                if not hist_path.exists() and not hist_path.is_symlink():
                    fd = os.open(str(hist_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    os.close(fd)
                elif hist_path.is_file() and not hist_path.is_symlink():
                    os.chmod(hist_path, 0o600)
                history = History(str(hist_path))
            except OSError:
                history = InMemoryHistory()
        # Pass the cached Style directly: PromptSession already wraps `self.style` in DynamicStyle,
        # so double-wrapping with DynamicStyle(lambda: ...) added per-frame overhead on every keystroke.
        common: dict[str, Any] = {"style": self.theme.pt_style(), "input": input, "output": output}

        def _needs_completion():
            buf = get_app().current_buffer
            txt = buf.document.text_before_cursor
            return (txt.startswith("/") and "\n" not in txt) or (_at_fragment(txt) is not None)

        slash_or_at = Condition(_needs_completion)
        self._auto_suggest = _NextSuggest(self)
        self.prompt = PromptSession(
            history=history,
            completer=Slash(self),
            complete_while_typing=slash_or_at,
            auto_suggest=None,  # enabled dynamically only while a prediction is active (avoids 2nd empty redraw per key!)
            reserve_space_for_menu=6,  # keeps `/` & `@` dropdown visible at bottom row
            key_bindings=self.bindings(),
            bottom_toolbar=self.toolbar,
            placeholder=self._placeholder,
            erase_when_done=True,  # what was typed comes back as a block of its own (echo)
            **common,
        )
        self.prompt.default_buffer.auto_suggest = None  # bypass PromptSession's always-truthy DynamicAutoSuggest!
        self.prompt.default_buffer.on_text_changed += self._on_user_typing
        self.ask = PromptSession(history=InMemoryHistory(), **common)
        self._confirm_session = PromptSession(history=InMemoryHistory(), key_bindings=self._confirm_bindings(), **common)
        # Zero artificial redraw throttling + instant Escape (15ms VT100 flush, 40ms chord timeout).
        for sess in (self.prompt, self.ask, self._confirm_session):
            sess.app.ttimeoutlen = 0.015
            sess.app.timeoutlen = 0.04
            sess.app.max_render_postpone_time = 0.0
            sess.app.min_redraw_interval = 0.0
        self._term_width = getattr(self.console, "_width", None) or self.console.width
        self.input, self.output = input, output
        self.interactive = True
        self._warmed = False
        self.agent = None
        self.spinner = None
        self._waiting: Waiting | None = None
        self._stream_live = None
        self._stream_text: Text | None = None
        self.permission = "ask"  # ask | auto | bypass
        self.fold = True  # always fold Python code blocks by default; /code expand changes default, Ctrl-O expands on demand
        self.code_blocks: list[str] = []
        self._expanded: set[int] = set()
        self._last_code = ""
        self._work_start: float | None = None
        self._toolbar_cache: tuple[Any, list[tuple[str, str]]] | None = None
        self._esc_stop: tuple[int, int, threading.Thread, tuple[int, list[Any]]] | None = None
        self._busy_depth = 0
        self._confirm_prev_perm: str | None = None
        # On a real terminal, a y/n/a/Enter reply that lands this soon after the prompt was typed ahead, not chosen.
        self._confirm_arm_s = 0.5 if input is None else 0.0
        self._last_spin_update = 0.0
        self._update_latest: str = ""
        self._update_command: str = ""
        self._update_announced: str = ""

    def _confirm_bindings(self):
        kb = KeyBindings()
        for seq in _CTRL_O_SEQS:

            @kb.add(*seq, eager=True)
            def _(event):
                event.app.exit(result="v")

        @kb.add("c-y", eager=True)
        def _(event):
            pending = getattr(self, "_confirm_code", "")
            if pending:
                from .cli import _copy_text

                run_in_terminal(lambda: self.dim("copied block to clipboard" if _copy_text(pending) else "clipboard unavailable"))
            elif self.agent is not None:
                from .cli import copy_cmd

                run_in_terminal(lambda: copy_cmd(self.agent, self, "answer"))

        @kb.add("escape", eager=True)
        def _(event):
            event.app.exit(result="__cancel__")

        for seq in (("s-tab",), ("escape", "[", "9", ";", "2", "u")):

            @kb.add(*seq, eager=True)
            def _(event):
                self._confirm_prev_perm = self.permission
                self.cycle_permission()
                event.app.exit(result="__cycle__")

        return kb

    def _ensure_listings_warm(self):
        if self._warmed:
            return
        self._warmed = True
        threading.Thread(target=self._warm_listings, daemon=True).start()

    def _placeholder(self):
        pred = self._prediction
        if pred:
            limit = max(24, self._term_width - 14)
            shown = truncate_cwidth(pred, limit)
            return [("class:placeholder", shown), ("class:placeholder.key", "  [Tab]")]
        perm = getattr(self, "permission", "auto")
        if perm == "ask":
            return [("class:placeholder", "Ask mode: approve every block before running (shift+tab to cycle)")]
        if perm == "bypass":
            return [("class:placeholder", "Bypass mode: unsandboxed & auto-approved (shift+tab to cycle)")]
        return [("class:placeholder", "Auto mode: sandboxed code auto-approved (shift+tab to cycle)")]

    def _refresh_prompt_ui(self):
        app = self.prompt.app
        if not getattr(app, "_is_running", False):
            return

        def _refresh():
            buf = app.current_buffer
            pred = self._prediction
            self.prompt.default_buffer.auto_suggest = self._auto_suggest if pred else None
            if buf.text:
                # Never interrupt/redraw while the user is actively typing unrelated text!
                if not pred or not pred.lower().startswith(buf.text.lower()):
                    self.prompt.default_buffer.auto_suggest = None
                    return
                buf.suggestion = self._auto_suggest.get_suggestion(buf, buf.document)
            app.invalidate()

        loop = getattr(app, "loop", None)
        if loop is not None:
            try:
                loop.call_soon_threadsafe(_refresh)
                return
            except RuntimeError:
                pass
        app.invalidate()

    def _on_user_typing(self, buf):
        """Cancel any pending debounced prediction timer and disable auto_suggest if typed text diverges."""
        txt = buf.text
        if not txt:
            return
        pred = self._prediction
        if not pred or not pred.lower().startswith(txt.lower()):
            buf.auto_suggest = None
        with self._predict_lock:
            timer = self._predict_timer
            if timer is not None:
                timer.cancel()
                self._predict_timer = None
                self._predict_seq += 1

    def take_staged_images(self) -> list[dict[str, Any]]:
        if not self._staged_images:
            return []
        out = list(self._staged_images)
        self._staged_images.clear()
        return out

    def clear_prediction(self):
        with self._predict_lock:
            if self._predict_timer is not None:
                self._predict_timer.cancel()
                self._predict_timer = None
            self._predict_seq += 1
            self._prediction = ""
        self.prompt.default_buffer.auto_suggest = None

    def set_prediction(self, text):
        val = (text or "").strip()
        with self._predict_lock:
            self._prediction = val
        self.prompt.default_buffer.auto_suggest = self._auto_suggest if val else None
        self._refresh_prompt_ui()

    def start_predict(self, agent, task, answer):
        """Predict the likely next user prompt after a short idle debounce so immediate typing has 0% GIL contention."""
        with self._predict_lock:
            if self._predict_timer is not None:
                self._predict_timer.cancel()
                self._predict_timer = None
            self._predict_seq += 1
            seq = self._predict_seq
            self._prediction = ""
        predictor = self.predictor
        if predictor is None or not answer:
            return
        model = agent.model

        def worker():
            with self._predict_lock:
                if seq != self._predict_seq:
                    return
            try:
                suggestion = predictor(model, task, answer) or ""
            except Exception:
                return
            changed = False
            with self._predict_lock:
                if seq == self._predict_seq and suggestion:
                    self._prediction = suggestion
                    changed = True
            if changed:
                self._refresh_prompt_ui()

        # Debounce real network predictions by 1.2s so fast follow-up typing never contends with TLS/Pydantic GIL!
        delay = 1.2 if predictor is models.predict_next else 0.0
        if delay > 0:
            timer = threading.Timer(delay, worker)
            timer.daemon = True
            with self._predict_lock:
                if seq == self._predict_seq:
                    self._predict_timer = timer
                    timer.start()
        else:
            threading.Thread(target=worker, daemon=True).start()

    def replay_messages(self, messages, *, header: str = "", warn: str = ""):
        """Replay a resumed/imported conversation into the classic terminal UI."""
        from .rpc import timeline_entries_from_messages

        self._stop()
        entries, blocks = timeline_entries_from_messages(messages, fold=self.fold)
        self.code_blocks = blocks
        self._expanded = set()
        self._last_code = blocks[-1] if blocks else ""
        t = self.theme
        if header:
            self.say(header)
        if warn:
            self.warn(warn)
        for e in entries:
            kind = e.get("kind")
            if kind == "user":
                self.console.print()
                self.console.print(Text.assemble(("▎ ", f"bold {t.accent}"), (e["text"], "bold")))
            elif kind == "action":
                if e.get("prose"):
                    self.console.print(Markdown(e["prose"], style=t.dim, code_theme=t.syntax))
                if self.fold:
                    self._folded_code(e["id"], e["code"])
                else:
                    self.show_code(e["id"], e["code"])
            elif kind == "output":
                lines = e["text"].splitlines() or [""]
                shown, more = lines[:20], len(lines) - 20
                body = "\n".join(("  ⎿ " if i == 0 else "    ") + line for i, line in enumerate(shown))
                if more > 0:
                    body += f"\n    … {more} more lines"
                self.console.print(Text(body, style=t.dim))
            elif kind == "answer":
                self.console.print()
                answer = Table.grid(padding=(0, 1), expand=True)
                answer.add_column(width=1, style=t.accent)
                answer.add_column(ratio=1)
                answer.add_row("●", Markdown(e["text"], code_theme=t.syntax))
                self.console.print(answer)
            elif kind == "dim":
                self.dim(e["text"])

    def sync_code_blocks(self, messages):
        """Rebuild tracked Python code blocks from conversation messages (for /resume or /model switch)."""
        from .compact import text_of

        self.code_blocks = []
        self._expanded = set()
        self._last_code = ""
        for m in messages or ():
            if m.get("role") != "assistant":
                continue
            src = extract(text_of(m.get("content", "")))
            if src:
                self.code_blocks.append(src)
                self._last_code = src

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

    def cycle_permission(self):
        """Cycle permission mode: ask -> auto -> bypass -> ask."""
        idx = PERMISSIONS.index(self.permission) if self.permission in PERMISSIONS else 0
        self.permission = PERMISSIONS[(idx + 1) % len(PERMISSIONS)]
        return self.permission

    def _warm_listings(self):
        providers = keys.connected()
        if len(providers) <= 1:
            for p in providers:
                models.listing(p)
            return
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(providers))) as pool:
            list(pool.map(models.listing, providers))

    def attach(self, agent):
        self.agent = agent

    def _expand_latest_code(self):
        """Expand the latest folded Python block once (never duplicating panels or mutating the default fold policy)."""
        if not self.code_blocks:
            self.console.print(Text("no python code blocks yet", style=self.theme.faint))
            return
        unexpanded = [i for i in range(len(self.code_blocks), 0, -1) if i not in self._expanded]
        if unexpanded:
            self.show_code(unexpanded[0])
            return
        n = len(self.code_blocks)
        unit = "block" if n == 1 else "blocks"
        self.console.print(
            Text(f"all {n} python {unit} already expanded · /code list to browse · /code fold|expand for default", style=self.theme.faint)
        )

    def bindings(self):
        """The input line's keys: Esc Enter / Shift+Enter for a new line, Tab/Right to apply next-sentence prediction,
        Shift+Tab to toggle permission mode, and Ctrl-O to expand the latest folded Python block."""
        kb = newline_bindings()

        has_prediction = Condition(
            lambda: bool(self._prediction)
            and not get_app().current_buffer.text.startswith("/")
            and (
                not get_app().current_buffer.text
                or (
                    get_app().current_buffer.cursor_position == len(get_app().current_buffer.text)
                    and self._prediction.lower().startswith(get_app().current_buffer.text.lower())
                    and len(self._prediction) > len(get_app().current_buffer.text)
                )
            )
        )

        def _apply_prediction(event):
            buf = event.current_buffer
            with self._predict_lock:
                pred = self._prediction
                self._prediction = ""
            if not pred:
                return
            if not buf.text:
                buf.insert_text(pred)
            elif pred.lower().startswith(buf.text.lower()):
                buf.insert_text(pred[len(buf.text) :])
            buf.suggestion = None
            event.app.invalidate()

        @kb.add("tab", filter=has_prediction & ~has_completions, eager=True)
        @kb.add("right", filter=has_prediction & ~has_completions, eager=True)
        @kb.add("c-e", filter=has_prediction & ~has_completions, eager=True)
        def _(event):
            _apply_prediction(event)

        @kb.add("escape", filter=has_completions, eager=True)
        def _(event):
            event.current_buffer.cancel_completion()

        for seq in (("s-tab",), ("escape", "[", "9", ";", "2", "u")):

            @kb.add(*seq, filter=~has_completions)
            def _(event):
                prev = self.permission
                self.cycle_permission()
                if self.agent is not None:
                    from .cli import sync_permission

                    def _sync():
                        if not sync_permission(self.agent, self):
                            self.permission = prev

                    run_in_terminal(_sync)
                else:
                    event.app.invalidate()

        @kb.add("c-y", eager=True)
        def _(event):
            if self.agent is not None:
                from .cli import copy_cmd

                run_in_terminal(lambda: copy_cmd(self.agent, self, "answer"))

        def _paste_clipboard(event):
            from .cli import _MAX_ATTACH_IMAGES, _read_clipboard_paste

            kind, val, _ = _read_clipboard_paste()
            if kind == "image" and isinstance(val, dict):
                if len(self._staged_images) < _MAX_ATTACH_IMAGES:
                    idx = len(self._staged_images) + 1
                    blk = {**val, "_label": f"Image #{idx}"}
                    self._staged_images.append(blk)
                    kb_sz = max(1, int(blk.get("_bytes") or 0) // 1024)
                    run_in_terminal(lambda: self.dim(f"attached Image #{idx} ({kb_sz} KB); send with your next prompt"))
                else:
                    run_in_terminal(lambda: self.warn(f"max {_MAX_ATTACH_IMAGES} images per prompt"))
                event.app.invalidate()
            elif kind == "text" and isinstance(val, str) and val:
                event.current_buffer.insert_text(val)

        kb.add("c-v", eager=True)(_paste_clipboard)
        kb.add("escape", "v", eager=True)(_paste_clipboard)

        for seq in _CTRL_O_SEQS:

            @kb.add(*seq, eager=True)
            def _(event):
                run_in_terminal(self._expand_latest_code)

        return kb

    # --- chrome ---

    def toolbar(self):
        """The status bar: the model and its effort first, then how full the context is (yellow past 70%, red
        past 90%), the tools, the tokens, the sandbox and the permission mode."""
        a = self.agent
        if a is None:
            return []
        t = a.total
        unconnected = isinstance(a.model, models.Unconnected)
        has_connected = bool(keys.connected()) if unconnected else True
        effort = effort_of(a.model)
        goal_rounds = a.goal.rounds if a.goal and not a.goal.met else None
        saved_policy = getattr(a, "_saved_policy", None)
        sb_label = (
            "no sandbox"
            if self.permission == "bypass"
            else (saved_policy.label() if a.policy is None and saved_policy is not None else sandbox_label(a))
        )
        if getattr(self.prompt.app, "_is_running", False):
            try:
                cols = self.prompt.app.output.get_size().columns
                if cols:
                    self._term_width = cols
            except Exception:
                pass
        cache_key = (
            id(a.model),
            self.theme.name,
            getattr(a.model, "served", None),
            getattr(a.model, "spec", None) if unconnected else None,
            has_connected,
            effort,
            goal_rounds,
            a.used,
            a.budget,
            len(a.session.made),
            t.get("in", 0),
            t.get("cached", 0),
            t.get("out", 0),
            self.permission,
            self.fold,
            sb_label,
            self._update_latest,
            self._term_width,
        )
        if self._toolbar_cache is not None and self._toolbar_cache[0] == cache_key:
            return self._toolbar_cache[1]
        share = (a.used / a.budget) if a.budget > 0 else 0.0
        sep = ("class:bar.sep", " · ")
        parts = [("class:bar.model", f" {model_label(a.model)}")]
        if unconnected:
            parts = [("class:bar.warn", " no model · /model" if has_connected else " no model · /connect")]
            if a.model.spec:
                parts = [("class:bar.model", f" {a.model.name}"), ("class:bar.warn", " not connected · /connect")]
        if effort:
            parts.append(("", f" {effort}"))
        if goal_rounds is not None:
            parts += [sep, ("", f"goal, round {goal_rounds}")]
        level = "class:bar.alert" if share >= 0.9 else "class:bar.warn" if share >= 0.7 else ""
        ctx_seg = [sep, (level, f"context {share:.0%}")]
        ctx_short = [sep, (level, f"ctx {share:.0%}")]
        tools_seg = [sep, ("", f"{len(a.session.made)} tools")]
        tok_in, tok_c = t.get("in", 0), t.get("cached", 0)
        tok_out = t.get("out", 0)
        if tok_in and tok_c:
            pct_c = min(100, round(100 * tok_c / tok_in))
            tok_seg = [sep, ("", f"{k(tok_in)} in "), ("class:bar.good", f"({pct_c}% cached)"), ("", f", {k(tok_out)} out")]
            tok_short = [sep, ("class:bar.good", f"{k(tok_in)}/{k(tok_out)} ({pct_c}%)")]
        else:
            tok_seg = [sep, ("", f"{k(tok_in)} in, {k(tok_out)} out")]
            tok_short = [sep, ("", f"{k(tok_in)}/{k(tok_out)}")]
        if self.permission == "bypass":
            mode = ("class:bar.alert", "bypass")
        else:
            mode = ("", "auto") if self.permission == "auto" else ("class:bar.warn", "ask")
        code_mode = ("", "code folded") if self.fold else ("", "code full")
        upd_full = [sep, ("class:bar.warn", f"↑ {self._update_latest} (/update)")] if self._update_latest else []
        upd_short = [sep, ("class:bar.warn", f"↑ {self._update_latest}")] if self._update_latest else []
        hint_seg = [sep, ("class:bar.sep", "Ctrl-O · Shift+Tab")]
        sb_seg = [sep, ("", sb_label)]
        mode_seg = [sep, mode]
        # Keep bottom toolbar strictly 1 line so it never wraps or clips at 80 columns.
        max_cols = max(32, self._term_width - 1)
        candidates = [
            parts + ctx_seg + tools_seg + tok_seg + upd_full + [sep, code_mode] + sb_seg + hint_seg + mode_seg,
            parts + ctx_seg + tools_seg + tok_seg + upd_full + [sep, code_mode] + sb_seg + mode_seg,
            parts + ctx_seg + tools_seg + tok_short + upd_short + sb_seg + mode_seg,
            parts + ctx_short + tok_short + upd_short + sb_seg + mode_seg,
            parts + ctx_short + upd_short + sb_seg + mode_seg,
            parts + ctx_short + sb_seg + mode_seg,
            parts + ctx_short + mode_seg,
        ]
        full = candidates[-1]
        for cand in candidates:
            if get_cwidth("".join(txt for _, txt in cand)) <= max_cols:
                full = cand
                break
        if get_cwidth("".join(txt for _, txt in full)) > max_cols:
            # Strip provider prefix or clamp leftmost model label so total width is guaranteed <= max_cols.
            m_style, m_txt = full[0]
            if "/" in m_txt:
                short_m = " " + m_txt.strip().split("/", 1)[1]
                alt = [(m_style, short_m), *full[1:]]
                if get_cwidth("".join(txt for _, txt in alt)) <= max_cols:
                    full = alt
            if get_cwidth("".join(txt for _, txt in full)) > max_cols:
                rest_w = get_cwidth("".join(txt for _, txt in full[1:]))
                avail = max(4, max_cols - rest_w)
                full = [(full[0][0], truncate_cwidth(full[0][1], avail)), *full[1:]]
                while len(full) > 2 and get_cwidth("".join(txt for _, txt in full)) > max_cols:
                    full = [full[0], *full[2:]]
        self._toolbar_cache = (cache_key, full)
        return full

    def set_theme(self, name):
        """Switch the TUI's active color theme immediately and display a compact palette swatch."""
        self._stop()
        self.theme = themes.get(name)
        style = self.theme.pt_style()
        self.prompt.style = style
        self.ask.style = style
        self._confirm_session.style = style
        t = self.theme
        swatch = Text.assemble(
            ("theme: ", t.faint),
            (t.label, f"bold {t.accent}"),
            (f" ({t.name}, {t.mode})  ", t.dim),
            ("● ", t.accent),
            ("● ", t.success),
            ("● ", t.warn),
            ("●", t.alert),
        )
        self.console.print(swatch)

    def _print_update_notice(self, latest: str, cmd: str = ""):
        t = self.theme
        via = f" ({cmd})" if cmd else ""
        line = Text.assemble(
            ("↑ update available: ", f"bold {t.warn}"),
            (f"waza {__version__} → {latest}", "bold"),
            (f" · run /update{via}", t.dim),
        )
        self.console.print(line)

    def notify_update(self, info, *, silent=False):
        latest = str(info.get("latest") or "") if isinstance(info, dict) else ""
        cmd = str(info.get("command_display") or "") if isinstance(info, dict) and latest else ""
        changed = (latest, cmd) != (self._update_latest, self._update_command)
        self._update_latest = latest
        self._update_command = cmd
        if not latest:
            self._update_announced = ""
        if changed:
            self._toolbar_cache = None
        should_print = bool(
            latest
            and not silent
            and latest != self._update_announced
            and self.agent is not None
            and not getattr(self.agent, "messages", None)
        )
        if should_print:
            self._update_announced = latest
        app = self.prompt.app
        if getattr(app, "_is_running", False):
            def _apply():
                if should_print:
                    run_in_terminal(lambda: self._print_update_notice(latest, cmd))
                app.invalidate()

            loop = getattr(app, "loop", None)
            if loop is not None:
                try:
                    loop.call_soon_threadsafe(_apply)
                    return
                except RuntimeError:
                    pass
            _apply()
        elif should_print:
            self._print_update_notice(latest, cmd)

    def start_update_check(self):
        from . import updater

        updater.check_async(lambda info: self.notify_update(info, silent=bool(info.get("from_cache"))))

    def banner(self, agent):
        from . import updater

        self.agent = agent
        upd = updater.cached_update()
        if upd is not None:
            self._update_latest = str(upd.get("latest") or "")
            self._update_command = str(upd.get("command_display") or "")
            self._update_announced = self._update_latest
        t = self.theme
        rows = Table.grid(padding=(0, 2))
        rows.add_column(style=t.faint)
        rows.add_column()
        effort = effort_of(agent.model)
        waiting = isinstance(agent.model, models.Unconnected)
        if waiting and not agent.model.spec:
            rows.add_row("model", Text("none", style=t.warn))
        else:
            state = ("  not connected", t.warn) if waiting else (f"  effort {effort}" if effort else "", t.faint)
            rows.add_row("model", Text.assemble((agent.model.name, "bold"), state))
        rows.add_row("tools", f"{len(agent.session.made)} made · {tilde(agent.session.home)}")
        from .cli import sandbox_description

        _, sb_desc, sb_active = sandbox_description(agent, self.permission)
        if sb_active:
            head, sep, tail = sb_desc.partition(" · ")
            rows.add_row("code", Text.assemble((head, t.success), (f"{sep}{tail}" if sep else "", t.dim)))
        else:
            rows.add_row("code", Text(sb_desc, style=t.warn))
        if self._update_latest:
            via = f" ({self._update_command})" if self._update_command else ""
            rows.add_row(
                "update",
                Text.assemble(
                    (f"↑ waza {__version__} → {self._update_latest} available", f"bold {t.warn}"),
                    (f" · run /update{via}", t.dim),
                ),
            )
        hint = Text(
            "/help · /sandbox · /skills · /import · Ctrl-O code · Esc Enter new line",
            style=t.faint,
        )
        title = Text.assemble(("waza", f"bold {t.accent}"), (f" {__version__}", t.faint))
        body = Group(rows, Text(), hint)
        self.console.print(
            Panel(body, title=title, title_align="left", box=box.ROUNDED, border_style=t.faint, expand=False, padding=(0, 1))
        )
        threading.Thread(target=_workspace_files, name="waza-files-warm", daemon=True).start()
        warm = getattr(agent.model, "warm", None)
        if callable(warm):
            threading.Thread(target=warm, name="waza-sdk-warm", daemon=True).start()

    def read(self):
        self._stop()
        self._work_start = None
        self._term_width = getattr(self.console, "_width", None) or self.console.width
        self.console.print()
        # If VT100 CPR failed earlier, prompt_toolkit hides bottom_toolbar permanently; print compact status line above ›.
        renderer = getattr(self.prompt.app, "renderer", None)
        if renderer is not None and getattr(renderer, "cpr_support", None) == "NOT_SUPPORTED" and self.agent is not None:
            bar = "".join(t for _, t in self.toolbar()).strip()
            if bar:
                self.console.print(Text(truncate_cwidth(bar, self.console.width), style=self.theme.faint))
        self._disable_vdiscard()
        try:
            text = self.prompt.prompt([("class:prompt", "› ")])
        finally:
            self._restore_vdiscard()
        stripped = text.strip()
        if stripped and stripped.lower() not in ("/exit", "/quit"):
            self.echo(masked(text))
        return text

    def echo(self, text):
        """What you typed, on a band of its own across the terminal."""
        t = self.theme
        width = self.console.width
        for i, line in enumerate(text.splitlines() or [""]):
            row = Text.assemble(("› " if i == 0 else "  ", f"bold {t.accent}"), line, style=t.user_bg)
            row.align("left", max(width, row.cell_len))
            self.console.print(row, overflow="fold")

    def footer(self, text):
        """The line under an answer: turns, blocks, time and tokens, in line with the answer's text."""
        self._stop()
        self._work_start = None
        self.console.print(Text(f"  {text}", style=self.theme.faint))

    def clear(self, agent):
        """/clear: a new conversation on a clean screen, the scrollback too, under the banner again."""
        self._stop()
        self._work_start = None
        self._last_code = ""
        self.code_blocks = []
        self._expanded = set()
        self._staged_images.clear()
        self.clear_prediction()
        self.console.clear()
        if self.console.is_terminal:
            self.console.file.write("\x1b[3J")  # the scrollback, which clearing the screen leaves
            self.console.file.flush()
        self.banner(agent)
        self.console.print(Text("new conversation; variables and tools stay", style=self.theme.faint))

    def help(self):
        """/help: the commands, with compact left column so 80-col terminals never squeeze descriptions."""
        t = self.theme
        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True)
        table.add_column()
        for cmd, text in COMMANDS.items():
            form, _, desc = text.partition("  ") if text.startswith(cmd) else (cmd, "", text)
            args = form[len(cmd) :].strip()
            right = Text.assemble((f"{args}  ", t.faint), (desc, t.dim)) if args else Text(desc, style=t.dim)
            table.add_row(Text(cmd, style=t.accent), right)
        table.add_row(Text("!<cmd>", style=t.accent), Text("run a shell command locally (0 tokens)", style=t.dim))
        self.console.print(table)

    # --- output ---

    def say(self, text):
        self._stop()
        self.console.print(Text(text))

    def dim(self, text):
        self._stop()
        self.console.print(Text(text, style=self.theme.faint))

    def warn(self, text):
        self._stop()
        self.console.print(Text(text, style=self.theme.warn))

    def show_diff(self, diff_text):
        """Render git diff with theme syntax highlighting."""
        self._stop()
        from rich.syntax import Syntax

        t = self.theme
        code = Syntax(diff_text, "diff", theme=t.syntax, background_color="default", word_wrap=True)
        self.console.print(Panel(code, title="git diff", title_align="left", box=box.ROUNDED, border_style=t.faint, padding=(0, 1)))

    def show_code(self, index=None, src=None):
        """Print a Python code block expanded in a syntax-highlighted panel."""
        self._stop()
        if src is None:
            if not self.code_blocks:
                self.dim("no python code blocks yet")
                return
            if index is None:
                index = len(self.code_blocks)
            elif index < 0:
                index = len(self.code_blocks) + index + 1
            if not (1 <= index <= len(self.code_blocks)):
                self.warn(f"no python block #{index} (1..{len(self.code_blocks)})")
                return
            src = self.code_blocks[index - 1]
        if index:
            self._expanded.add(index)
        from rich.syntax import Syntax

        t = self.theme
        n = len(src.splitlines()) or 1
        label = f"▾ python #{index} ({n} line{'s' if n != 1 else ''})" if index else f"▾ python ({n} line{'s' if n != 1 else ''})"
        code = Syntax(src, "python", theme=t.syntax, background_color="default", word_wrap=True)
        self.console.print(Panel(code, title=label, title_align="left", box=box.ROUNDED, border_style=t.faint, padding=(0, 1)))

    def _folded_code(self, index, src):
        """Print a compact one-line collapsed summary for a Python block."""
        t = self.theme
        n = len(src.splitlines()) or 1
        preview = code_preview(src, limit=max(24, self.console.width - 36))
        unit = "line" if n == 1 else "lines"
        self.console.print(
            Text.assemble(
                ("▸ ", t.accent),
                (f"python #{index}", "bold"),
                (f" · {preview}" if preview else "", t.dim),
                (f"  ({n} {unit} · Ctrl-O expand · /code #{index})", t.faint),
            )
        )

    def _start_stream_live(self, chunk: str):
        t = self.theme
        self._stream_text = Text(chunk)
        grid = Table.grid(padding=(0, 1), expand=True)
        grid.add_column(width=1, style=t.accent)
        grid.add_column(ratio=1)
        grid.add_row("●", self._stream_text)
        self._stream_live = Live(
            grid,
            console=self.console,
            refresh_per_second=20,
            transient=True,
            vertical_overflow="crop",
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self._stream_live.start()

    def _stop_stream(self):
        if self._stream_live is not None:
            self._stream_live.stop()
            self._stream_live = None
        self._stream_text = None

    def event(self, kind, data):
        t = self.theme
        if kind == "stream":
            chunk = str(data or "")
            if not chunk:
                return
            if self.spinner is not None:
                self.spinner.stop()
                self.spinner = None
            if self._stream_live is None or self._stream_text is None:
                self._start_stream_live(chunk)
            else:
                # O(1) append to persistent Rich Text; Live's 20 FPS refresh thread renders smoothly without O(N^2) joins.
                self._stream_text.append(chunk)
            return
        if kind == "stream_reset":
            self._stop_stream()
            return
        if kind == "stream_thinking":
            chars = data.get("chars", 0) if isinstance(data, dict) else 0
            if chars and self._stream_live is None:
                now = time.monotonic()
                if self.spinner is not None and self._waiting is not None:
                    if now - self._last_spin_update >= 0.12:
                        self._last_spin_update = now
                        self._waiting.verb = "Thinking"
                        self._waiting.detail = f"reasoning · {chars:,} chars"
                else:
                    self._last_spin_update = now
                    self._spin("Thinking", f"reasoning · {chars:,} chars")
            return
        if kind == "stream_code":
            self._stop_stream()
            lines = data.get("lines", 1) if isinstance(data, dict) else 1
            idx = len(self.code_blocks) + 1
            now = time.monotonic()
            if self.spinner is not None and self._waiting is not None:
                if lines <= 1 or now - self._last_spin_update >= 0.12:
                    self._last_spin_update = now
                    self._waiting.verb = "Writing"
                    self._waiting.detail = f"python #{idx} ({lines}L)"
            else:
                self._last_spin_update = now
                self._spin("Writing", f"python #{idx} ({lines}L)")
            return
        if kind == "progress":
            # Update the existing Running spinner in place; never call self._stop() here so background progress
            # cannot race with or tear down an active Rich.Live stream.
            line = str(data or "").strip()
            if line and self._stream_live is None and self.spinner is not None and self._waiting is not None:
                now = time.monotonic()
                if now - self._last_spin_update >= 0.15:
                    self._last_spin_update = now
                    preview = code_preview(self._last_code, 32)
                    detail = f"{preview} · {line}" if preview else line
                    self._waiting.verb = "Running"
                    self._waiting.detail = detail[:110]
            return
        if kind in ("stream_end", "usage"):
            # Keep the transient Live visible until the next visual event (answer/action/note) prints via self._stop().
            return
        self._stop()
        if kind == "wait":
            self._spin("Thinking")
        elif kind == "working":
            if isinstance(data, tuple) and len(data) == 2:
                self._spin(str(data[0] or "Running"), str(data[1] or ""))
            else:
                self._spin("Running", str(data or ""))
        elif kind == "run":
            preview = code_preview(self._last_code, limit=max(24, self.console.width - 24))
            self._spin("Running", f"python3 - {preview}" if preview else "python3")
        elif kind == "steer":
            s_text = str(data or "").strip()
            if s_text:
                self.console.print(Text.assemble(("  ↳ ", f"bold {t.accent}"), s_text))
        elif kind == "action":
            prose = BLOCK.sub("", data).strip()
            if prose:
                self.console.print(Markdown(prose, style=t.dim, code_theme=t.syntax))
            src = extract(data)
            self._last_code = src
            self.code_blocks.append(src)
            idx = len(self.code_blocks)
            if self.fold:
                self._folded_code(idx, src)
            else:
                self.show_code(idx, src)
        elif kind == "output":
            lines = data.splitlines() or [""]
            shown, more = lines[:20], len(lines) - 20
            body = "\n".join(("  ⎿ " if i == 0 else "    ") + line for i, line in enumerate(shown))
            if more > 0:
                body += f"\n    … {more} more lines"
            self.console.print(Text(body, style=t.dim))
            pol = getattr(self.agent, "policy", None)
            if pol is not None and not getattr(pol, "network", False):
                from .cli import looks_like_sandbox_net_block

                if looks_like_sandbox_net_block(data):
                    self.console.print(
                        Text("  ▲ sandbox blocked network access — run /sandbox net on then /retry", style=t.warn)
                    )
        elif kind == "answer":
            self._work_start = None
            self.console.print()
            answer = Table.grid(padding=(0, 1), expand=True)  # a bullet, and the answer hanging beside it
            answer.add_column(width=1, style=t.accent)
            answer.add_column(ratio=1)
            answer.add_row("●", Markdown(data, code_theme=t.syntax) if isinstance(data, str) else Pretty(data))
            self.console.print(answer)
        elif kind == "note":
            self.console.print(Text(str(data), style=t.faint))
        elif kind == "made":
            self.console.print(Text.assemble(("+ made tool ", t.success), (str(data), f"bold {t.success}")))
        elif kind == "learn":
            self.console.print(Text("looking for something worth keeping as a tool", style=t.faint))
        elif kind == "learn_hint":
            self.console.print(
                Text("tip: recurring work detected — run /learn to turn it into a tested tool (/learn auto on)", style=t.faint)
            )
        elif kind == "goal":
            line, good = goal_line(data)
            self.console.print(Text(line, style=f"bold {t.success}" if good else t.accent))
        elif kind == "compacting":
            self._spin("Compacting", "conversation")
        elif kind == "compact":
            self.console.print(Text(compacted(data), style=t.faint))

    def pick(self, label, options, current=None, hint=None, keys=None, style_for=None):
        """(action, option) picked from a list (see Picker): action "take" for Enter, or one of keys' actions;
        None when left with Esc."""
        self._stop()
        self._stop_esc_watcher()
        try:
            return Picker(
                label,
                options,
                current=current,
                hint=hint,
                keys=keys,
                style=self.theme.pt_style(),
                style_for=style_for,
            ).run(self.input, self.output)
        except (EOFError, KeyboardInterrupt):
            return None

    def secret(self, prompt):
        """A line typed without echo, such as an API key; None on Ctrl-C or Ctrl-D. Asked in a session of its own,
        with no history, so the Up arrow at a later question can't bring the key back."""
        self._stop()
        self._stop_esc_watcher()
        session = PromptSession(style=self.theme.pt_style(), input=self.input, output=self.output, history=InMemoryHistory())
        try:
            return session.prompt([("class:ask", prompt)], is_password=True)
        except (EOFError, KeyboardInterrupt):
            return None

    def line(self, prompt, *, default: str = ""):
        self._stop()
        self._stop_esc_watcher()
        try:
            return self.ask.prompt([("class:ask", prompt)], default=default)
        except (EOFError, KeyboardInterrupt):
            return None

    def confirm(self, code):
        from .agent import classify_code_risk

        self._stop()
        self._stop_esc_watcher()
        if self.always:
            return True
        shown = not self.fold
        risk = classify_code_risk(code)
        theme = getattr(self, "theme", None)
        console = getattr(self, "console", None)
        if theme is not None and console is not None and risk.get("summary"):
            r_style = theme.alert if risk["level"] == "high" else (theme.warn if risk["level"] == "medium" else theme.faint)
            console.print(Text(f"  [{risk['level']}] {risk['summary']}", style=r_style))
        self._disable_vdiscard()
        self._confirm_code = code
        try:
            armed = self._confirm_arm_s <= 0.0
            asked = time.monotonic()
            while True:
                choices = "[Y/n/f(guide)/a] " if shown else "[Y/n/f(guide)/a/v · Ctrl-O view] "
                try:
                    answer = self._confirm_session.prompt([("class:ask", "run this block? "), ("class:hint", choices)]).strip().lower()
                except EOFError:
                    return False
                if not armed and answer in ("", "y", "yes", "n", "no", "a", "f") and time.monotonic() - asked < self._confirm_arm_s:
                    self.dim("ignored a reply typed before the prompt appeared")
                    asked = time.monotonic()
                    continue
                armed = True
                if answer == "__cancel__":
                    raise KeyboardInterrupt
                if answer == "__cycle__":
                    prev = self._confirm_prev_perm
                    self._confirm_prev_perm = None
                    if self.agent is not None:
                        from .cli import sync_permission

                        if not sync_permission(self.agent, self):
                            if prev is not None:
                                self.permission = prev
                            continue
                    self.dim(f"permission: {self.permission}")
                    if self.always:
                        return True
                    continue
                if not shown and answer in ("v", "view"):
                    self.show_code(len(self.code_blocks) or None, code)
                    shown = True
                    continue
                if answer in ("v", "view"):
                    continue
                if answer in ("f", "feedback", "guide"):
                    fb = self.line("tell waza what to do instead: ")
                    if fb is None:
                        continue
                    fb = fb.strip()
                    if not fb:
                        continue
                    return fb
                if answer == "a":
                    self.always = True
                    self.dim("permission: auto for the rest of the session (/permission ask to go back)")
                    return True
                if answer in ("", "y", "yes"):
                    return True
                if answer in ("n", "no"):
                    return False
                self.dim("enter y (yes), n (no), f (decline with guidance), a (auto), or v / Ctrl-O (view)")
        finally:
            self._confirm_code = ""
            self._restore_vdiscard()
            if self._busy_depth > 0:
                self._start_esc_watcher()

    # --- spinner ---

    def _start_esc_watcher(self):
        """Listen for standalone Esc while a task runs in Classic TUI (cbreak with ISIG kept on for Ctrl-C)."""
        if self._esc_stop is not None or self.input is not None or not sys.stdin.isatty():
            return
        saved = None
        pipes: tuple[int, int] | None = None
        try:
            import select
            import signal
            import termios
            import tty

            if not hasattr(signal, "pthread_kill"):
                return
            fd = sys.stdin.fileno()
            orig = termios.tcgetattr(fd)
            saved = (fd, [*orig[:6], list(orig[6])])
            r_pipe, w_pipe = os.pipe()
            pipes = (r_pipe, w_pipe)
            tty.setcbreak(fd, termios.TCSANOW)
            main_tid = threading.main_thread().ident

            def _watch():
                last_sigint = 0.0
                try:
                    while True:
                        ready, _, _ = select.select([fd, r_pipe], [], [])
                        if r_pipe in ready:
                            break
                        if fd in ready:
                            ch = os.read(fd, 1)
                            if not ch:
                                break
                            if ch == b"\x1b":
                                more, _, _ = select.select([fd], [], [], 0.025)
                                if more:
                                    os.read(fd, 64)
                                elif main_tid is not None:
                                    now = time.monotonic()
                                    if now - last_sigint >= 5.0:
                                        last_sigint = now
                                        signal.pthread_kill(main_tid, signal.SIGINT)
                            elif ch == b"\x03" and main_tid is not None:
                                now = time.monotonic()
                                if now - last_sigint >= 5.0:
                                    last_sigint = now
                                    signal.pthread_kill(main_tid, signal.SIGINT)
                except OSError:
                    pass

            th = threading.Thread(target=_watch, name="waza-esc-watch", daemon=True)
            th.start()
            self._esc_stop = (r_pipe, w_pipe, th, saved)
        except Exception:
            if saved is not None:
                try:
                    import termios

                    termios.tcsetattr(saved[0], termios.TCSANOW, saved[1])
                except Exception:
                    pass
            if pipes is not None:
                for pfd in pipes:
                    try:
                        os.close(pfd)
                    except OSError:
                        pass
            self._esc_stop = None

    def _stop_esc_watcher(self):
        st = self._esc_stop
        self._esc_stop = None
        if st is None:
            return
        import termios

        r_pipe, w_pipe, th, saved = st
        try:
            os.write(w_pipe, b"x")
        except OSError:
            pass
        th.join(timeout=0.2)
        for pfd in (r_pipe, w_pipe):
            try:
                os.close(pfd)
            except OSError:
                pass
        try:
            termios.tcsetattr(saved[0], termios.TCSANOW, saved[1])
        except Exception:
            pass

    def set_busy(self, flag: bool):
        if flag:
            self._busy_depth += 1
            if self._busy_depth == 1:
                self._start_esc_watcher()
        else:
            self._busy_depth = max(0, self._busy_depth - 1)
            if self._busy_depth == 0:
                self._stop()
                self._stop_esc_watcher()

    def _disable_vdiscard(self):
        if self._saved_vdiscard is not None or self.input is not None or not sys.stdin.isatty():
            return
        try:
            import termios

            fd = sys.stdin.fileno()
            attrs = termios.tcgetattr(fd)
            changed = False
            cc = list(attrs[6])
            vdis = bytes([getattr(termios, "_POSIX_VDISABLE", 0)])
            for name in ("VDISCARD", "VDSUSP"):
                if hasattr(termios, name):
                    idx = getattr(termios, name)
                    if cc[idx] != vdis and cc[idx] != 0:
                        cc[idx] = vdis
                        changed = True
            if changed:
                self._saved_vdiscard = (fd, [*attrs[:6], list(attrs[6])])
                attrs[6] = cc
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            self._saved_vdiscard = None

    def _restore_vdiscard(self):
        saved = self._saved_vdiscard
        self._saved_vdiscard = None
        if saved is None:
            return
        try:
            import termios

            termios.tcsetattr(saved[0], termios.TCSANOW, saved[1])
        except Exception:
            pass

    def _spin(self, verb, detail=""):
        # No stdout redirection: a block prints into waza's capture, and a spinner stopped mid-block must not take it over.
        if self._work_start is None:
            self._work_start = time.monotonic()
        if self.spinner is not None and self._waiting is not None:
            self._waiting.verb = verb
            self._waiting.detail = detail
            return
        if self.spinner is not None:
            self.spinner.stop()
            self.spinner = None
        w = Waiting(verb, detail, start=self._work_start, color_system=self.console.color_system, theme=self.theme)
        self._waiting = w
        self.spinner = Live(
            w,
            console=self.console,
            refresh_per_second=16,
            transient=True,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self.spinner.start()

    def _stop(self):
        self._stop_stream()
        if self.spinner is not None:
            self.spinner.stop()
            self.spinner = None
        self._waiting = None


def format_elapsed(seconds):
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    return f"{total // 60}m {total % 60}s"


def shimmer_text(word, phase, color_system, theme=None):
    """Animated highlight wave sweeping across `word`, adapting smoothly to the active theme and color depth."""
    if not word or not color_system:
        return Text(word)
    t = theme or _DEFAULT_THEME
    base_rgb, peak_rgb = t.shimmer_base, t.shimmer_peak
    light = t.mode == "light"
    span = len(word) + 8
    pos = (phase * 14.0) % span - 2.0
    radius = 2.6
    out = Text()
    for i, ch in enumerate(word):
        dist = abs(i - pos)
        intensity = 0.5 * (1.0 + math.cos(math.pi * dist / radius)) if dist < radius else 0.0
        if color_system == "truecolor":
            r = int(base_rgb[0] + (peak_rgb[0] - base_rgb[0]) * intensity)
            g = int(base_rgb[1] + (peak_rgb[1] - base_rgb[1]) * intensity)
            b = int(base_rgb[2] + (peak_rgb[2] - base_rgb[2]) * intensity)
            style = f"bold #{r:02x}{g:02x}{b:02x}" if intensity > 0.65 else f"#{r:02x}{g:02x}{b:02x}"
        elif color_system == "256":
            if light:
                style = "bold grey15" if intensity > 0.72 else "grey30" if intensity > 0.4 else "grey46" if intensity > 0.15 else "grey62"
            else:
                style = "bold white" if intensity > 0.72 else "grey85" if intensity > 0.4 else "grey66" if intensity > 0.15 else "grey46"
        else:
            style = "bold" if intensity > 0.55 else "" if intensity > 0.15 else "dim"
        out.append(ch, style=style)
    return out


class Waiting:
    """Animated command-execution status with a shimmer wave on the verb and an elapsed Working timer."""

    def __init__(self, verb, detail="", start=None, color_system=None, theme=None):
        self.verb, self.detail = verb, detail
        self.t0 = time.monotonic()
        self.start = self.t0 if start is None else start
        self.color_system = color_system
        self.theme = theme or _DEFAULT_THEME

    def __rich__(self):
        now = time.monotonic()
        top = shimmer_text(self.verb, now - self.t0, self.color_system, theme=self.theme)
        if self.detail:
            top.append(f" {self.detail}", style=self.theme.dim)
        bottom = Text.assemble(
            (f"Working · {format_elapsed(now - self.start)}", self.theme.dim),
            ("  ·  Esc / Ctrl-C stops", self.theme.faint),
        )
        return Group(top, bottom)


class Picker:
    """waza's list to pick from. Its first line is a band like the one tasks are typed on (`model › `): typing
    filters, and the letters that match light up. The arrows move the › cursor; ←→ change the level of the row
    under it when it has levels (a model's effort); Enter takes it; Esc leaves. The last line says what the keys
    do for that row.

    Options are dicts with a title and a value, and maybe a group (a lower-case name over its rows), a note
    (faint, on the right), a mark ("●" on, "○" off, "+"), levels, and the level picked among them."""

    ROWS = 12  # rows shown at once

    def __init__(self, label, options, placeholder="type to filter", current=None, hint=None, keys=None, style=None, style_for=None):
        self.label, self.options, self.placeholder = label, options, placeholder
        self.hint_for = hint or (lambda option: "enter pick · esc back")
        self.keys = keys or {}  # more keys that end the pick, as {"c-x": "disconnect"}
        self.style = style or STYLE
        self.style_for = style_for  # optional (selected_option) -> Style for live preview while browsing
        self.rows, self.items, self.item_rows, self.index, self.top = [], [], [], 0, 0
        self.width = max([get_cwidth(o["title"]) for o in options] + [8])
        self._index = [
            (
                o,
                o["title"].lower(),
                " ".join(str(o.get(k) or "") for k in ("title", "value", "group", "note")).lower(),
            )
            for o in options
        ]
        self.search = Buffer(multiline=False, on_text_changed=lambda _: self.filter())
        self.filter()
        for i, option in enumerate(self.items):  # start on the current one, in the middle of the rows shown
            if current is not None and option["value"] == current:
                self.move(i)
                row = self.item_rows[i]
                self.top = max(0, min(row - self.ROWS // 2, len(self.rows) - self.ROWS))

    @property
    def selected(self):
        return self.items[self.index] if self.items else None

    def filter(self):
        """The rows for what is typed: every option under its group, or the matches, best first."""
        query = self.search.text.strip().lower()
        if query:
            words = query.split()
            found = [(o, tlow) for o, tlow, hay in self._index if all(w in hay for w in words)]
            found.sort(key=lambda pair: (not pair[1].startswith(query), query not in pair[1]))
            self.rows = [("item", o) for o, _ in found]
        else:
            self.rows, group = [], None
            for o in self.options:
                if o.get("group") and o["group"] != group:
                    group = o["group"]
                    self.rows.append(("group", group))
                self.rows.append(("item", o))
        self.items = [o for kind, o in self.rows if kind == "item"]
        self.item_rows = [i for i, (kind, _) in enumerate(self.rows) if kind == "item"]
        self.index = self.top = 0

    def move(self, to):
        if not self.items:
            return
        self.index = max(0, min(len(self.items) - 1, to))
        row = self.item_rows[self.index]
        if row <= self.top:  # scrolled up to it, with its group's name when that is just above
            self.top = row - 1 if row > 0 and self.rows[row - 1][0] == "group" else row
        elif row >= self.top + self.ROWS:
            self.top = row - self.ROWS + 1

    def step(self, by):
        """The selected row's level, one up or down."""
        o = self.selected
        if o and o.get("levels"):
            levels = o["levels"]
            at = levels.index(o["level"]) if o.get("level") in levels else 0
            o["level"] = levels[max(0, min(len(levels) - 1, at + by))]

    def lit(self, title, style):
        """The title, its letters that match what is typed lit."""
        words = self.search.text.lower().split()
        if not words:
            return [(style, title)]
        tlow = title.lower()
        lit = set()
        for word in words:
            at = tlow.find(word)
            if at >= 0:
                lit.update(range(at, at + len(word)))
        if not lit:
            return [(style, title)]
        match_style = f"{style} class:pick.match"
        out, run_style, start = [], None, 0
        for i in range(len(title)):
            st = match_style if i in lit else style
            if st != run_style:
                if run_style is not None:
                    out.append((run_style, title[start:i]))
                run_style, start = st, i
        if run_style is not None:
            out.append((run_style, title[start:]))
        return out

    def listing(self):
        if not self.rows:
            return [("class:pick.note", "    nothing matches")]
        columns = get_app().output.get_size().columns
        width = min(self.width, max(12, columns // 2))
        out = []
        for kind, o in self.rows[self.top : self.top + self.ROWS]:
            if kind == "group":
                out.append(("class:pick.group", f"    {o}\n"))
                continue
            chosen = o is self.selected
            mark = o.get("mark") or " "
            title = truncate_cwidth(o["title"], width)
            levels, level = o.get("levels"), o.get("level")
            if chosen and levels:
                right = [("class:pick.level", f"‹ {level} ›")]
            elif levels:
                right = [("class:pick.range", levels[0] if len(levels) == 1 else f"{levels[0]}–{levels[-1]}")]
            else:
                right = []
            right_len = sum(get_cwidth(t) for _, t in right)
            note = truncate_cwidth(o.get("note") or "", max(0, columns - width - right_len - 14))
            gap = " " * max(1, columns - 8 - width - get_cwidth(note) - right_len - 2)
            out += [
                ("class:pick.cursor", "  › " if chosen else "    "),
                ("class:pick.on" if mark == "●" else "class:pick.off", mark),
                ("", " "),
                *self.lit(title, "class:pick.chosen" if chosen else ""),
                ("", " " * max(1, width - get_cwidth(title) + 2)),
                ("class:pick.note", note),
                ("", gap),
                *right,
                ("", "\n"),
            ]
        out.pop()  # no newline after the last row
        return out

    def hint(self):
        where = f"{self.index + 1}/{len(self.items)} · " if len(self.rows) > self.ROWS and self.items else ""
        return [("class:pick.hint", f"    {where}{self.hint_for(self.selected) if self.selected else 'esc back'}")]

    def run(self, input=None, output=None):
        kb = KeyBindings()
        has_levels = Condition(lambda: bool(self.selected and self.selected.get("levels")))

        @kb.add("up")
        @kb.add("c-p")
        def _(event):
            self.move(self.index - 1)

        @kb.add("down")
        @kb.add("c-n")
        def _(event):
            self.move(self.index + 1)

        @kb.add("pageup")
        def _(event):
            self.move(self.index - self.ROWS)

        @kb.add("pagedown")
        def _(event):
            self.move(self.index + self.ROWS)

        @kb.add("left", filter=has_levels)
        def _(event):
            self.step(-1)

        @kb.add("right", filter=has_levels)
        def _(event):
            self.step(1)

        @kb.add("enter")
        def _(event):
            if self.selected:
                event.app.exit(result=("take", self.selected))

        @kb.add("escape", eager=True)
        @kb.add("c-c")
        def _(event):
            event.app.exit(result=None)

        for key, action in self.keys.items():

            @kb.add(key, eager=True)
            def _(event, action=action):
                if self.selected:
                    event.app.exit(result=(action, self.selected))

        empty = Condition(lambda: not self.search.text)
        band = Window(
            BufferControl(
                self.search,
                input_processors=[
                    BeforeInput(f" {self.label} › ", style="class:pick.label"),
                    ConditionalProcessor(AfterInput(self.placeholder, style="class:pick.band class:placeholder"), empty),
                ],
            ),
            height=1,
            style="class:pick.band",
        )
        rows = Window(
            FormattedTextControl(self.listing),
            height=lambda: Dimension.exact(max(1, min(len(self.rows), self.ROWS))),
        )
        layout = HSplit([band, rows, Window(FormattedTextControl(self.hint), height=1)])
        style_for = self.style_for
        active_style = DynamicStyle(lambda: style_for(self.selected) or self.style) if style_for is not None else self.style
        app = Application(
            layout=Layout(layout, focused_element=band),
            key_bindings=kb,
            style=active_style,
            erase_when_done=True,
            max_render_postpone_time=0.002,
            input=input,
            output=output,
        )
        app.ttimeoutlen = 0.08
        app.timeoutlen = 0.1
        return app.run()
