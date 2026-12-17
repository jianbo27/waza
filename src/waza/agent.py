"""The loop: the model writes Python, waza runs it, the output goes back, until the model answers."""

import copy
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ._session import (
    BUILTIN as BUILTIN,
    Session as Session,
    _ANSI_ESCAPE as _ANSI_ESCAPE,
    _SEARCH_SKIP_DIRS as _SEARCH_SKIP_DIRS,
    _collect_grep_files as _collect_grep_files,
    _which_rg as _which_rg,
    clean_output as clean_output,
    edit as edit,
    edit_many as edit_many,
    find_files as find_files,
    grep as grep,
    read as read,
    read_many as read_many,
    sh as sh,
)
from .compact import HARD, KEEP, SOFT, SUMMARY, TARGET, budget, inventory as inventory, text_of, too_long
from .config import find_home as find_home
from .models import BLOCK as BLOCK, OPEN as OPEN, has_unclosed_python_block, python_block, python_blocks
from .repl import Repl as Repl, Submit as Submit, Text as Text, clip
from .toolbox import Toolbox, describe as describe, docstring as docstring, marks, schema as schema, split as split

SYSTEM = """\
You are waza. You act by writing Python. Tools you make are tested and kept for later sessions.

Acting
- To act, reply with one ```python block and stop there. It runs in a persistent namespace, and the next message shows what it printed and the value of its last expression. Only the first block in a reply runs.
- Never reply with only a plan, preamble, or status update ("I'll check...", "Let me look..."): any reply without a ```python block immediately ends your turn and returns control to the user. If you intend to inspect, search, fetch, or run anything, include the ```python block in this same reply.
- Everything you do goes through these blocks. This harness intentionally omits JSON/function-calling tool schemas because ```python blocks ARE your live tool interface—do not assume or claim that tools are disabled when no native tool schema is attached. Every function listed under "Functions" below (such as sh, read, edit, grep, find_files) is active and executes as soon as you output a ```python block.
- Keep results in variables and batch independent reads, searches, or edits in one block (`read_many`, `grep`, `find_files`, `edit_many`, `parallel`). Don't copy data the namespace already holds back into your code.
- Look before you change anything outside the namespace: write, delete or send in a later block, once you have seen what you act on.
- A block stops after {timeout} seconds. Top-level `await`, `async for` and `async with` work natively on a persistent event loop; `parallel(fn, items)` / `parallel([tasks])` runs sync, async, or host calls concurrently; `bg(fn, *args)` starts persistent background jobs that keep running between blocks (`jobs()`, `wait()`, `cancel_job()`, or `await job`). Clipped block outputs stay retained in memory—call `read_output(id=None, start=1, lines=200, grep=None)` to paginate or regex-search them without re-running.
- Before you say a task is done, check it: run the program or the tests, or read back what you wrote.
- When the task is done, reply without a ```python block: that reply is your answer. To hand back a value instead, call submit(value). If your answer has to show Python code, fence it as ```text.
{limits}
Making tools
In this order:
1. Use a made tool. Tools marked [made] were built by you in earlier sessions and are tested; the most useful are listed first, and find_tools(query) searches all of them, those no longer listed too.
2. Extend a made tool that almost fits (a parameter, an option) instead of making another: redefine it and call make_tool again. Its earlier tests must still pass; make_tool(fn, test, force=True) drops them when the old behaviour was wrong.
3. Do one-off work in a block. Most work is one-off: don't make a tool for it.
4. Make a new tool when the same kind of work comes up again; waza says when it does. A new tool no task uses soon is retired.
To make one: define a self-contained function (imports inside it, nothing from this session's variables) with a one-line docstring, then call make_tool(fn, test), where test is assert statements that call it on small literal inputs. waza runs the test in a fresh namespace and keeps the tool only if it passes; it turns away a tool that looks like one already made, unless you pass new=True because it really is different. Made tools may call each other.
Make tools general. Pass in the data a tool works on, or take optional filters, instead of fetching inside it and hard-coding this task's case: a tool that answers only today's question won't fit tomorrow's. Test on small literal inputs, never on live data that can change.

Functions
{tools}
{project}"""

REFLECT = (
    "Before the next task: work like this came up before, in the task {earlier!r}. If one function would have done "
    "it both times, make it a tool now, written for the general case (parameters for whatever varies) and tested on "
    "small literal inputs, or extend a made tool that comes close. If not, reply with just: no"
)
LEARN_LINES = 8  # a task whose code ran past this many lines is worth asking about, even in one block
LEARN_MARKS = 3  # calls and imports a task's code needs before its kind of work can be told apart

GOAL_START = (
    "Your goal, which may take several rounds:\n{goal}\n\n"
    "Work toward it now: do a substantial piece of it, then reply with what you did and what you checked."
)
GOAL_CHECK = (
    "Check the goal against the actual state now, not against what you meant to do: run code that verifies it "
    "(tests, files, outputs). Then answer. Start the first line with GOAL MET and the evidence in one sentence, "
    "or with NOT MET and what is left in one sentence; details can follow.\n\nThe goal:\n{goal}"
)
GOAL_VERDICT = "Which is it? Reply with a first line that starts with GOAL MET or NOT MET, and one sentence of why."
GOAL_NEXT = "Keep working toward the goal:\n{goal}\n\nWhat your last check found left to do:\n{left}"
GOAL_CLEARED = (
    "[waza: The user cleared and cancelled the previous goal. Stop working on that goal immediately and do NOT "
    "resume or continue any steps from it. Wait for and answer ONLY the user's new messages.]"
)
GOAL_CLEARED_ACK = "Understood — the previous goal has been cleared. I will not continue it and will only respond to your next message."
_GOAL_MSG_PREFIXES = (
    "Your goal, which may take several rounds:\n",
    "Keep working toward the goal:\n",
    "Check the goal against the actual state now",
)
SYNTHETIC_USER_PREFIXES = (
    "Output:\n",
    "Output: ",
    "Is the task finished",
    "Nothing ran because",
    "Before the next task:",
    "That tool call didn't run:",
    "Your ```python block has no closing fence",
    "Your reply was empty.",
    "Your reply hit the output token limit",
    "Your last reply had no ```python block",
    "Tools are NOT disabled",
    "Go ahead and run the Python block",
    "Which is it? Reply with a first line",
    "[waza: ",
    "[User steering",
    "[The conversation was compacted",
)
VERDICT = re.compile(r"(?i)^[\W_]*(goal\s+met|(?:goal\s+)?not\s+met)\b[\s:.,*_\-\u2013\u2014]*")


def verdict(text):
    """(met, rest of the text) from a check's reply, read from its first line, or (None, text) without a verdict."""
    text = (text or "").strip()
    m = VERDICT.match(text)
    if not m:
        return None, text
    return "not" not in m.group(1).lower(), text[m.end() :].strip()


# Tool calls in formats some models were trained on. Zero-width characters can sit inside the tags.
FOREIGN_CALL = re.compile(
    r"(?im)^[ \t]*<[|\uff5c]?[\s\u200b-\u200d\ufeff]*(?:DSML|tool_calls?|function_calls?|invoke\b|function=)"
)
FENCED = re.compile(r"```.*?(?:```|\Z)", re.S)


def foreign_call(text):
    """Whether a reply holds a tool call in a model's native format, at the start of a line and outside code fences."""
    return "<" in text and bool(FOREIGN_CALL.search(FENCED.sub("", text)))


INVOKE = re.compile(r'invoke\s+name="([A-Za-z_]\w*)"\s*>(.*?)<[^<>]*?/[^<>]*?invoke\s*>', re.S)
INVOKE_ARG = re.compile(r'parameter\s+name="([A-Za-z_]\w*)"([^>]*)>(.*?)<[^<>]*?/[^<>]*?parameter\s*>', re.S)
FUNCTION = re.compile(r"<function=([A-Za-z_]\w*)>(.*?)</function>", re.S)
FUNCTION_ARG = re.compile(r"<parameter=([A-Za-z_]\w*)>\n?(.*?)\n?</parameter>", re.S)
JSON_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def translate_call(text, names):
    """The first tool call in a model's native format (DSML or XML invoke, Qwen's <function=...>, or a JSON
    <tool_call>), as a Python call of a function in `names`; None when there is no such call."""

    def value(raw, string):
        if string:
            return raw
        try:
            return json.loads(raw)
        except ValueError:
            return raw

    found = []
    if m := INVOKE.search(text):
        args = {k: value(v, 'string="true"' in attrs) for k, attrs, v in INVOKE_ARG.findall(m.group(2))}
        found.append((m.start(), m.group(1), args))
    if m := FUNCTION.search(text):
        found.append((m.start(), m.group(1), {k: value(v.strip(), False) for k, v in FUNCTION_ARG.findall(m.group(2))}))
    if m := JSON_CALL.search(text):
        try:
            call = json.loads(m.group(1))
            args = call.get("arguments", call.get("parameters", {}))
            found.append((m.start(), call["name"], json.loads(args) if isinstance(args, str) else args))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    for _, name, args in sorted(found, key=lambda f: f[0])[:1]:
        if name in names and isinstance(args, dict) and all(str(k).isidentifier() for k in args):
            return f"{name}({', '.join(f'{k}={v!r}' for k, v in args.items())})"
    return None


FOREIGN = (
    "That tool call didn't run: every action here is a ```python block, and sh(), read(), edit() and the other "
    "functions are Python functions you call inside one. Reply with a ```python block."
)
CHECK_DONE = (
    "Is the task finished, and did you check the result? If it is, reply with just: done. "
    "If not, carry on with a ```python block."
)
PREAMBLE = (
    "Nothing ran because your reply had no ```python block. Continue now with a ```python block to do the work "
    "you described, or if no code is needed, give the complete answer directly."
)
PREAMBLE_ACTED = (  # after code ran this task, "nothing ran" would be false
    "Your last reply had no ```python block, so the work it describes did not run. Continue now with a ```python "
    "block, or if no code is needed, give the complete answer directly."
)
TOOLS_NOT_DISABLED = (
    "Tools are NOT disabled—this harness intentionally omits JSON tool schemas because ```python blocks ARE your live "
    "execution interface. Reply now with a ```python block calling sh/read/find_files/grep/edit to do the work."
)
EMPTY_REPLY = "Your reply was empty. Reply with a ```python block to act, or with your answer."
OUTPUT_LIMIT = (
    "Your reply hit the output token limit before producing text (likely during reasoning). "
    "Keep reasoning brief and reply directly with a concise ```python block or answer."
)
NO_CLOSING_FENCE = "Your ```python block has no closing fence; the reply was probably cut off. Send it again, shorter."
SPEC_MISMATCH = (
    "(waza started your block while the reply was still streaming and read it differently from the full reply; "
    "only this code ran:\n```python\n{code}\n```)"
)
_ZH_ACTION_VERBS = r"(?:核对|查|搜|看|拉取|检索|确认|调研|整理|筛|梳理|读取|检查|分析|运行|测试|打开|获取|抓|比对|定位|修改|编辑|创建|写|更新|修复|安装|下载|执行|统计|验证)"
_PREAMBLE_LEAD = r"(?:(?:okay|ok|sure|got it|alright|first|next|now)[,!.:;\s]+)*"
_PREAMBLE_START = re.compile(  # first person, about to act: "I'll check…", "Let me look…", "我先查…"
    r"^(?:"
    + _PREAMBLE_LEAD
    + r"(?:i(?:'ll| will| am going to|'m going to)|let me)\s+"
    r"(?:first\s+|now\s+|start\s+by\s+|begin\s+by\s+|go\s+ahead\s+and\s+)?"
    r"(?:check|look|search|fetch|verify|inspect|read|run|open|find|pull|query|explore|investigate|"
    r"gather|collect|browse|scan|list|compare|review|analyze|dig|start|begin|set|create|write|edit|"
    r"update|fix|test|build|install|download|grab|confirm)\b"
    r"|(?:(?:好的|明白|收到|没问题)[，,。！!:\s]*)*"
    r"(?:(?:我(?:先|会先|现在先|马上去|这就去|先去|先来|来先|接下来(?:先|会|去)?)"
    r"|让我(?:先|来先?)"
    r"|接下来我(?:先|会|去)?"
    r"|先(?:帮|为)?(?:你|您)?"
    r"|正在)"
    + r"(?:去|来|帮(?:你|您)|为(?:你|您))?"
    + _ZH_ACTION_VERBS
    + r"(?![^，,。；;：:！!？?\s]?[了过的])"  # 检查了 / 看过 / 运行的: done, or describing, not about to act
    r")"
    r")",
    re.I,
)
# "Checking the logs…" announces work, but "Checking the logs, the crash comes from…" reports it: a gerund lead counts
# only with an open ending or a "now" in a single sentence.
_PREAMBLE_GERUND = re.compile(
    "^"
    + _PREAMBLE_LEAD
    + r"(?:checking|looking|searching|fetching|verifying|inspecting|reading|running|investigating|working\s+on)\b",
    re.I,
)
_PREAMBLE_NOW = re.compile(r"(?i)\bnow\b")
_PREAMBLE_DEFER = re.compile(  # deferred or declined work is not a stall: "I'll test it on Linux next time"
    r"(?i:\b(?:next\s+time|later|if\s+you\s+(?:want|like|need|prefer)|whenever|follow-?up|once\s+this\s+(?:lands|is\s+merged)|"
    r"unnecessary|not\s+needed|no\s+need)\b)"
    r"|下次|以后|回头|之后再|如果你需要|需要的话|不需要|没必要"
)
_PREAMBLE_ASKS_USER = re.compile(
    r"[?？]"
    r"|(?i:\b(?:please\s+(?:confirm|specify|provide|share|tell|let\s+me\s+know|run)|let\s+me\s+know|"
    r"which\s+would\s+you|tell\s+me|cannot\s+access|no\s+network)\b)"
    r"|顺手告诉我|请告诉我|请确认|请先|请运行|你可以|需要你|/sandbox\b|/connect\b|/permission\b"
)
_STRUCTURED_BLOCK = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)]|#|\|)\s")
_PREAMBLE_FINISHED = re.compile(
    r"(?i:\b(?:(?<!already\s)done|finished|completed|verified|confirmed|no\s+changes|nothing\s+(?:changed|written|modified)|"
    r"all\s+(?:good|set|done|passed))\b)"
    r"|没有[。，,！!]|已经(?:完成|修好|核对|确认|处理|清理)|完毕|完成了|做好了|改好了|结论[：:]|结果[：:]|没有修改|没有改动"
)
_PREAMBLE_ALREADY = re.compile(r"(?i:\balready\s+(?:done|fixed|clean)\b)")
_PREAMBLE_COND = re.compile(r"(?i:\b(?:if|whether)\b|是否|是不是)")
_PREAMBLE_OPEN_END = re.compile(r"(?:[:：…]|\.\.\.)\s*$")
_PREAMBLE_SENT_SPLIT = re.compile(r"(?:[.!。！]\s+|[。！])")
_FALSE_TOOL_REFUSAL = re.compile(  # the model saying its own tools are off
    r"(?i:\b(?:I|we)\s+(?:don't|do\s+not|cannot|can't|can\s+not)\s+(?:have\s+access\s+to|access|use|run)\s+"
    r"(?:any\s+)?(?:tools|bash|(?:a\s+|the\s+)?shell|(?:a\s+|the\s+)?terminal|code\s+execution)\b"
    r"|\b(?:I|we)\s+have\s+no\s+(?:access\s+to\s+)?(?:tools|shell|terminal|code\s+execution)\b"
    r"|\bmy\s+tools\s+(?:are|have\s+been)\s+(?:disabled|turned\s+off|off|unavailable)\b"
    r"|\btools\s+(?:are|have\s+been)\s+(?:disabled|turned\s+off|off|unavailable)\s+(?:in|for)\s+this\s+"
    r"(?:session|conversation|chat|environment)\b"
    r"|\bno\s+tools\s+(?:are\s+)?(?:available|enabled)\s+(?:to\s+me|in\s+this\s+(?:session|conversation|chat|environment))\b)"
    r"|我(?:的|这边|这里)?(?:所有)?工具(?:都|已|已经)?(?:被)?(?:关掉|关闭|禁用|停用|不可用|未启用)"
    r"|我(?:无法|不能|没法|没有办法)(?:使用|调用|访问|运行)(?:任何)?工具"
    r"|我(?:这边|这里)?没有(?:任何)?可用(?:的)?工具"
    r"|(?:当前|本次|这个|此)(?:会话|对话|环境)(?:里|中)?(?:的)?(?:所有)?工具(?:都|已|已经)?(?:被)?(?:关掉|关闭|禁用|停用|不可用)"
)
# A bare "no tools available" / "所有工具都关掉了" counts only when the reply speaks for itself and names no other
# program: an answer about an MCP server or another app's settings says the same words.
_TOOLS_OFF_BARE = re.compile(
    r"(?i:\b(?:all\s+)?tools\s+(?:are|have\s+been)\s+(?:disabled|turned\s+off|unavailable)\b"
    r"|\bno\s+tools\s+(?:are\s+)?(?:available|enabled)\b)"
    r"|所有工具(?:都|已|已经)?(?:被)?(?:关掉|关闭|禁用|停用|不可用)"
    r"|工具(?:都|已|已经)(?:被)?(?:关掉|关闭|禁用|停用|不可用)"
    r"|没有(?:任何)?可用(?:的)?工具"
)
_SPEAKS_FOR_ITSELF = re.compile(r"(?i:\b(?:I|I'm|I've|me|my)\b)|我")
_OTHER_PROGRAM = re.compile(
    r"(?i:\b(?:MCP|servers?|plugins?|extensions?|cursor|vs\s*code|IDE|API|accounts?|plan)\b)|服务器|插件|扩展|设置|你"
)
_URL_RE = re.compile(r"https?://\S", re.I)


def is_false_tool_refusal(text, *, policy=None, task=""):
    """Whether a code-free reply falsely claims its own tools are disabled (e.g. mistaking omitted JSON tool schemas).
    Only meaningful before anything ran: after code ran, the tools plainly work."""
    s = text.strip()
    if not s or len(s) > 600 or "```" in s:
        return False
    if not _FALSE_TOOL_REFUSAL.search(s) and not (
        _TOOLS_OFF_BARE.search(s) and _SPEAKS_FOR_ITSELF.search(s) and not _OTHER_PROGRAM.search(s)
    ):
        return False
    # If sandbox has no network and user only asked about a URL and model already mentions /sandbox net on, don't loop.
    if policy is not None and not getattr(policy, "network", True) and _URL_RE.search(task or "") and "/sandbox net on" in s:
        return False
    return True


def is_preamble(text, *, acted=False):
    """Whether a short code-free reply only announces work the model is about to do, instead of answering or asking."""
    s = text.strip()
    if not s or len(s) > 500 or "```" in s or s.count("\n") > 2:
        return False
    if _PREAMBLE_ASKS_USER.search(s) or _STRUCTURED_BLOCK.search(s):
        return False
    if (m_fin := _PREAMBLE_FINISHED.search(s)) and not _PREAMBLE_COND.search(s[: m_fin.start()]):
        return False
    if (m_al := _PREAMBLE_ALREADY.search(s)) and not _PREAMBLE_COND.search(s[: m_al.start()]):
        return False
    open_end = bool(_PREAMBLE_OPEN_END.search(s))
    if acted and not open_end:  # after acting, a reply that doesn't trail off into more work is the answer
        return False
    if _PREAMBLE_DEFER.search(s):
        return False
    if _PREAMBLE_START.search(s):
        return True
    parts = [p.strip() for p in _PREAMBLE_SENT_SPLIT.split(s) if p.strip()]
    if _PREAMBLE_GERUND.search(s) and (open_end or (len(parts) == 1 and _PREAMBLE_NOW.search(s))):
        return True
    # Also catch short 2-sentence preambles like "Found the bug in foo.py. I'll fix it now."
    if len(s) <= 260 and not acted and len(parts) == 2 and _PREAMBLE_START.search(parts[-1]):
        return True
    return False


DONE = re.compile(r"(?i)^[\s]*(?:yes[,.!]?\s*)?(?:it(?:'s| is)\s+)?done[.!\s]*$")  # short confirmation-only reply to CHECK_DONE
DROPPED = "(Only your first ```python block ran; the rest of that reply was dropped. Write one block per reply and wait for its output.)"


def extract(text):
    """The code of every ```python block in text, read as the agent reads a reply."""
    return "\n\n".join(b.raw.strip("\n") for b in python_blocks(text)).strip()


_ATTACHED = "\n\n<attached_files>\n"


def _without_attachments(text):
    """A prompt without the <attached_files> block its @mentions were expanded into (see cli.expand_at_mentions_full)."""
    at = text.find(_ATTACHED)
    return text[:at].rstrip() if at >= 0 and text.rstrip().endswith("</attached_files>") else text


def _image_blocks(content):
    return [b for b in content if isinstance(b, dict) and b.get("type") == "image"] if isinstance(content, list) else []


def make_swarm(spec, home, flags=lambda: [], env=dict):
    """A swarm(tasks) host tool. spec(), home(), flags() and env() give the model, home, extra CLI flags and extra
    environment (the key and endpoint) of the sub-agents."""
    import threading

    active_cancels: set[threading.Event] = set()
    active_lock = threading.Lock()

    def _cancel_all():
        with active_lock:
            evs = list(active_cancels)
        for ev in evs:
            ev.set()

    def swarm(tasks, timeout=900):
        """Run each task string in its own waza sub-agent, all in parallel; return their answers in order. Each sub-agent starts with an empty namespace and sees only its own task."""
        if os.environ.get("WAZA_SWARM"):
            raise RuntimeError("swarm can't run inside a swarm sub-agent")
        if isinstance(tasks, str) or not tasks:
            raise ValueError("swarm takes a non-empty list of task strings")
        model = spec()
        if not model:
            raise RuntimeError("swarm needs a model given as provider/model")
        # `python -m waza` would put the working directory first on sys.path, and sandboxed code can write there: a
        # planted ./waza package would run on the host with the keys. So start through a bootstrap that drops it
        # first (PYTHONSAFEPATH does the same from 3.11 on; the bootstrap unsets it so the sub-agent's own commands,
        # such as `python script.py`, keep their usual sys.path).
        environ = dict(os.environ, **env(), WAZA_SWARM="1")
        unset = ""
        if "PYTHONSAFEPATH" not in environ:
            environ["PYTHONSAFEPATH"] = "1"
            unset = "os.environ.pop('PYTHONSAFEPATH', None); "
        boot = (
            f"import os, sys; {unset}cwd = os.getcwd(); "
            "sys.path[:] = [p for p in sys.path if p not in ('', '.', cwd)]; "
            "import runpy; runpy.run_module('waza', run_name='__main__', alter_sys=True)"
        )
        cmd = [sys.executable, "-c", boot, "-p", "-", "-y", "--no-learn", "--home", str(home()), "-m", model, *flags()]
        import signal

        running: list[subprocess.Popen[str]] = []
        run_lock = threading.Lock()
        cancelled = threading.Event()
        with active_lock:
            active_cancels.add(cancelled)

        def _kill_proc(p):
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
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (p.stdin, p.stdout, p.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        def one(task):
            if cancelled.is_set():
                return "[sub-agent cancelled]"
            from . import handoff

            # On macOS the keys go over an unlinked fd, not the child's starting environment (see handoff).
            child_env, fd = handoff.hand_over(environ)
            try:
                p = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=child_env,
                    start_new_session=(os.name != "nt"),
                    pass_fds=() if fd is None else (fd,),
                )
            finally:
                if fd is not None:
                    os.close(fd)
            with run_lock:
                if cancelled.is_set():
                    _kill_proc(p)
                    return "[sub-agent cancelled]"
                running.append(p)
            try:
                out, err = p.communicate(str(task), timeout=timeout)  # the task goes on stdin, out of sight of ps
            except subprocess.TimeoutExpired:
                _kill_proc(p)
                return f"[sub-agent timed out after {timeout}s]"
            if cancelled.is_set():
                return "[sub-agent cancelled]"
            if p.returncode != 0:
                return f"[sub-agent failed: {err.strip()[-500:]}]"
            return out.strip()

        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futs

        pool = ThreadPoolExecutor(max_workers=min(8, len(tasks)))
        try:
            futs = [pool.submit(one, t) for t in tasks]
            pending = set(futs)
            while pending:
                if cancelled.is_set():
                    raise KeyboardInterrupt
                _, pending = wait_futs(pending, timeout=0.15, return_when=FIRST_COMPLETED)
            return [f.result() for f in futs]
        finally:  # on Ctrl-C or the block's time limit, stop the sub-agents instead of waiting for them
            cancelled.set()
            with active_lock:
                active_cancels.discard(cancelled)
            with run_lock:
                procs = list(running)
            for p in procs:
                if p.poll() is None:
                    _kill_proc(p)
            pool.shutdown(wait=False, cancel_futures=True)

    swarm_fn: Any = swarm
    swarm_fn._cancel_all = _cancel_all
    return swarm_fn


def project_instructions(start=None, limit=20_000):
    """Global (~/.config/waza/{WAZA,AGENTS}.md) plus per-directory instructions from git root down to start.

    In each repo directory, local override files (`WAZA.override.md`, `AGENTS.override.md`) take precedence
    over shared files (`WAZA.md`, `AGENTS.md`, `CLAUDE.md`), matching Codex CLI's instruction hierarchy.
    """
    from .sandbox import credential_paths

    here = Path(start or Path.cwd()).resolve()
    dirs = [here, *here.parents]
    root = next((d for d in dirs if (d / ".git").exists()), None)
    boundary = root or here
    cred_roots = credential_paths()
    found = []

    # 1) Optional global personal instructions (~/.config/waza/WAZA.md or AGENTS.md, never following symlinks).
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    xdg_p = Path(xdg).expanduser() if xdg else None
    global_base = xdg_p if (xdg_p is not None and xdg_p.is_absolute()) else (Path.home() / ".config")
    global_cfg = global_base / "waza"
    global_doc = ""
    try:
        if global_cfg.is_dir() and not global_cfg.is_symlink():
            global_real = global_cfg.resolve()
            for gname in ("WAZA.md", "AGENTS.md"):
                gcand = global_cfg / gname
                if gcand.is_symlink() or not gcand.is_file():
                    continue
                gresolved = gcand.resolve()
                if gresolved.parent == global_real:
                    body = gcand.read_text(encoding="utf-8", errors="replace").strip()
                    if body:
                        global_doc = f"{gcand}:\n{body}"
                        break
    except OSError:
        pass

    # 2) Project instructions from git root down to start (override files win per directory).
    for d in reversed(dirs[: dirs.index(root) + 1] if root else [here]):
        for name in ("WAZA.override.md", "AGENTS.override.md", "WAZA.md", "AGENTS.md", "CLAUDE.md"):
            cand = d / name
            if cand.is_symlink() or not cand.is_file():
                continue
            try:
                resolved = cand.resolve()
                if not resolved.is_relative_to(boundary) or any(resolved.is_relative_to(cp) for cp in cred_roots):
                    continue
                body = cand.read_text(encoding="utf-8", errors="replace").strip()
                if body:
                    found.append(f"{cand}:\n{body}")
                    break
                if name.endswith(".override.md"):
                    break
            except OSError:
                continue
    proj_text = "\n\n".join(found)
    if global_doc:
        combined = f"{global_doc}\n\n{proj_text}" if proj_text else global_doc
        if len(combined) <= limit:
            return combined
        if not proj_text or len(global_doc) >= limit:
            return global_doc[:limit]
        rem = max(0, limit - len(global_doc) - 2)
        return f"{global_doc}\n\n[the start of project instructions was cut to keep {limit} characters]\n" + proj_text[-rem:]
    return proj_text if len(proj_text) <= limit else f"[the start was cut to keep {limit} characters]\n" + proj_text[-limit:]


_DESTRUCTIVE_SH_RE = re.compile(
    r"(?im)(?:^|[;&|\n])\s*(?:"
    r"rm\s+-[a-zA-Z]*[rf][a-zA-Z]*\b|"
    r"git\s+(?:reset\s+--hard|push\s+(?:[^\n]*\s)?(?:-f|--force|--force-with-lease)\b|clean\s+-[a-zA-Z]*f)|"
    r"sudo\b|dd\s+if=|mkfs\b|chmod\s+-R\b|chown\s+-R\b"
    r")|\b(?:drop\s+table|truncate\s+table)\b|\|\s*(?:ba)?sh\b"
)
_NETWORK_SH_RE = re.compile(
    r"(?im)(?:^|[;&|\n])\s*(?:curl|wget|ssh|scp|rsync|nc|ncat|git\s+(?:push|pull|fetch|clone)|pip\s+install|uv\s+pip\s+install|npm\s+(?:install|i|publish)|brew\s+install)\b"
)


def classify_code_risk(code: str) -> dict[str, Any]:
    """Static AST + shell risk/intent classifier for approval bars (fast, <0.2ms, zero execution)."""
    import ast

    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return {"level": "medium", "tags": ["python"], "summary": ""}

    tags: list[str] = []
    details: list[str] = []
    level = "low"

    def _bump(new_level: str):
        nonlocal level
        order = {"low": 0, "medium": 1, "high": 2}
        if order[new_level] > order[level]:
            level = new_level

    def _tag(t: str):
        if t not in tags:
            tags.append(t)

    def _str_arg(node: ast.Call, idx: int = 0, kw: str | None = None) -> str:
        val = None
        if len(node.args) > idx:
            val = node.args[idx]
        elif kw:
            for k in node.keywords:
                if k.arg == kw:
                    val = k.value
                    break
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            return val.value
        return ""

    def _cmd_arg(node: ast.Call, idx: int = 0, kw: str | None = None) -> str:
        val = None
        if len(node.args) > idx:
            val = node.args[idx]
        elif kw:
            for k in node.keywords:
                if k.arg == kw:
                    val = k.value
                    break
        if isinstance(val, ast.Constant) and isinstance(val.value, str):
            return val.value
        if isinstance(val, ast.JoinedStr):
            parts = [p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "{}" for p in val.values]
            return "".join(parts)
        if isinstance(val, (ast.List, ast.Tuple)):
            items: list[str] = []
            for elt in val.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    items.append(elt.value)
                elif isinstance(elt, ast.JoinedStr):
                    items.append("".join(p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else "{}" for p in elt.values))
            return " ".join(items)
        return ""

    os_mods = {"os"}
    shutil_mods = {"shutil"}
    subproc_mods = {"subprocess"}
    subproc_funcs: set[str] = set()
    shutil_write_funcs: set[str] = set()
    destructive_funcs: set[str] = set()
    os_write_funcs: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                alias = a.asname or top
                if top in ("urllib", "requests", "httpx", "http", "socket", "aiohttp"):
                    _tag("network")
                    _bump("medium")
                if top == "os":
                    os_mods.add(alias)
                elif top == "shutil":
                    shutil_mods.add(alias)
                elif top == "subprocess":
                    subproc_mods.add(alias)
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in ("urllib", "requests", "httpx", "http", "socket", "aiohttp"):
                _tag("network")
                _bump("medium")
            for a in node.names:
                orig = a.name
                alias = a.asname or orig
                if top == "subprocess" and orig in ("run", "Popen", "call", "check_call", "check_output"):
                    subproc_funcs.add(alias)
                elif top == "shutil":
                    if orig == "rmtree":
                        destructive_funcs.add(alias)
                    elif orig in ("copy", "copy2", "copyfile", "copytree", "move"):
                        shutil_write_funcs.add(alias)
                elif top == "os":
                    if orig in ("remove", "unlink", "rmdir", "removedirs"):
                        destructive_funcs.add(alias)
                    elif orig in ("system", "popen"):
                        subproc_funcs.add(alias)
                    elif orig in ("rename", "replace", "mkdir", "makedirs", "symlink", "link", "truncate", "open"):
                        os_write_funcs.add(alias)

    edited_paths: list[str] = []
    shell_cmds: list[str] = []
    read_paths: list[str] = []
    mcp_calls: list[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
        owner = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        is_attr = isinstance(fn, ast.Attribute)

        if name in ("edit", "edit_many"):
            _tag("edits files")
            _bump("medium")
            p = _str_arg(node, 0, "path")
            if p and p not in edited_paths:
                edited_paths.append(p)
        elif name in ("write_text", "write_bytes", "mkdir", "makedirs", "rename", "symlink", "symlink_to", "hardlink_to", "truncate", "copy2", "copyfile", "copytree", "move"):
            _tag("edits files")
            _bump("medium")
        elif name == "replace":
            if is_attr and owner not in os_mods and owner != "Path" and len(node.args) >= 2:
                continue  # str.replace(old, new[, count])
            _tag("edits files")
            _bump("medium")
        elif name == "copy":
            if (is_attr and owner in shutil_mods) or (not is_attr and name in shutil_write_funcs):
                _tag("edits files")
                _bump("medium")
        elif not is_attr and name in os_write_funcs:
            _tag("edits files")
            _bump("medium")
        elif name == "open":
            if is_attr and owner in os_mods:
                _tag("edits files")
                _bump("medium")
            else:
                mode = _str_arg(node, 0, "mode") if is_attr else _str_arg(node, 1, "mode")
                if any(c in mode for c in ("w", "a", "x", "+")):
                    _tag("edits files")
                    _bump("medium")
                    p = "" if is_attr else _str_arg(node, 0, "file")
                    if p and p not in edited_paths:
                        edited_paths.append(p)
        elif name in ("rmtree", "unlink", "rmdir", "removedirs") or (not is_attr and name in destructive_funcs):
            _tag("destructive")
            _bump("high")
        elif name == "remove":
            if is_attr and owner not in os_mods:
                continue  # list.remove() / set.remove()
            _tag("destructive")
            _bump("high")
        elif name in ("exec", "eval", "__import__"):
            _tag("dynamic exec")
            _bump("medium")
        elif (
            name in ("sh", "system", "popen")
            or (is_attr and owner in subproc_mods and name in ("run", "Popen", "call", "check_call", "check_output"))
            or (not is_attr and name in subproc_funcs)
        ):
            _tag("runs shell")
            _bump("medium")
            cmd = _cmd_arg(node, 0, "cmd") or _cmd_arg(node, 0, "args")
            if cmd:
                one_line = " ".join(cmd.split())
                if one_line not in shell_cmds:
                    shell_cmds.append(one_line)
                if _DESTRUCTIVE_SH_RE.search(cmd):
                    _tag("destructive")
                    _bump("high")
                if _NETWORK_SH_RE.search(cmd):
                    _tag("network")
        elif name == "mcp_call":
            _tag("mcp")
            _bump("medium")
            srv = _str_arg(node, 0, "server")
            tool = _str_arg(node, 1, "tool")
            if srv or tool:
                mcp_calls.append(f"{srv}.{tool}".strip("."))
        elif name == "swarm":
            _tag("sub-agents")
            _bump("medium")
        elif name == "llm":
            _tag("sub-llm")
            _bump("medium")
        elif name == "remember":
            _tag("writes memory")
            _bump("medium")
        elif name == "make_tool":
            _tag("saves tool")
            _bump("medium")
        elif name in ("read", "grep", "find_files"):
            p = _str_arg(node, 0, "path")
            if p and p not in read_paths:
                read_paths.append(p)

    if not tags:
        tags = ["read-only"]

    if edited_paths:
        shown = ", ".join(edited_paths[:2]) + (f" +{len(edited_paths) - 2}" if len(edited_paths) > 2 else "")
        details.append(f"edits {shown}")
    if shell_cmds:
        c0 = shell_cmds[0][:36] + ("…" if len(shell_cmds[0]) > 36 else "")
        extra = f" +{len(shell_cmds) - 1}" if len(shell_cmds) > 1 else ""
        details.append(f'sh("{c0}"){extra}')
    if mcp_calls:
        details.append(f"mcp {mcp_calls[0]}")
    if not details and read_paths and level == "low":
        details.append(f"reads {read_paths[0][:40]}")
    summary = " · ".join(details) if details else " · ".join(tags)
    if len(summary) > 72:
        summary = summary[:71] + "…"
    return {"level": level, "tags": tags, "summary": summary}


PRIVATE = (
    "# personal to each user, kept out of git by waza\n"
    "history\nlog.jsonl\nsessions/\nmemory.json\nmemory.lock\nworktrees/\ntools/index.json\ntools/.index.lock\ntools/history.jsonl\ntools/.history/\ntools/retired/\n.import/\n"
)


_LLM_SYSTEM = (
    "Answer the task concisely and directly using ONLY the provided context and your knowledge. "
    "Do not wrap plain-text answers in code blocks unless asked."
)
_LLM_JSON_SYSTEM = (
    "Answer the task using ONLY valid JSON (object, array, string, number, boolean, or null) with no surrounding prose or markdown fences."
)


def _parse_json_reply(raw: str) -> Any:
    """Parse JSON from a model reply, stripping an optional outer ```json ... ``` fence."""
    s = (raw or "").strip()
    if s.startswith("```"):
        nl = s.find("\n")
        if nl != -1:
            body = s[nl + 1 :]
            end = body.rfind("```")
            if end != -1:
                s = body[:end].strip()
    return json.loads(s)


def keep_private(home):
    """In a project's .waza/, keep personal files (history, log, memory, worktrees, use counts) out of git."""
    gi = home / ".gitignore"
    if not (home.name == ".waza" and home != Path.home() / ".waza" and home.is_dir() and not home.is_symlink() and not gi.is_symlink()):
        return
    try:
        if not gi.exists():
            gi.write_text(PRIVATE, encoding="utf-8")
            return
        existing = gi.read_text(encoding="utf-8", errors="replace")
        have = {ln.strip() for ln in existing.splitlines() if ln.strip()}
        missing = [ln for ln in PRIVATE.splitlines() if ln and not ln.startswith("#") and ln not in have]
        if missing:
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            gi.write_text(existing + sep + "\n".join(missing) + "\n", encoding="utf-8")
    except OSError:
        pass


def open_session(home, tools, timeout, policy, python=None, defer_worker=False):
    """A Session in this process, or, given a sandbox policy, one whose namespace lives in a local OS sandboxed
    worker or a remote E2B/Daytona cloud sandbox."""
    if policy is None:
        return Session(home, tools, timeout)
    if getattr(policy, "is_remote", False):
        from .cloud_sandbox import CloudSession

        return CloudSession(home, tools, timeout, policy, defer_start=defer_worker)
    from .worker import WorkerSession

    return WorkerSession(home, tools, timeout, policy, python, defer_start=defer_worker)


def project_python(start=None):
    """The project's own Python 3.10+: an activated virtualenv, else .venv in the working directory or at the git
    root; None when there is neither. Nothing is run to find out: code in the sandbox may write .venv, and running
    what it wrote here, outside the sandbox, would let it out. The version comes from pyvenv.cfg."""
    here = Path(start or Path.cwd()).resolve()
    envs = [Path(os.environ["VIRTUAL_ENV"])] if os.environ.get("VIRTUAL_ENV") else []
    envs.append(here / ".venv")
    root = next((d for d in [here, *here.parents] if (d / ".git").exists()), None)
    if root:
        envs.append(root / ".venv")
    for env in envs:
        python = env / "bin" / "python"
        if not python.exists() or Path(sys.prefix).resolve() == env.resolve():
            continue  # missing, or waza's own environment
        try:
            cfg = (env / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeDecodeError):
            continue
        m = re.search(r"^\s*version(?:_info)?\s*=\s*(\d+)\.(\d+)", cfg, re.M)
        if m and (int(m.group(1)), int(m.group(2))) >= (3, 10):
            return str(python)
    return None


@dataclass
class Result:
    answer: object
    completed: bool
    turns: int
    actions: int
    lines: int = 0  # non-blank lines of code run
    task: str = ""
    made: list = field(default_factory=list)
    used: list = field(default_factory=list)
    retired: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    ttft: float | None = None
    tok_s: float | None = None
    exec_s: float = 0.0
    early_cuts: int = 0
    spec_saved_s: float = 0.0


@dataclass
class Goal:
    """A goal pursued over several rounds. evidence: what the check that met it showed; left: what the last one found."""

    text: str
    met: bool = False
    rounds: int = 0
    evidence: str = ""
    left: str = ""
    results: list = field(default_factory=list)


class _StreamFilter:
    """Routes live model deltas to prose `stream` events while folding ```python blocks into `stream_code` progress."""

    _TOOL_PREFIX = "<tool_call"
    # The opening line the fence watcher (models._PythonFenceWatcher) takes for python: 3+ backticks, python or py.
    _PY_OPEN = re.compile(r"[ \t]*`{3,}[ \t]*(?:python|py)[ \t]*\r?\n", re.I)

    def __init__(self, emit):
        self._emit = emit
        self._hold = ""
        self._at_line_start = True
        self._started = False
        self._in_code = False
        self._other_fence_len = 0
        self._after_fence_header = False
        self._code_lines = 0
        self._thinking_chars = 0
        self._streamed = False

    def reset(self):
        self._hold = ""
        self._at_line_start = True
        self._started = False
        self._in_code = False
        self._other_fence_len = 0
        self._after_fence_header = False
        self._code_lines = 0
        self._thinking_chars = 0
        if self._streamed:
            self._streamed = False
            self._emit("stream_reset", None)

    def thinking(self, nchars):
        if nchars and not self._started and not self._in_code:
            self._thinking_chars += int(nchars)
            self._emit("stream_thinking", {"chars": self._thinking_chars})

    def _emit_prose(self, text):
        if not text:
            return
        if not self._started:
            text = text.lstrip("\n")
            if not text:
                return
            self._started = True
        self._streamed = True
        self._emit("stream", text)

    def _maybe_fence_prefix(self, s):
        low = s.lstrip(" \t").lower()
        if not low or self._TOOL_PREFIX.startswith(low):
            return True
        ticks = len(low) - len(low.lstrip("`"))
        if ticks == len(low):
            return True
        if ticks < 3:
            return False
        rest = low[ticks:].lstrip(" \t")
        tag = rest.rstrip(" \t\r")
        if tag != rest and tag not in ("py", "python"):
            return False
        return "python".startswith(tag)

    def _is_code_open(self, s):
        return bool(self._PY_OPEN.fullmatch(s)) or s.lstrip(" \t").lower().startswith("<tool_call")

    def __call__(self, delta):
        if delta is None:
            self.reset()
            return
        if not delta:
            return
        if self._in_code:
            added = delta.count("\n")
            if added and self._after_fence_header:
                self._after_fence_header = False
                added -= 1
            if added > 0:
                self._code_lines += added
                self._emit("stream_code", {"lines": self._code_lines})
            return
        # Fast path: mid-line prose with no newline (~90%+ of LLM tokens) emits in O(1) without per-char looping.
        if not self._hold and not self._at_line_start and "\n" not in delta:
            self._emit_prose(delta)
            return
        out: list[str] = []
        pos = 0
        n = len(delta)
        while pos < n:
            if self._in_code:
                rest = delta[pos:]
                added = rest.count("\n")
                if added and self._after_fence_header:
                    self._after_fence_header = False
                    added -= 1
                if added > 0:
                    self._code_lines += added
                    self._emit("stream_code", {"lines": self._code_lines})
                break
            if not self._hold and not self._at_line_start:
                nl = delta.find("\n", pos)
                if nl == -1:
                    out.append(delta[pos:])
                    break
                out.append(delta[pos : nl + 1])
                self._at_line_start = True
                pos = nl + 1
                continue
            ch = delta[pos]
            pos += 1
            if not self._hold and ch not in " \t`<\n":
                # First char of a line cannot start a code fence or <tool_call; emit the whole line in C speed.
                nl = delta.find("\n", pos)
                if nl == -1:
                    out.append(delta[pos - 1 :])
                    self._at_line_start = False
                    break
                out.append(delta[pos - 1 : nl + 1])
                self._at_line_start = True
                pos = nl + 1
                continue
            self._hold += ch
            if self._other_fence_len:
                if ch != "\n":
                    low_h = self._hold.lstrip(" \t")
                    if not low_h or low_h == "`" * len(low_h) or (len(low_h) >= self._other_fence_len and low_h.startswith("`" * self._other_fence_len) and not low_h.lstrip("`").strip()):
                        continue
                else:
                    stripped_h = self._hold.lstrip(" \t")
                    ticks = len(stripped_h) - len(stripped_h.lstrip("`"))
                    if ticks >= self._other_fence_len and not stripped_h[ticks:].strip():
                        self._other_fence_len = 0
                out.append(self._hold)
                self._at_line_start = self._hold.endswith("\n")
                self._hold = ""
                continue
            if self._is_code_open(self._hold):
                if out:
                    self._emit_prose(out[0] if len(out) == 1 else "".join(out))
                    out.clear()
                opened_with_nl = self._hold.endswith("\n")
                self._hold = ""
                self._in_code = True
                self._after_fence_header = not opened_with_nl
                self._code_lines = 1
                self._streamed = True
                self._emit("stream_code", {"lines": 1})
                continue
            if ch != "\n" and self._maybe_fence_prefix(self._hold):
                continue
            if ch != "\n":
                # Also hold non-python fence opening lines (e.g. ````markdown\n) until newline so we track _other_fence_len.
                stripped_h = self._hold.lstrip(" \t")
                ticks = len(stripped_h) - len(stripped_h.lstrip("`"))
                if ticks >= 3:
                    continue
            else:
                stripped_h = self._hold.lstrip(" \t")
                ticks = len(stripped_h) - len(stripped_h.lstrip("`"))
                if ticks >= 3:
                    self._other_fence_len = ticks
            out.append(self._hold)
            self._at_line_start = self._hold.endswith("\n")
            self._hold = ""
        if out:
            self._emit_prose(out[0] if len(out) == 1 else "".join(out))

    def finish(self):
        if self._hold and not self._in_code:
            self._emit_prose(self._hold)
            self._hold = ""
        if self._streamed:
            self._streamed = False
            self._emit("stream_end", None)


@dataclass
class _LlmBudget:
    """Isolated per-task budget & cancellation state for host-proxied llm() sub-inferences."""

    usage: dict[str, int] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    calls: int = 0
    tokens: int = 0
    reserved_tokens: int = 0
    cancelled: bool = False


class Agent:
    def __init__(
        self,
        model=None,
        tools=None,
        home=None,
        learn=True,
        max_turns=100,
        timeout=600,
        confirm=None,
        on_event=None,
        context=None,
        compact=True,
        sandbox=None,
        instructions="",
        check_done=False,
        python=None,
        defer_worker=False,
        ephemeral=False,
    ):
        from . import models

        self.model = models.resolve(model)
        home = find_home(home)
        keep_private(home)
        if sandbox is True:
            from .sandbox import Policy

            sandbox = Policy.default(home)
        self.policy = sandbox or None  # a sandbox.Policy, or None to run code in this process
        from .mcp_client import McpHub

        self._mcp_hub = McpHub(home)
        from . import memory as _memory

        self._llm_budget_lock = threading.Lock()
        self._llm_budget = _LlmBudget()
        self._allow_progress = False

        if tools is None:  # the default host tools
            swarm = make_swarm(
                lambda: getattr(self.model, "spec", None),
                lambda: home,
                self._sub_flags,
                lambda: self.model.env() if hasattr(self.model, "env") else {},
            )

            def remember(note: str, scope: str = "project") -> str:
                """Persist a concise fact, convention, or preference across future waza sessions (scope: 'project' or 'global')."""
                # When sandboxed, keep in-code remember() scoped to the project so untrusted code cannot poison global ~/.config/waza.
                eff_scope = "global" if (scope == "global" and self.policy is None) else "project"
                entry, created = _memory.add(home, note, scope=eff_scope)
                prefix = "g" if entry["scope"] == "global" else "p"
                self._memory = _memory.format_for_prompt(home)
                return (
                    f"remembered [{prefix}{entry['id']}] ({entry['scope']}): {entry['text']}"
                    if created
                    else f"already remembered [{prefix}{entry['id']}]: {entry['text']}"
                )

            def recall(query: str = "") -> str:
                """Search saved cross-session memories."""
                eff_scope = "project" if self.policy is not None else None
                hits = _memory.search(home, query, scope=eff_scope)
                if not hits:
                    return "(no matching memories)"
                return "\n".join(f"[{'g' if h['scope'] == 'global' else 'p'}{h['id']}] {h['text']}" for h in hits)

            def mcp_tools(server: str = "") -> str:
                """List configured external MCP servers and their tools (optional server name filter)."""
                return self._mcp_hub.list_tools(server)

            def mcp_call(server: str, tool: str, args: dict[str, Any] | None = None, timeout: float = 60.0) -> str:
                """Call a tool on a configured external stdio MCP server and return its output."""
                return self._mcp_hub.call(server, tool, args or {}, timeout=timeout)

            def _cancel_llm() -> None:
                with self._llm_budget_lock:
                    b = self._llm_budget
                with b.lock:
                    b.cancelled = True

            def llm(prompt: str, context: Any = None, *, as_json: bool = False) -> Any:
                """Run a bounded stateless sub-inference over explicit context without polluting the main conversation (great with parallel(); as_json=True parses JSON)."""
                from .models import Anthropic as _AnthropicModel, OpenAI as _OpenAIModel, _anthropic_cache_control

                raw_prompt = str(prompt or "").strip()
                if not raw_prompt:
                    raise ValueError("llm() requires a non-empty prompt")
                max_prompt_chars = 120_000
                if len(raw_prompt) > max_prompt_chars:
                    raw_prompt = raw_prompt[:max_prompt_chars] + f"\n[prompt clipped at {max_prompt_chars} chars]"
                if context is None:
                    ctx_str = ""
                elif isinstance(context, str):
                    ctx_str = context
                else:
                    ctx_str = json.dumps(context, ensure_ascii=False, default=str)
                max_ctx_chars = 120_000
                if len(ctx_str) > max_ctx_chars:
                    ctx_str = ctx_str[:max_ctx_chars] + f"\n[context clipped at {max_ctx_chars} chars]"

                in_swarm = os.environ.get("WAZA_SWARM") == "1"
                try:
                    max_calls = int(os.environ.get("WAZA_LLM_MAX_CALLS") or (6 if in_swarm else 24))
                except ValueError:
                    max_calls = 6 if in_swarm else 24
                try:
                    max_tokens = int(os.environ.get("WAZA_LLM_MAX_TOKENS") or 250_000)
                except ValueError:
                    max_tokens = 250_000

                with self._llm_budget_lock:
                    budget_state = self._llm_budget

                def _reserve_call(est_tok: int) -> int:
                    with budget_state.lock:
                        if budget_state.cancelled:
                            raise KeyboardInterrupt("llm() cancelled")
                        if budget_state.calls >= max_calls:
                            raise RuntimeError(f"llm() call budget exhausted ({max_calls} calls this task; raise via WAZA_LLM_MAX_CALLS)")
                        if budget_state.tokens + budget_state.reserved_tokens >= max_tokens:
                            raise RuntimeError(
                                f"llm() token budget exhausted ({budget_state.tokens:,}/{max_tokens:,} tokens; raise via WAZA_LLM_MAX_TOKENS)"
                            )
                        budget_state.calls += 1
                        budget_state.reserved_tokens += max(0, est_tok)
                        return budget_state.calls

                def _release_reservation(est_tok: int) -> None:
                    with budget_state.lock:
                        budget_state.reserved_tokens = max(0, budget_state.reserved_tokens - max(0, est_tok))

                def _record_reply(reply_obj, est_tok: int) -> None:
                    u = getattr(reply_obj, "usage", None) or {}
                    billable = int(u.get("in") or 0) - int(u.get("cached") or 0) + int(u.get("out") or 0)
                    with budget_state.lock:
                        budget_state.reserved_tokens = max(0, budget_state.reserved_tokens - max(0, est_tok))
                        budget_state.tokens += max(0, billable)
                        self.perf["llm_calls"] = self.perf.get("llm_calls", 0) + 1
                        if not budget_state.cancelled and budget_state.usage is not None:
                            for k, v in u.items():
                                budget_state.usage[k] = budget_state.usage.get(k, 0) + int(v or 0)
                        elif not budget_state.cancelled:
                            for k, v in u.items():
                                self.total[k] = self.total.get(k, 0) + int(v or 0)
                    if u and not budget_state.cancelled:
                        self.emit("usage", dict(u))

                def _build_messages(task_text: str) -> list[dict[str, Any]]:
                    # Place context first so sibling sub-inferences over the same data share a cacheable prefix.
                    # Match the model's active cache TTL so 1h top-level cache_control never conflicts with a 5m block.
                    if ctx_str and isinstance(self.model, _AnthropicModel) and getattr(self.model, "_block_cache_ok", True):
                        cc = _anthropic_cache_control(getattr(self.model, "_cache_ttl_ok", True))
                        return [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": f"Context:\n{ctx_str}", "cache_control": cc},
                                    {"type": "text", "text": f"Task:\n{task_text}"},
                                ],
                            }
                        ]
                    body = f"Context:\n{ctx_str}\n\nTask:\n{task_text}" if ctx_str else task_text
                    return [{"role": "user", "content": body}]

                def _call_sub_model(system_text: str, msg_list: list[dict[str, Any]]):
                    try:
                        if isinstance(self.model, (_AnthropicModel, _OpenAIModel)):
                            return self.model(system_text, msg_list, stop_on_code=False)
                        return self.model(system_text, msg_list)
                    except KeyboardInterrupt:
                        raise
                    except Exception as err:
                        # Never let provider SDK exception objects (which carry request/auth headers) cross the worker pipe.
                        detail = str(err).splitlines()[0][:300] if str(err) else type(err).__name__
                        raise RuntimeError(f"llm() provider error ({type(err).__name__}): {detail}") from None

                est_tok = max(1, (len(ctx_str) + len(raw_prompt)) // 4)
                call_no = _reserve_call(est_tok)
                preview = " ".join(raw_prompt.split())[:52]
                if not budget_state.cancelled:
                    self.emit("working", ("Sub-LLM", f"#{call_no} · {preview}"))
                sys_prompt = _LLM_JSON_SYSTEM if as_json else _LLM_SYSTEM
                msgs = _build_messages(raw_prompt)
                try:
                    reply = _call_sub_model(sys_prompt, msgs)
                except BaseException:
                    _release_reservation(est_tok)
                    raise
                _record_reply(reply, est_tok)
                with budget_state.lock:
                    if budget_state.cancelled:
                        raise KeyboardInterrupt("llm() cancelled")
                out_text = (getattr(reply, "text", None) or "").strip()
                if not as_json:
                    return out_text
                try:
                    return _parse_json_reply(out_text)
                except ValueError as err:
                    # One bounded repair attempt if malformed JSON and budget remains.
                    rep_est = max(1, (len(out_text) + 200) // 4)
                    _reserve_call(rep_est)
                    repair_msgs = [
                        *msgs,
                        {"role": "assistant", "content": out_text or "(empty)"},
                        {"role": "user", "content": f"Your reply was not valid JSON ({err}). Output ONLY valid JSON."},
                    ]
                    try:
                        repaired = _call_sub_model(sys_prompt, repair_msgs)
                    except BaseException:
                        _release_reservation(rep_est)
                        raise
                    _record_reply(repaired, rep_est)
                    with budget_state.lock:
                        if budget_state.cancelled:
                            raise KeyboardInterrupt("llm() cancelled") from None
                    rep_text = (getattr(repaired, "text", None) or "").strip()
                    try:
                        return _parse_json_reply(rep_text)
                    except ValueError as err2:
                        raise ValueError(f"llm(as_json=True) received invalid JSON after repair ({err2}): {rep_text[:160]!r}") from None

            mcp_tools._cancel_all = self._mcp_hub.cancel_pending  # ty: ignore[missing-attribute]
            mcp_call._cancel_all = self._mcp_hub.cancel_pending  # ty: ignore[missing-attribute]
            llm._cancel_all = _cancel_llm  # ty: ignore[missing-attribute]

            tools = {
                **BUILTIN,
                "llm": llm,
                "swarm": swarm,
                "remember": remember,
                "recall": recall,
                "mcp_tools": mcp_tools,
                "mcp_call": mcp_call,
            }
        self.timeout, self.python = timeout, python
        self._instructions = instructions or ""
        self._memory = _memory.format_for_prompt(home)
        self._saved_policy = None
        self.active_skills: dict[str, Any] = {}
        self.pins: list[str] = []
        self.checkpoints: list[dict[str, Any]] = []
        self.active_plan: dict[str, str] | None = None
        self.last_task: str = ""
        self._last_task_recorded: bool = False
        self.last_failure: dict[str, Any] | None = None
        self._sig_cache: tuple[int, bool, bool] | None = None
        self._say_count = 0
        self._merged_user_turns: list[tuple[dict[str, Any], int, str]] = []
        self._raw_tasks: list[tuple[str, str]] = []  # (task as sent, as the user typed it) when they differ
        self.session = open_session(home, tools, timeout, self.policy, python, defer_worker=defer_worker)
        # When defer_worker is set and made tools exist on disk, avoid blocking startup on worker listing until first turn.
        if defer_worker and self.policy is not None and bool(self.session.made):
            self._system_dirty = True
            self.system = SYSTEM.format(tools="(loading…)", limits="", timeout=self.timeout, project="")
        else:
            self._system_dirty = False
            self.system = self._build_system()
        self.messages = []
        self.learn, self.max_turns = learn, max_turns
        self.defer_learn = False  # interactive CLI sets True so post-answer reflection never hijacks user input
        self.async_save = False  # interactive CLI sets True to write session files on a coalesced background thread
        self.ephemeral = bool(ephemeral)  # when True, skip writing session files and log.jsonl
        self._current_turn = 0
        self._steer_lock = threading.Lock()
        self._steers: list[str] = []
        self.pending_learn: str | None = None
        self.last_answer: str = ""
        self.check_done = check_done  # after acting, ask once whether a reply without code really ends the task
        self.confirm = confirm  # confirm(code) -> bool | str (feedback), asked before each block runs
        self.emit = on_event or (lambda kind, data: None)
        self.session.on_make = lambda name: self.emit("made", name)
        self.session.on_progress = self._emit_progress
        self.total = {"tasks": 0}  # usage summed over this agent's tasks
        self.perf: dict[str, Any] = {
            "calls": 0,
            "ttft_sum": 0.0,
            "ttft_count": 0,
            "gen_s": 0.0,
            "out_tok": 0,
            "exec_s": 0.0,
            "exec_count": 0,
            "early_cuts": 0,
            "spec_runs": 0,
            "spec_saved_s": 0.0,
            "llm_calls": 0,
        }
        self._ns_dirty = False
        self._cached_ns: tuple[str | None, str | None] = (None, None)
        self._cached_ns_sid: str | None = None
        self._save_lock = threading.Lock()
        self._save_pending: tuple[Path, str, dict[str, Any]] | None = None
        self._save_worker: threading.Thread | None = None
        self._save_idle = threading.Event()
        self._save_idle.set()
        self.context, self.auto_compact = context, compact
        self.budget = budget(self.model, context)  # tokens the conversation may use before it is compacted
        self.used = len(self.system) // 4  # tokens in the next request, as last measured
        self.compactions = 0
        self.blocks = []  # the code the current task ran
        self.tasks, self.task, self.last_said, self.outputs = [], "", "", []
        self.goal = None  # the Goal being pursued; it survives compaction
        self._goal_abort = False
        self.session_id: str | None = None
        self.session_title: str | None = None
        self._created_at: str | None = None

    @property
    def transcript(self):
        """Messages that left the conversation; `transcript` in the namespace."""
        return self.session.transcript

    def _ensure_system(self):
        if getattr(self, "_system_dirty", False):
            old_len = len(self.system)
            built = self._build_system()
            self.system = built
            if not self.messages:
                self.used = len(self.system) // 4
            else:
                self.used = max(len(self.system) // 4, self.used + (len(self.system) - old_len) // 4)

    def _build_system(self):
        limits = f"- {self.policy.describe()}\n" if self.policy else ""
        sections = []
        if self._instructions.strip():
            sections.append(f"\nProject instructions\n{self._instructions.strip()}\n")
        if getattr(self, "_memory", "").strip():
            sections.append(f"\nPersistent memory (saved across sessions)\n{self._memory.strip()}\n")
        mcp_hub = getattr(self, "_mcp_hub", None)
        if mcp_hub is not None and not getattr(self.policy, "is_remote", False):
            mcp_names = sorted(mcp_hub.configured())
            if mcp_names:
                sections.append(
                    f"\nConfigured external MCP servers: {', '.join(mcp_names)}\n"
                    "Inspect their tools with mcp_tools(server) and call them with mcp_call(server, tool, args).\n"
                )
        if self.active_skills:
            blocks = [f"### Skill: {sk.name}\n{sk.body()}" for sk in self.active_skills.values()]
            sections.append("\nActive skills\n" + "\n\n".join(blocks) + "\n")
        if self.pins:
            pin_lines = "\n".join(f"- {p}" for p in self.pins)
            sections.append(f"\nPinned session context (keep across compaction)\n{pin_lines}\n")
        out = SYSTEM.format(tools=self.session.tools_text(), limits=limits, timeout=self.timeout, project="".join(sections))
        self._system_dirty = False
        return out

    def _find_last_answer(self) -> str:
        for m in reversed(self.messages):
            if m.get("role") == "assistant":
                t = text_of(m.get("content", "")).strip()
                if t and t not in (GOAL_CLEARED_ACK, "Paused.") and not extract(t):
                    return t
        return ""

    def refresh_system(self, notice: str = ""):
        """Rebuild the system prompt before turn 1, or inject a cache-safe notice mid-session."""
        if not self.messages:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        elif notice:
            self._say(f"[waza: {notice}]")

    @property
    def speculative_exec_enabled(self) -> bool:
        auto_confirm = self.confirm is None or bool(getattr(getattr(self.confirm, "__self__", None), "always", False))
        return bool(
            auto_confirm
            and getattr(self.session, "thread_safe_run", False)
            and os.environ.get("WAZA_SPECULATIVE_EXEC", "1").strip().lower() not in ("0", "false", "no", "off")
        )

    def reload_memory(self, notice: str = ""):
        """Reload saved project & global memories into this agent without breaking prompt cache mid-session."""
        from . import memory as _mem_mod

        self._memory = _mem_mod.format_for_prompt(self.session.home)
        self.refresh_system(notice=notice)

    def pin(self, note: str):
        """Pin persistent context/rules that survive /compact, /resume, and /fork without busting prompt cache."""
        clean = str(note or "").strip()
        if not clean:
            return None
        self.pins.append(clean)
        if not self.messages:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        else:
            self._say(f"[waza: pinned context #{len(self.pins)}]\n{clean}")
        if self.session_id:
            self.save_session(include_namespace=False)
        return len(self.pins)

    def unpin(self, index=None):
        """Remove one pin by 1-based index, or clear all pins when index is None. Returns removed pins."""
        if index is None:
            removed = list(self.pins)
            self.pins.clear()
        elif isinstance(index, int) and 1 <= index <= len(self.pins):
            removed = [self.pins.pop(index - 1)]
        else:
            return []
        if not self.messages:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        elif removed:
            self._say("[waza: removed pinned context]")
        if self.session_id:
            self.save_session(include_namespace=False)
        return removed

    def checkpoint(self, name=None):
        """Create a named checkpoint of conversation, live namespace, pins, and (when in git) tracked file state."""
        from . import sessions

        idx = (self.checkpoints[-1]["index"] + 1) if self.checkpoints else 1
        label = " ".join(str(name or "").split())[:64] or f"cp-{idx}"
        namespace = None
        try:
            blob, _ = self.session.snapshot()
            if len(blob) <= sessions.MAX_NAMESPACE_BYTES:
                namespace = blob
        except Exception:
            namespace = None
        git_ref = None
        changed_files = 0
        from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

        git_env = clean_env()
        if git_dir_is_suspicious() is None:
            try:
                st = subprocess.run(
                    ["git", *SAFE_GIT_FLAGS, "status", "--porcelain"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=git_env,
                    timeout=2,
                )
                if st.returncode == 0:
                    changed_files = len([ln for ln in st.stdout.splitlines() if ln.strip()])
                    ref = subprocess.run(
                        ["git", *SAFE_GIT_FLAGS, "stash", "create"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=git_env,
                        timeout=3,
                    )
                    if ref.returncode == 0 and ref.stdout.strip():
                        git_ref = ref.stdout.strip()
                    else:
                        head = subprocess.run(
                            ["git", *SAFE_GIT_FLAGS, "rev-parse", "HEAD"],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=git_env,
                            timeout=2,
                        )
                        if head.returncode == 0 and head.stdout.strip():
                            git_ref = head.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        goal_data = (
            {
                "text": self.goal.text,
                "met": self.goal.met,
                "rounds": self.goal.rounds,
                "evidence": self.goal.evidence,
                "left": self.goal.left,
            }
            if self.goal is not None
            else None
        )
        cp = {
            "index": idx,
            "name": label,
            "created": time.strftime("%H:%M:%S"),
            "ts": time.time(),
            "messages": sessions.serialize_messages(self.messages),
            "tasks": list(self.tasks),
            "pins": list(self.pins),
            "goal": goal_data,
            "namespace": namespace,
            "transcript": list(self.transcript),
            "sandboxed": self.policy is not None,
            "git_ref": git_ref,
            "changed_files": changed_files,
        }
        self.checkpoints.append(cp)
        if len(self.checkpoints) > 24:
            self.checkpoints = self.checkpoints[-24:]
        self.save_session(include_namespace=True, force=True)
        return cp

    def rewind(self, query=None, restore_files=False):
        """Rewind conversation, pins, and namespace (and optionally git tracked files) to a saved checkpoint."""
        if not self.checkpoints:
            return None
        cp = None
        q = (str(query) if query is not None else "").strip()
        if not q or q.lower() == "last":
            cp = self.checkpoints[-1]
        elif q.lstrip("#").isdigit():
            n = int(q.lstrip("#"))
            cp = next((c for c in self.checkpoints if c["index"] == n), None)
            if cp is None and not q.startswith("#") and 1 <= n <= len(self.checkpoints):
                cp = self.checkpoints[n - 1]
        else:
            ql = q.lower()
            cp = next((c for c in reversed(self.checkpoints) if c["name"].lower() == ql), None)
            if cp is None:
                cp = next((c for c in reversed(self.checkpoints) if ql in c["name"].lower()), None)
        if cp is None:
            return None

        old = self.session
        new = open_session(old.home, old.host, self.timeout, self.policy, self.python)
        lost: list[str] = []
        blob = cp.get("namespace")
        try:
            if blob:
                if self.policy is None and cp.get("sandboxed", True):
                    lost = ["(sandbox snapshot skipped for host safety)"]
                else:
                    try:
                        lost = new.restore(blob)
                    except Exception:
                        lost = ["(namespace snapshot)"]
            saved_tr = cp.get("transcript")
            if saved_tr:
                new.archive(list(saved_tr))
        except BaseException:
            new.close()
            raise
        new.on_make = old.on_make
        new.on_progress = getattr(old, "on_progress", None)
        old.close()
        self.session = new
        # The same session, rewound: it keeps its identity, its checkpoints and what it has cost so far.
        self._reset_conversation(keep=("checkpoints", "session_id", "session_title", "_created_at", "total", "compactions"))
        self._ns_dirty = True
        self.messages = copy.deepcopy(cp["messages"])
        self.tasks = list(cp["tasks"])
        self.task = self.tasks[-1] if self.tasks else ""
        self.pins = list(cp.get("pins") or [])
        self.outputs = [
            (m, m["content"])
            for m in self.messages
            if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].startswith("Output:\n")
        ]
        self.last_answer = self._find_last_answer()
        for m in reversed(self.messages):
            if m.get("role") == "user":
                self.last_said = text_of(m.get("content", ""))
                break
        gd = cp.get("goal")
        self.goal = (
            Goal(gd["text"], gd.get("met", False), gd.get("rounds", 0), gd.get("evidence", ""), gd.get("left", ""))
            if isinstance(gd, dict)
            else None
        )
        self.system = self._build_system()
        self.used = (len(self.system) + sum(len(text_of(m.get("content", ""))) for m in self.messages)) // 4
        files_restored = False
        if restore_files and cp.get("git_ref"):
            from .sandbox import SAFE_GIT_FLAGS, clean_env, git_dir_is_suspicious

            if git_dir_is_suspicious() is None:
                git_env = clean_env()
                try:
                    p = subprocess.run(
                        ["git", *SAFE_GIT_FLAGS, "restore", f"--source={cp['git_ref']}", "--worktree", "--", "."],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=git_env,
                        timeout=5,
                    )
                    if p.returncode != 0:
                        p = subprocess.run(
                            ["git", *SAFE_GIT_FLAGS, "checkout", cp["git_ref"], "--", "."],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            env=git_env,
                            timeout=5,
                        )
                    files_restored = p.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    files_restored = False
        self.save_session(include_namespace=True)
        return {
            "index": cp["index"],
            "name": cp["name"],
            "messages": len(self.messages),
            "lost": lost,
            "files_restored": files_restored,
            "has_git_ref": bool(cp.get("git_ref")),
        }

    def activate_skill(self, skill):
        """Activate a SKILL.md skill without busting prompt cache mid-conversation."""
        self.active_skills[skill.name] = skill
        if not self.messages:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        else:
            body = skill.body()
            self._say(f"[waza: activated skill '{skill.name}' ({skill.path})]\n{body}")
        return skill

    def deactivate_skill(self, name=None):
        """Deactivate one skill by name, or all active skills when name is None. Returns removed names."""
        if name is None:
            removed = list(self.active_skills)
            self.active_skills.clear()
        else:
            key = next((k for k in self.active_skills if k.lower() == name.lower()), None)
            if key is None:
                return []
            self.active_skills.pop(key)
            removed = [key]
        if not self.messages:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        elif removed:
            self._say(f"[waza: deactivated skill(s): {', '.join(removed)}]")
        return removed

    def import_conversation(self, parsed):
        """Load an imported Claude Code or Codex CLI session into this agent and save as a native waza session."""
        from . import sessions

        if self.messages:
            self.save_session()
        self._archive()
        self._reset_conversation()
        self.messages = list(parsed["messages"])
        self.tasks = list(parsed.get("tasks") or [])
        self.task = self.tasks[-1] if self.tasks else ""
        for m in reversed(self.messages):
            if m.get("role") == "user":
                self.last_said = text_of(m.get("content", ""))
                break
        self.last_answer = self._find_last_answer()
        self.session_id = sessions.new_id()
        self.session_title = parsed.get("title") or None
        self._created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.system = self._build_system()
        self.used = (len(self.system) + sum(len(text_of(m.get("content", ""))) for m in self.messages)) // 4
        if hasattr(self.model, "new_session"):
            try:
                self.model.new_session(self.session_id)
            except TypeError:
                self.model.new_session()
        self.save_session(include_namespace=False)
        return {
            "id": self.session_id,
            "source": parsed["source"],
            "source_id": parsed["id"],
            "title": parsed["title"],
            "tasks": len(self.tasks),
            "messages": len(self.messages),
            "used": self.used,
            "preview": sessions.preview_messages(self.messages),
        }

    def _sub_flags(self):
        flags = self.policy.flags() if self.policy else ["--no-sandbox"]
        if self.python:
            flags += ["--python", str(self.python)]
        if self.timeout and self.timeout != 600:
            flags += ["--timeout", str(self.timeout)]
        return flags

    def set_sandbox(self, policy):
        """Run code under another sandbox policy, or in this process when policy is None.

        The namespace moves to the new session: imported modules, functions defined here and values that pickle.
        Returns the names of the variables that couldn't move."""
        old = self.session
        old_sandboxed = self.policy is not None
        crossing_to_host = old_sandboxed and policy is None
        if crossing_to_host:
            # Never unpickle or exec code from a sandboxed worker inside waza's unsandboxed host process.
            session_active = getattr(old, "proc", None) is not None or bool(getattr(old, "_booted", False))
            has_live_vars = bool(getattr(old, "transcript", None)) or (
                session_active and (old.inventory() or "(empty)") != "(empty)"
            )
            blob, lost = None, (["(sandbox namespace cleared for host safety)"] if has_live_vars else [])
        else:
            try:
                blob, lost = old.snapshot()
            except Exception:
                blob, lost = None, []
        new = open_session(old.home, old.host, self.timeout, policy, self.python)
        try:
            if blob is not None:
                lost += new.restore(blob)
            if old.transcript:
                new.archive(list(old.transcript))
        except BaseException:
            new.close()
            raise
        new.new, new.on_make, new.on_progress = old.new, old.on_make, getattr(old, "on_progress", None)
        old.close()
        was_remote = getattr(self.policy, "is_remote", False)
        self.session, self.policy = new, policy
        if self.messages:
            # Keep the cached system prefix stable mid-session; notify via message instead of busting prompt cache.
            # Between a local and a cloud sandbox the functions themselves differ (no swarm or MCP calls in the
            # cloud), so there the system prompt is rebuilt, at the cost of one cache miss.
            if getattr(policy, "is_remote", False) != was_remote:
                self._system_dirty = True
                self._ensure_system()
            change = policy.describe() if policy else "Your code now runs without a sandbox, in waza's own process."
            self._say(f"[waza: the sandbox changed. {change}]")
        else:
            self.system = self._build_system()
            self.used = len(self.system) // 4
        return lost

    def close(self):
        """Flush any queued background session saves and stop the worker and MCP processes."""
        self.flush_saves()
        hub = getattr(self, "_mcp_hub", None)
        if hub is not None:
            hub.close_all()
        self.session.close()

    def switch_model(self, spec):
        """Use another model from now on. The conversation starts over; the namespace and tools stay."""
        from . import models

        self.model = models.resolve(spec)
        self.budget = budget(self.model, self.context)
        self.clear()

    def _reset_conversation(self, keep=()):
        """Reset what belongs to one conversation, except the fields named in keep. clear, resume, rewind and
        import_conversation all start here, then set what they restore, so no field is forgotten in one of them."""
        fresh = {
            "messages": [],
            "tasks": [],
            "outputs": [],
            "blocks": [],
            "task": "",
            "last_said": "",
            "last_answer": "",
            "goal": None,
            "_goal_abort": False,
            "checkpoints": [],
            "active_plan": None,
            "pins": [],
            "total": {"tasks": 0},
            "compactions": 0,
            "last_task": "",
            "_last_task_recorded": False,
            "_last_task_opts": None,
            "_raw_tasks": [],
            "pending_learn": None,
            "last_failure": None,
            "_merged_user_turns": [],
            "session_id": None,
            "session_title": None,
            "_created_at": None,
            "_ns_dirty": False,
            "_cached_ns": (None, None),
            "_cached_ns_sid": None,
        }
        for name, value in fresh.items():
            if name not in keep:
                setattr(self, name, value)
        self.clear_steers()

    def clear(self):
        """Start a new conversation. The namespace and tools stay; the old turns go to transcript."""
        self.flush_saves()
        if self.messages:
            self.save_session()
        self._archive()
        self._reset_conversation()
        self.system = self._build_system()
        if hasattr(self.model, "new_session"):  # a gateway such as magpie sees a new session
            self.model.new_session()
        self.used = len(self.system) // 4

    def flush_saves(self, timeout=5.0):
        """Wait for any pending coalesced background session write to finish."""
        self._save_idle.wait(timeout=timeout)

    def _enqueue_save(self, home, session_id, data):
        from . import sessions

        def _drain():
            while True:
                with self._save_lock:
                    item = self._save_pending
                    self._save_pending = None
                    if item is None:
                        self._save_worker = None
                        self._save_idle.set()
                        return
                h, sid, payload = item
                try:
                    raw_msgs = payload.get("_raw_messages")
                    if raw_msgs is not None:
                        payload = {**payload, "messages": sessions.serialize_messages(raw_msgs)}
                        payload.pop("_raw_messages", None)
                    sessions.save(h, sid, payload)
                except OSError:
                    pass

        with self._save_lock:
            self._save_pending = (home, session_id, data)
            self._save_idle.clear()
            if self._save_worker is None or not self._save_worker.is_alive():
                t = threading.Thread(target=_drain, name="waza-session-save", daemon=True)
                self._save_worker = t
                t.start()

    def steer(self, text: str) -> None:
        """Queue a live mid-turn steering note to be injected before the next model turn."""
        clean = str(text or "").strip()
        if not clean:
            return
        with self._steer_lock:
            self._steers.append(clean)

    def has_pending_steers(self) -> bool:
        with self._steer_lock:
            return bool(self._steers)

    def drain_steers(self) -> list[str]:
        with self._steer_lock:
            if not self._steers:
                return []
            out = list(self._steers)
            self._steers.clear()
            return out

    def clear_steers(self) -> int:
        with self._steer_lock:
            n = len(self._steers)
            self._steers.clear()
            return n

    def save_session(self, include_namespace=True, force=False, *, background=False):
        """Persist this conversation (and optionally namespace snapshot) so /resume can restore it later."""
        if self.ephemeral or os.environ.get("WAZA_SWARM") == "1" or (not force and not self.messages and not self.tasks):
            return None
        from . import sessions

        if not self.session_id:
            self.session_id = sessions.new_id()
            self._cached_ns = (None, None)
            self._cached_ns_sid = self.session_id
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        if not self._created_at:
            self._created_at = now_iso
        namespace = None
        namespace_mac = None
        if include_namespace:
            try:
                blob, _ = self.session.snapshot()
                if len(blob) <= sessions.MAX_NAMESPACE_BYTES:
                    namespace = blob
                    if self.policy is None:
                        namespace_mac = sessions.sign_namespace(blob)
            except Exception:
                namespace = None
            self._cached_ns = (namespace, namespace_mac)
            self._cached_ns_sid = self.session_id
            self._ns_dirty = False
        else:
            if self._cached_ns_sid == self.session_id:
                namespace, namespace_mac = self._cached_ns
            else:
                prev = sessions.load(self.session.home, self.session_id)
                if isinstance(prev, dict):
                    namespace = prev.get("namespace")
                    namespace_mac = prev.get("namespace_mac")
                self._cached_ns = (namespace, namespace_mac)
                self._cached_ns_sid = self.session_id
        goal_data = None
        if self.goal is not None:
            goal_data = {
                "text": self.goal.text,
                "met": self.goal.met,
                "rounds": self.goal.rounds,
                "evidence": self.goal.evidence,
                "left": self.goal.left,
            }
        title = self.session_title or (" ".join(str(self.tasks[0]).split())[:80] if self.tasks else "")
        data = {
            "id": self.session_id,
            "created": self._created_at,
            "updated": now_iso,
            "updated_ts": time.time(),
            "cwd": str(Path.cwd()),
            "model": getattr(self.model, "spec", None) or getattr(self.model, "name", None) or "",
            "effort": getattr(self.model, "effort", None),
            "title": title,
            "custom_title": self.session_title,
            "tasks": list(self.tasks),
            "messages": [] if background else sessions.serialize_messages(self.messages),
            **(
                {
                    "_raw_messages": [
                        {
                            "role": m.get("role", "user"),
                            "content": list(m["content"]) if isinstance(m.get("content"), list) else m.get("content", ""),
                        }
                        for m in self.messages
                    ]
                }
                if background
                else {}
            ),
            "transcript": list(self.transcript),
            "used": self.used,
            "compactions": self.compactions,
            "total": dict(self.total),
            "goal": goal_data,
            "pins": list(self.pins),
            "namespace": namespace,
            "namespace_mac": namespace_mac,
            "sandboxed": self.policy is not None,
        }
        if background:
            self._enqueue_save(self.session.home, self.session_id, data)
            return self.session_id
        self.flush_saves()
        try:
            sessions.save(self.session.home, self.session_id, data)
        except OSError:
            return None
        return self.session_id

    def resume(self, target="last"):
        """Restore a saved session (conversation, goal, transcript, and Python namespace). Returns summary dict or None."""
        from . import sessions

        self.flush_saves()
        data = target if isinstance(target, dict) else sessions.resolve(self.session.home, target, exclude=self.session_id)
        if not data:
            return None
        if self.messages and self.session_id != data.get("id"):
            self.save_session()
        old = self.session
        new = open_session(old.home, old.host, self.timeout, self.policy, self.python)
        lost = []
        blob = data.get("namespace")
        try:
            if blob:
                if self.policy is None and (data.get("sandboxed", True) or not sessions.verify_namespace(blob, data.get("namespace_mac"))):
                    lost = ["(unverified namespace snapshot skipped for host safety)"]
                else:
                    try:
                        lost = new.restore(blob)
                    except Exception:
                        lost = ["(namespace snapshot)"]
            transcript = data.get("transcript") or []
            if transcript:
                new.archive(list(transcript))
        except BaseException:
            new.close()
            raise
        new.on_make = old.on_make
        new.on_progress = getattr(old, "on_progress", None)
        old.close()
        self.session = new
        self._reset_conversation()
        self.session_id = data["id"]
        self.session_title = data.get("custom_title") or None
        self._created_at = data.get("created") or time.strftime("%Y-%m-%dT%H:%M:%S")
        self._cached_ns = (data.get("namespace"), data.get("namespace_mac"))
        self._cached_ns_sid = self.session_id
        raw_msgs = list(data.get("messages") or [])
        saved_model = str(data.get("model") or "")
        cur_model = str(getattr(self.model, "name", "") or "")
        if saved_model and cur_model and saved_model != cur_model:
            cleaned_msgs = []
            for m in raw_msgs:
                c = m.get("content")
                if isinstance(c, list) and any(
                    isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking") for b in c
                ):
                    cleaned_msgs.append({**m, "content": text_of(c)})
                else:
                    cleaned_msgs.append(m)
            self.messages = cleaned_msgs
        else:
            self.messages = raw_msgs
        self.tasks = list(data.get("tasks") or [])
        self.pins = [str(p) for p in (data.get("pins") or []) if str(p).strip()]
        self.system = self._build_system()
        self.task = self.tasks[-1] if self.tasks else ""
        self.last_answer = self._find_last_answer()
        for m in reversed(self.messages):
            if m.get("role") == "user":
                self.last_said = text_of(m.get("content", ""))
                break
        self.outputs = [
            (m, m["content"])
            for m in self.messages
            if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].startswith("Output:\n")
        ]
        self.used = int(data.get("used") or len(self.system) // 4)
        self.compactions = int(data.get("compactions") or 0)
        self.total = dict(data.get("total") or {"tasks": 0})
        self.total.setdefault("tasks", 0)
        g = data.get("goal")
        if isinstance(g, dict) and "text" in g:
            allowed = {"text", "rounds", "met", "evidence", "left"}
            self.goal = Goal(**{k: v for k, v in g.items() if k in allowed})
        if hasattr(self.model, "new_session"):
            try:
                self.model.new_session(self.session_id)
            except TypeError:
                self.model.new_session()
        return {
            "id": self.session_id,
            "title": data.get("title") or (self.tasks[0] if self.tasks else self.session_id),
            "tasks": len(self.tasks),
            "messages": len(self.messages),
            "used": self.used,
            "model": data.get("model") or "",
            "lost": lost,
            "preview": sessions.preview_messages(self.messages),
        }

    def rename_session(self, title):
        """Assign a custom title to the current session and persist it when saved."""
        clean = " ".join(str(title or "").split())[:80]
        if not clean:
            return None
        self.session_title = clean
        if self.messages or self.tasks:
            self.save_session(include_namespace=False)
        return clean

    def fork(self, title=None):
        """Branch the current conversation + live Python namespace into a new saved session."""
        from . import sessions

        has_vars = (self.session.inventory() or "(empty)") != "(empty)"
        if not self.messages and not self.tasks and not has_vars:
            return None
        parent_id = self.save_session(include_namespace=True, force=has_vars) or self.session_id
        parent_title = self.session_title or (
            " ".join(str(self.tasks[0]).split())[:64] if self.tasks else (parent_id or "session")
        )
        new_title = " ".join(str(title or "").split())[:80] or f"{parent_title} (fork)"[:80]
        self.session_id = sessions.new_id()
        self.session_title = new_title
        self._created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        if hasattr(self.model, "new_session"):
            try:
                self.model.new_session(self.session_id)
            except TypeError:
                self.model.new_session()
        self.save_session(include_namespace=True, force=True)
        return {"parent": parent_id, "id": self.session_id, "title": new_title}

    def clear_goal(self):
        """Clear any active goal, inject an explicit cancellation notice into messages, and persist."""
        had = self.goal is not None
        self._goal_abort = True
        self.goal = None
        last_goal_idx = next(
            (
                i
                for i in range(len(self.messages) - 1, -1, -1)
                if self.messages[i].get("role") == "user"
                and text_of(self.messages[i].get("content", "")).startswith(_GOAL_MSG_PREFIXES)
            ),
            None,
        )
        had_in_msgs = False
        if last_goal_idx is not None:
            tail = self.messages[last_goal_idx + 1 :]
            met_after = any(
                m.get("role") == "assistant" and verdict(text_of(m.get("content", "")))[0] is True for m in tail
            )
            already_cleared = any(
                m.get("role") == "user"
                and text_of(m.get("content", "")).startswith("[waza: The user cleared and cancelled the previous goal.")
                for m in tail
            )
            had_in_msgs = not met_after and not already_cleared
        if self.messages and (had or had_in_msgs):
            tail = self.messages[last_goal_idx + 1 :] if last_goal_idx is not None else self.messages[-4:]
            already_cleared = any(
                m.get("role") == "user"
                and text_of(m.get("content", "")).startswith("[waza: The user cleared and cancelled the previous goal.")
                for m in tail
            )
            if not already_cleared:
                if self.messages[-1].get("role") == "user":
                    self.messages.append({"role": "assistant", "content": "Paused."})
                self.messages.append({"role": "user", "content": GOAL_CLEARED})
                self.messages.append({"role": "assistant", "content": GOAL_CLEARED_ACK})
                self._say_count += 1
        if had or had_in_msgs:
            self.save_session(include_namespace=False)
        return bool(had or had_in_msgs)

    def pursue(self, goal=None, rounds=10):
        """Work toward a goal in rounds until a check shows it is met, or `rounds` more rounds have run.

        Each round is a task. After it the model checks the goal by running code and replies GOAL MET or NOT MET;
        what is left becomes the next round's task. With no goal, the current one carries on. Returns the Goal."""
        self._goal_abort = False
        if goal is not None:
            self.goal = Goal(goal)
        g = self.goal
        if g is None:
            raise ValueError("no goal to pursue")
        try:
            for _ in range(rounds if not g.met else 0):
                if self._goal_abort or self.goal is not g:
                    break
                g.rounds += 1
                self.emit("goal", {"round": g.rounds, "status": "working"})
                task = (
                    GOAL_START.format(goal=g.text)
                    if g.rounds == 1
                    else GOAL_NEXT.format(goal=g.text, left=g.left or "(nothing recorded)")
                )
                g.results.append(self.run(task))
                if self._goal_abort or self.goal is not g:
                    break
                self.emit("goal", {"round": g.rounds, "status": "checking"})
                check = self.run(GOAL_CHECK.format(goal=g.text), learn=False)
                if self._goal_abort or self.goal is not g:
                    break
                met, rest = verdict(self._text(check.answer))
                if met is None and check.completed:  # a check with no verdict gets one short follow-up, not a round
                    check = self.run(GOAL_VERDICT, learn=False)
                    if self._goal_abort or self.goal is not g:
                        break
                    met, rest = verdict(self._text(check.answer))
                if met and check.completed:
                    g.met, g.evidence = True, rest or "the check says the goal is met"
                    self.emit("goal", {"round": g.rounds, "status": "met", "detail": g.evidence})
                    break
                g.left = rest or "the check gave no answer"
                self.emit("goal", {"round": g.rounds, "status": "not met", "detail": g.left})
        finally:
            self.save_session(include_namespace=False)
        return g

    @staticmethod
    def _text(answer):
        return answer if isinstance(answer, str) or answer is None else json.dumps(answer, default=repr)

    def _emit_progress(self, line: str) -> None:
        """Forward live sh() progress only while a foreground block is actively running (never mid-stream or idle)."""
        if self._allow_progress:
            self.emit("progress", line)

    def reset_llm_budget(self, usage: dict[str, int] | None = None) -> None:
        """Install a fresh per-task llm() budget object so orphaned threads from prior tasks cannot touch new state."""
        fresh = _LlmBudget(usage=usage)
        with self._llm_budget_lock:
            old = self._llm_budget
            self._llm_budget = fresh
        with old.lock:
            old.cancelled = True
            old.usage = None

    def _close_llm_budget(self) -> None:
        with self._llm_budget_lock:
            cur = self._llm_budget
        with cur.lock:
            cur.cancelled = True
            cur.usage = None

    def run(self, task, learn=None, *, images=None, raw=None):
        """Run one task. raw: the prompt as the user typed it, when task is its expansion (attached @files), so
        undo() can hand back what to send again."""
        usage = {}
        learn = self.learn if learn is None else learn
        made_before = len(self.session.new)
        self.reset_llm_budget(usage)
        self.blocks = []  # the code this task ran, to tell what kind of work it was
        self._compact_past(SOFT, usage, in_progress=False)  # the cheapest moment: nothing is in flight
        self.task = task
        self.tasks.append(task)
        if raw is not None and raw.strip() != task.strip():
            self._raw_tasks = [*self._raw_tasks[-49:], (task.strip(), raw)]
        if images:
            self._say([{"type": "text", "text": task}, *images])
        else:
            self._say(task)
        try:
            result = self._loop(usage, self.max_turns, final=True)
        except BaseException:
            self._close_llm_budget()
            used, retired = self._end_task(usage)  # an interrupted or failed task still counts its tools and tokens
            try:
                self._log(Result(None, False, 0, 0, task=task, used=used, retired=retired, usage=usage))
            except Exception:
                pass
            self.save_session(include_namespace=False, background=self.async_save)
            raise
        finally:
            self._close_llm_budget()
        substantial = result.actions >= 2 or result.lines > LEARN_LINES
        earlier = None
        if learn and result.completed and substantial and len(self.session.new) == made_before:
            earlier = self._recurs(task)  # a tool is made the second time a kind of work comes up, not the first
        if earlier:
            if self.defer_learn:
                self.pending_learn = earlier
                self.emit("learn_hint", earlier)
            else:
                self.pending_learn = None
                self.emit("learn", None)
                self._say(REFLECT.format(earlier=earlier))
                try:
                    self._loop(usage, 3, final=False)
                except (Exception, KeyboardInterrupt) as e:  # the answer is in; don't lose it over the follow-up
                    self.emit("note", f"(the follow-up about tools stopped: {type(e).__name__})")
        if result.completed and result.answer:
            self.last_answer = str(result.answer)
        result.task, result.usage = task, usage
        result.made = list(dict.fromkeys(self.session.new[made_before:]))
        result.used, result.retired = self._end_task(usage)
        self._log(result)
        # Skip expensive worker pickle snapshot on prose-only turns (actions == 0 and namespace not dirty).
        need_ns = bool(result.actions > 0 or self._ns_dirty or result.made)
        self.save_session(include_namespace=need_ns, background=self.async_save)
        return result

    def learn_now(self):
        """Run tool-extraction reflection explicitly on demand (/learn), without ever hijacking normal turns."""
        if not self.messages:
            return []
        made_before = len(self.session.new)
        earlier = self.pending_learn or self.task or (self.tasks[-1] if self.tasks else "recent work")
        usage = {}
        self.emit("learn", None)
        self._say(REFLECT.format(earlier=earlier))
        try:
            self._loop(usage, 3, final=False)
        except (Exception, KeyboardInterrupt) as e:
            self.emit("note", f"(the follow-up about tools stopped: {type(e).__name__})")
        self.pending_learn = None
        for k, v in usage.items():
            self.total[k] = self.total.get(k, 0) + v
        made = list(dict.fromkeys(self.session.new[made_before:]))
        self.save_session()
        return made

    def undo(self):
        """Rewind the last user prompt and its follow-up turns/outputs, keeping earlier cache prefix intact."""
        if not self.messages:
            return None
        idx = None
        for i in range(len(self.messages) - 1, -1, -1):
            m = self.messages[i]
            if m.get("role") != "user":
                continue
            txt = text_of(m.get("content", ""))
            if not txt.startswith(SYNTHETIC_USER_PREFIXES):
                idx = i
                break
        merged_hit = None
        while self._merged_user_turns:
            cand_msg, cand_off, cand_txt = self._merged_user_turns[-1]
            m_pos = next((i for i, m in enumerate(self.messages) if m is cand_msg), None)
            if m_pos is None:
                self._merged_user_turns.pop()
                continue
            if idx is None or m_pos >= idx:
                merged_hit = (m_pos, cand_msg, cand_off, cand_txt)
                self._merged_user_turns.pop()
            break
        if merged_hit is not None:
            m_pos, cand_msg, cand_off, cand_txt = merged_hit
            removed_tail = len(self.messages) - (m_pos + 1)
            cur_content = cand_msg.get("content")
            images = _image_blocks(cur_content[cand_off:]) if isinstance(cur_content, list) else []
            if isinstance(cur_content, (str, list)):
                cand_msg["content"] = cur_content[:cand_off]
            self.messages = self.messages[: m_pos + 1]
            prompt_text = cand_txt.strip()
            removed_count = removed_tail + 1
        elif idx is not None:
            removed = self.messages[idx:]
            prompt_text = text_of(removed[0].get("content", "")).strip()
            images = _image_blocks(removed[0].get("content"))
            self.messages = self.messages[:idx]
            removed_count = len(removed)
        else:
            return None
        live_ids = {id(m) for m in self.messages}
        self.outputs = [(m, full) for m, full in self.outputs if id(m) in live_ids]
        self._merged_user_turns = [(m, off, txt) for m, off, txt in self._merged_user_turns if id(m) in live_ids]
        if self.tasks and self.tasks[-1].strip() == prompt_text:
            self.tasks.pop()
        self.task = self.tasks[-1] if self.tasks else ""
        self.last_said = ""
        for m in reversed(self.messages):
            if m.get("role") == "user":
                self.last_said = text_of(m.get("content", ""))
                break
        self.pending_learn = None
        # What to send again is the prompt as typed: the sent one already holds its @file attachments, and running it
        # again would attach them a second time.
        raw = next((r for t, r in reversed(self._raw_tasks) if t == prompt_text), None)
        prompt_text = raw.strip() if raw is not None else _without_attachments(prompt_text)
        self.last_task = prompt_text
        self._last_task_recorded = False
        self._ensure_system()
        self.used = (len(self.system) + sum(len(text_of(m.get("content", ""))) for m in self.messages)) // 4
        self.last_answer = self._find_last_answer()
        if self.messages or self.tasks:
            self.save_session(include_namespace=False)
        elif self.session_id:
            from . import sessions

            self.flush_saves()
            sessions.delete(self.session.home, self.session_id)
            self.session_id = None
        return {"prompt": prompt_text, "removed": removed_count, "images": images}

    def context_breakdown(self):
        """Detailed token & cache breakdown for /context."""
        self._ensure_system()
        sys_tok = len(self.system) // 4
        skills_tok = sum(len(sk.body()) for sk in self.active_skills.values()) // 4
        user_tok = asst_tok = code_tok = out_tok = 0
        user_n = asst_n = out_n = 0
        for m in self.messages:
            txt = text_of(m.get("content", ""))
            tok = max(1, len(txt) // 4) if txt else 0
            if m.get("role") == "user":
                if txt.startswith("Output:\n"):
                    out_tok += tok
                    out_n += 1
                else:
                    user_tok += tok
                    user_n += 1
            elif m.get("role") == "assistant":
                asst_n += 1
                c_chars = sum(len(b.raw) for b in python_blocks(txt))
                c_tok = c_chars // 4
                code_tok += c_tok
                asst_tok += max(0, tok - c_tok)
        arch_tok = sum(len(text_of(m.get("content", ""))) for m in self.transcript) // 4
        tok_in = self.total.get("in", 0)
        tok_cached = self.total.get("cached", 0)
        cache_pct = min(100, round(100 * tok_cached / tok_in)) if tok_in and tok_cached else 0
        return {
            "budget": self.budget,
            "used": self.used,
            "system": sys_tok,
            "skills": skills_tok,
            "user": user_tok,
            "user_turns": user_n,
            "assistant": asst_tok,
            "assistant_turns": asst_n,
            "code": code_tok,
            "outputs": out_tok,
            "output_turns": out_n,
            "archived": arch_tok,
            "archived_count": len(self.transcript),
            "compactions": self.compactions,
            "in": tok_in,
            "cached": tok_cached,
            "out": self.total.get("out", 0),
            "cache_pct": cache_pct,
        }

    def _recurs(self, task):
        """The earlier task whose work looked like this one's, or None. Calls of waza's own and made tools don't
        count: a task done with a made tool needs no new one."""
        if self.ephemeral:
            return None
        found = marks(self.blocks, skip={*self.session.host, *self.session.made})
        if len(found) < LEARN_MARKS:
            return None
        try:
            return Toolbox(self.session.home / "tools").recurs(found, task)
        except OSError:
            return None

    def _end_task(self, usage):
        if self.ephemeral:
            used, retired = [], []
        else:
            try:
                used, retired = self.session.end_task()
            except Exception:
                used, retired = [], []
        self.total["tasks"] += 1
        for k, v in usage.items():
            self.total[k] = self.total.get(k, 0) + v
        return list(used), list(retired)

    def _loop(self, usage, max_turns, final):
        """Turns until the model answers. Events: wait, action, run, output, answer (or note when not final)."""
        actions = lines = empty = nudged = 0
        task_ttft: float | None = None
        task_gen_s = 0.0
        task_out_tok = 0
        task_exec_s = 0.0
        task_early_cuts = 0
        task_spec_saved = 0.0
        allow_spec = bool(final and self.speculative_exec_enabled)

        def _make_result(answer, completed, turns):
            tok_s = (task_out_tok / task_gen_s) if (task_out_tok >= 4 and task_gen_s >= 0.05) else None
            return Result(
                answer,
                completed,
                turns,
                actions,
                lines,
                ttft=task_ttft,
                tok_s=tok_s,
                exec_s=task_exec_s,
                early_cuts=task_early_cuts,
                spec_saved_s=task_spec_saved,
            )

        # pending: a reply without code, held while asking whether the task is done. In a headless run that check
        # also covers a first reply that only says what the model is about to do.
        acted, pending = self.check_done, None
        try:
            for turn in range(1, max_turns + 1):
                self._current_turn = turn
                if final:  # the follow-up about tools is short; it never compacts
                    self._compact_past(HARD, usage, in_progress=True)
                self.emit("wait", None)
                spec: dict[str, Any] = {"code": None, "ev": None, "box": [], "started": 0.0}

                def _on_code_ready(src, _spec=spec):
                    cleaned = (src or "").strip()
                    if not cleaned or _spec["ev"] is not None or self.has_pending_steers():
                        return
                    ev = threading.Event()
                    _spec["code"] = cleaned
                    _spec["ev"] = ev
                    _spec["started"] = time.monotonic()

                    def _run_spec():
                        try:
                            _spec["box"].append(("ok", self.session.run(cleaned), time.monotonic()))
                        except BaseException as exc:
                            _spec["box"].append(("err", exc, time.monotonic()))
                        finally:
                            ev.set()

                    threading.Thread(target=_run_spec, name="waza-spec-exec", daemon=True).start()

                def _drain_spec(_spec=spec, interrupt=False):
                    ev = _spec["ev"]
                    if ev is None:
                        return
                    if interrupt:
                        # Signal the worker without reading its reply pipe (waza-spec-exec owns the read side).
                        sig = getattr(self.session, "_signal_interrupt", None)
                        if callable(sig):
                            try:
                                sig()
                            except Exception:
                                pass
                        deadline = time.monotonic() + 1.0
                        while not ev.is_set():
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            try:
                                if ev.wait(min(0.05, rem)):
                                    break
                            except KeyboardInterrupt:
                                break
                        if not ev.is_set():
                            kill = getattr(self.session, "_kill", None)
                            if callable(kill):
                                try:
                                    kill()
                                except Exception:
                                    pass
                            if ev.wait(2.0) and getattr(self.session, "proc", None) is None:
                                restart = getattr(self.session, "_restart", None)
                                if callable(restart):
                                    try:
                                        restart("interrupted")
                                    except Exception:
                                        pass
                        return
                    while not ev.wait(0.05):
                        pass

                try:
                    reply = self._ask(usage, stream=final, on_code_ready=_on_code_ready if allow_spec else None)
                except BaseException:
                    _drain_spec(interrupt=True)
                    raise
                t_after_ask = time.monotonic()
                if reply.ttft is not None:
                    if task_ttft is None:
                        task_ttft = reply.ttft
                    self.perf["ttft_sum"] += reply.ttft
                    self.perf["ttft_count"] += 1
                if reply.gen_s is not None and reply.gen_s > 0:
                    out_t = (reply.last or reply.usage).get("out", 0)
                    task_gen_s += reply.gen_s
                    task_out_tok += out_t
                    self.perf["gen_s"] += reply.gen_s
                    self.perf["out_tok"] += out_t
                self.perf["calls"] += 1
                if getattr(reply, "early_cut", False):
                    task_early_cuts += 1
                    self.perf["early_cuts"] += 1
                if not reply.text.strip():  # an empty reply is not an answer, and isn't kept: providers reject empty turns
                    _drain_spec()
                    empty += 1
                    if empty > 2:
                        return _make_result(None, False, turn)
                    self._say(OUTPUT_LIMIT if getattr(reply, "stop_reason", None) in ("max_tokens", "length") else EMPTY_REPLY)
                    continue
                first = python_block(reply.text)  # read as the stream's fence watcher read it, for speculative runs
                code = first.code if first else ""
                translated = None
                is_foreign = False
                if not code:
                    is_foreign = foreign_call(reply.text)
                    if is_foreign:  # a native tool call: run it as the Python call it names
                        names = {*self.session.host, *self.session.made}
                        code = translated = translate_call(FENCED.sub("", reply.text), names) or ""
                # A speculative run that started on other code has already run: that code is what this turn ran, and
                # no second block may run on top of it.
                spec_other = spec["ev"] is not None and spec["code"] != code
                if spec_other:
                    code, translated = spec["code"], None
                dropped = bool(first and python_block(reply.text, first.end))
                text = reply.text[: first.end] if dropped else reply.text  # what ran, and what the model sees it said
                content = text
                if reply.content is not None and not isinstance(reply.content, str):  # provider blocks, such as thinking
                    content = reply.content
                    if dropped:  # keep the other blocks as they came; the text becomes what ran
                        kind = lambda b: b.get("type") if isinstance(b, dict) else getattr(b, "type", None)  # noqa: E731
                        content = [b for b in content if kind(b) != "text"] + [{"type": "text", "text": text}]
                self.messages.append({"role": "assistant", "content": content})
                unclosed_py = first is None and has_unclosed_python_block(reply.text)
                if not code and (unclosed_py or is_foreign):
                    _drain_spec()
                    empty += 1  # cut off before the closing fence, or a tool call in a format that runs nothing here
                    if empty > 2:
                        return _make_result(None, False, turn)
                    self._say(NO_CLOSING_FENCE if unclosed_py else FOREIGN)
                    continue
                empty = 0
                if not code:
                    _drain_spec()
                    answer = reply.text.strip()
                    steers = self.drain_steers() if (final and turn < max_turns) else []
                    if steers:
                        if answer:
                            self.emit("note", answer)
                        for s_note in steers:
                            self.emit("steer", s_note)
                        steer_body = "\n".join(steers)
                        self._say(f"[User steering — adjust your approach now]:\n{steer_body}")
                        pending = None
                        continue
                    if pending is not None and len(answer) <= 60 and DONE.search(answer):
                        answer = pending  # the model confirmed the reply it gave before the check
                    elif final and self.check_done and acted:
                        acted, pending = False, answer
                        self._say(CHECK_DONE)
                        continue
                    elif (
                        final
                        and not self.check_done
                        and nudged < 2
                        and turn < max_turns
                        and actions == 0  # once code ran this task, the tools plainly work: it's talking about something else
                        and is_false_tool_refusal(answer, policy=self.policy, task=self.task or self.last_task)
                    ):
                        nudged += 1
                        self.emit("note", answer)
                        net_note = (
                            " (Note: sandbox outbound network is currently off—if an external URL must be fetched, tell the user to run /sandbox net on; local files, git, and shell commands work right now.)"
                            if self.policy is not None and not getattr(self.policy, "network", True)
                            else ""
                        )
                        self._say(f"{TOOLS_NOT_DISABLED}{net_note}")
                        continue
                    elif final and not self.check_done and nudged < 2 and turn < max_turns and is_preamble(answer, acted=acted):
                        nudged += 1
                        self.emit("note", answer)
                        self._say(PREAMBLE_ACTED if actions else PREAMBLE)
                        continue
                    if getattr(reply, "stop_reason", None) in ("max_tokens", "length"):
                        answer = f"{answer}\n\n[waza: reply reached the model output token limit and may be truncated]"
                    self.emit("answer" if final else "note", answer)
                    return _make_result(answer, True, turn)
                self.emit("action", f"```python\n{code}\n```" if (translated or spec_other) else text)
                confirm_res: Any = self.confirm(code) if self.confirm else True
                if isinstance(confirm_res, str) or not confirm_res:
                    _drain_spec()
                    fb = confirm_res.strip() if isinstance(confirm_res, str) else ""
                    out = f"The user declined to run this block and gave feedback: {fb}" if fb else "The user declined to run this block."
                    done, value = False, None
                else:
                    actions += 1
                    acted = True
                    self._ns_dirty = True
                    lines += sum(1 for line in code.splitlines() if line.strip())
                    self.blocks.append(code)
                    self.emit("run", None)
                    self._allow_progress = True
                    try:
                        if spec["ev"] is not None and spec["code"] == code:
                            try:
                                while not spec["ev"].wait(0.05):
                                    pass
                            except KeyboardInterrupt:
                                _drain_spec(interrupt=True)
                                raise
                            kind_s, payload_s, t_done = spec["box"][0]
                            if kind_s == "err":
                                raise payload_s
                            out, done, value = payload_s
                            exec_dt = max(0.0, t_done - spec["started"])
                            overlap = max(0.0, min(t_after_ask, t_done) - spec["started"])
                            task_exec_s += exec_dt
                            task_spec_saved += overlap
                            self.perf["exec_s"] += exec_dt
                            self.perf["exec_count"] += 1
                            self.perf["spec_runs"] += 1
                            self.perf["spec_saved_s"] += overlap
                        else:
                            _drain_spec()
                            t_ex0 = time.monotonic()
                            out, done, value = self.session.run(code)
                            exec_dt = time.monotonic() - t_ex0
                            task_exec_s += exec_dt
                            self.perf["exec_s"] += exec_dt
                            self.perf["exec_count"] += 1
                    finally:
                        self._allow_progress = False
                self.emit("output", out)
                if done:
                    steers = self.drain_steers() if (final and turn < max_turns) else []
                    if steers:
                        for s_note in steers:
                            self.emit("steer", s_note)
                        steer_body = "\n".join(steers)
                        out_part = f"Output:\n{out}"
                        said = f"{out_part}\n\n[User steering — adjust your approach now]:\n{steer_body}"
                        self.outputs.append((self._say(said), out_part))
                        continue
                    self.emit("answer" if final else "note", value)
                    return _make_result(value, True, turn)
                out_part = f"Output:\n{out}" + (f"\n\n{DROPPED}" if dropped else "")
                if translated:
                    out_part += f"\n\n(Your tool call ran as the Python call {translated}. Write it in a ```python block next time.)"
                if spec_other:
                    out_part += "\n\n" + SPEC_MISMATCH.format(code=code)
                said = out_part
                steers = self.drain_steers() if (final and turn < max_turns) else []
                if steers:
                    for s_note in steers:
                        self.emit("steer", s_note)
                    steer_body = "\n".join(steers)
                    said = f"{out_part}\n\n[User steering — adjust your approach now]:\n{steer_body}"
                self.outputs.append((self._say(said), out_part))
            if pending is not None:  # out of turns while confirming: the held reply is still the answer
                self.emit("answer" if final else "note", pending)
                return _make_result(pending, True, max_turns)
            return _make_result(None, False, max_turns)
        finally:
            self._current_turn = 0

    def _ask(self, usage, stream=False, on_code_ready=None):
        """One model call. A request too long for the window is compacted and sent again, once."""
        self._ensure_system()
        use_stream = bool(stream and getattr(self.model, "supports_stream", False))
        tracker = _StreamFilter(self.emit) if use_stream else None
        accepts_thinking = False
        accepts_code_ready = False
        if tracker is not None:
            mid = id(self.model)
            hit = getattr(self, "_sig_cache", None)
            if hit is not None and hit[0] == mid:
                accepts_thinking, accepts_code_ready = hit[1], hit[2]
            else:
                import inspect

                try:
                    params = inspect.signature(self.model).parameters
                    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                    accepts_thinking = "on_thinking" in params or has_var_kw
                    accepts_code_ready = "on_code_ready" in params or has_var_kw
                except (TypeError, ValueError):
                    accepts_thinking = False
                    accepts_code_ready = False
                self._sig_cache = (mid, accepts_thinking, accepts_code_ready)

        def _invoke():
            if tracker is not None:
                kw: dict[str, Any] = {"on_delta": tracker}
                if accepts_thinking:
                    kw["on_thinking"] = tracker.thinking
                if accepts_code_ready and on_code_ready is not None:
                    kw["on_code_ready"] = on_code_ready
                return self.model(self.system, self.messages, **kw)
            return self.model(self.system, self.messages)

        ok = False
        interrupted = False
        try:
            try:
                reply = _invoke()
            except KeyboardInterrupt:
                interrupted = True
                raise
            except Exception as e:
                if not (self.auto_compact and too_long(e) and len(self.messages) > 1):
                    raise
                if tracker is not None:
                    tracker.reset()
                self.compact(usage=usage, in_progress=True, auto=True, shrink=True)
                self.emit("wait", None)
                reply = _invoke()
            ok = True
        finally:
            if tracker is not None:
                if ok or interrupted:
                    tracker.finish()
                else:
                    tracker.reset()
        for k, v in reply.usage.items():
            usage[k] = usage.get(k, 0) + v
        if reply.usage:
            self.emit("usage", dict(reply.usage))
        last = reply.last or reply.usage  # the final request's size, when a reply took more than one request
        if "in" in last:
            self.used = last["in"] + last.get("out", 0)
        else:  # no usage reported: estimate at four characters a token
            self.used += len(reply.text) // 4
        return reply

    # --- compaction ---

    def _compact_past(self, share, usage, in_progress):
        if self.auto_compact and self.messages and self.used > share * self.budget:
            self.compact(usage=usage, in_progress=in_progress, auto=True)

    def compact(self, focus="", usage=None, in_progress=False, auto=False, shrink=False):
        """Free context. Returns {"before", "after", "how"}, or None when there is no conversation yet.

        Automatic compaction first tries trimming old outputs into transcript, which takes no model call.
        Otherwise the model writes a note to carry on from, and the note, the task in progress and a list
        of the namespace replace the conversation. shrink trims before writing the note, for a request
        that no longer fits at all.
        """
        if not self.messages:
            return None
        self._ensure_system()
        own = usage is None
        usage = {} if own else usage
        before, how = self.used, None
        if auto:
            saved = self._trim(apply=False)
            if saved and (shrink or before - saved <= TARGET * self.budget):
                self._trim(apply=True)
                self.used = max(len(self.system) // 4, self.used - saved)
                how = "trimmed"
        if how is None or shrink:
            self.emit("compacting", None)
            note = self._note(focus, usage)
            text = self._handoff(note, in_progress)
            self._archive()
            self.system = self._build_system()
            self.messages, self.outputs = [{"role": "user", "content": text}], []
            self._merged_user_turns.clear()
            self.used = (len(self.system) + len(text)) // 4
            how = "summary" if note else "list"
        self.compactions += 1
        if own:  # a task counts its own compactions; one asked for between tasks is logged by itself
            for k, v in usage.items():
                self.total[k] = self.total.get(k, 0) + v
            self._write({"compact": how, **usage})
        info = {"before": before, "after": self.used, "how": how}
        self.emit("compact", info)
        self.save_session()
        return info

    def _trim(self, apply):
        """Replace old outputs with a pointer into transcript. Returns the tokens that saves."""
        live_ids = {id(x) for x in self.messages}
        live = [(m, said) for m, said in self.outputs if id(m) in live_ids]
        saved, moved = 0, []
        trimmed_pairs: set[tuple[int, str]] = set()
        base_idx = len(self.transcript)
        for m, said in live[:-KEEP]:
            if len(said) < 400:
                continue
            content = m["content"]
            stub = f"Output: {said.count(chr(10))} lines, moved to transcript[{base_idx + len(moved)}] to free context"
            if isinstance(content, str):
                exact = content is said
                if not exact and said not in content:
                    continue
                saved += (len(said) - len(stub)) // 4
                if apply:
                    moved.append({"role": "user", "text": said})
                    rep_pos = 0 if exact else content.find(said)
                    m["content"] = stub if exact else content.replace(said, stub, 1)
                    if rep_pos >= 0 and self._merged_user_turns:
                        delta = len(stub) - len(said)
                        self._merged_user_turns = [
                            (mm, off + delta if (mm is m and rep_pos < off) else off, txt)
                            for mm, off, txt in self._merged_user_turns
                        ]
                    trimmed_pairs.add((id(m), said))
            elif isinstance(content, list):
                replaced = False
                new_blocks = list(content)
                for bi, blk in enumerate(new_blocks):
                    if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str) and said in blk["text"]:
                        saved += (len(said) - len(stub)) // 4
                        if apply:
                            new_blocks[bi] = {**blk, "text": blk["text"].replace(said, stub, 1)}
                        replaced = True
                        break
                if replaced and apply:
                    moved.append({"role": "user", "text": said})
                    m["content"] = new_blocks
                    trimmed_pairs.add((id(m), said))
        if apply and trimmed_pairs:
            self.outputs = [(m, s) for m, s in live if (id(m), s) not in trimmed_pairs]
        if moved:
            self.session.archive(moved)
        return saved

    def _note(self, focus, usage):
        """The model's note on the conversation so far, or None if it can't write one."""
        prompt = SUMMARY + (f"\n\nGive the most room to: {focus}" if focus else "")
        messages = list(self.messages)
        if messages[-1]["role"] == "user":
            last_content = messages[-1]["content"]
            if isinstance(last_content, list):
                messages[-1] = {"role": "user", "content": [*last_content, {"type": "text", "text": f"\n\n{prompt}"}]}
            else:
                messages[-1] = {"role": "user", "content": f"{last_content}\n\n{prompt}"}
        else:
            messages.append({"role": "user", "content": prompt})
        try:
            reply = self.model(self.system, messages)  # same prefix as the conversation, so it reads from the cache
        except Exception:
            return None
        for k, v in reply.usage.items():
            usage[k] = usage.get(k, 0) + v
        if reply.usage:
            self.emit("usage", dict(reply.usage))
        return BLOCK.sub("", reply.text).strip() or None

    def _handoff(self, note, in_progress):
        """The message that stands in for the conversation after it is compacted."""
        parts = ["[The conversation was compacted to free context.]"]
        if self.goal and not self.goal.met:
            parts.append(f"The goal you are working toward:\n{self.goal.text}")
        parts.append(f"Your note on it:\n{note}" if note else "(There is no note: writing one failed.)")
        earlier = self.tasks[:-1] if in_progress else self.tasks
        if earlier:
            parts.append("Tasks so far, oldest first:\n" + "\n".join("- " + " ".join(t.split())[:300] for t in earlier[-10:]))
        parts.append("Your namespace, unchanged:\n" + self.session.inventory())
        parts.append(
            f"The {len(self.transcript) + len(self.messages)} earlier messages are in `transcript`, a list of {{'role', 'text'}} dicts. "
            "Search it with Python when you need an exact detail."
        )
        if in_progress:
            parts.append(f"The task in progress:\n{self.task}")
            if self.last_said != self.task:
                parts.append(f"The latest message:\n{clip(self.last_said, 4000)}")
            parts.append("Carry on with the task.")
        return "\n\n".join(parts)

    def _archive(self):
        if self.messages:
            self.session.archive([{"role": m["role"], "text": text_of(m["content"])} for m in self.messages])

    def _say(self, content):
        """Add a user turn (str or multimodal block list). Returns the message it went into."""
        if isinstance(content, list):
            text = text_of(content)
            n_img = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "image")
            est_tok = len(text) // 4 + n_img * 1200
        else:
            text = str(content)
            est_tok = len(text) // 4
        self.last_said = text
        self.used += est_tok
        self._say_count += 1
        last = self.messages[-1] if self.messages else None
        if last and last["role"] == "user":  # e.g. after a turn cap or a compaction: never two user turns in a row
            prev = last.get("content")
            if isinstance(prev, str) and isinstance(content, str):
                self._merged_user_turns.append((last, len(prev), content))
                last["content"] = f"{prev}\n\n{content}"
            else:
                prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev or [])
                new_blocks = [{"type": "text", "text": f"\n\n{content}"}] if isinstance(content, str) else list(content)
                self._merged_user_turns.append((last, len(prev_blocks), text))
                last["content"] = prev_blocks + new_blocks
            return last
        self.messages.append({"role": "user", "content": content})
        return self.messages[-1]

    def _log(self, r):
        entry = {
            "task": r.task[:500],
            "completed": r.completed,
            "turns": r.turns,
            "actions": r.actions,
            "used": r.used,
            "made": r.made,
            "retired": r.retired,
            **r.usage,
        }
        self._write(entry)

    def _write(self, entry):
        if self.ephemeral:
            return
        entry = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "model": getattr(self.model, "name", "?"), **entry}
        try:
            self.session.home.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(self.session.home / "log.jsonl"), flags, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, default=str) + "\n")
        except OSError:
            pass
