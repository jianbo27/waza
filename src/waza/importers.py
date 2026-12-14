"""Import sessions from Claude Code (~/.claude/projects) and Codex CLI (~/.codex/sessions) into waza."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

_XML_WRAPPER = re.compile(
    r"<(environment_context|permissions instructions|INSTRUCTIONS|system-reminder|local-command-caveat|command-name)[^>]*>.*?"
    r"</\1>",
    re.S | re.I,
)


@dataclass
class ExternalSession:
    source: str  # "claude" | "codex"
    id: str
    path: Path
    title: str
    cwd: str
    updated_ts: float
    size: int


def _strip_boilerplate(text):
    return _XML_WRAPPER.sub("", text or "").strip()


def _extract_claude_content(content):
    if isinstance(content, str):
        return _strip_boilerplate(content)
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text" and isinstance(block.get("text"), str):
            t = _strip_boilerplate(block["text"])
            if t:
                parts.append(t)
        elif btype == "tool_use":
            name = block.get("name") or "tool"
            inp = block.get("input")
            summary = json.dumps(inp, ensure_ascii=False)[:160] if isinstance(inp, dict) else ""
            parts.append(f"[tool {name}: {summary}]" if summary else f"[tool {name}]")
        elif btype == "tool_result":
            rc = block.get("content")
            if isinstance(rc, str) and rc.strip():
                parts.append(f"[tool result: {rc.strip()[:240]}]")
            elif isinstance(rc, list):
                txts = [b.get("text") for b in rc if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
                joined = "\n".join(t for t in txts if t).strip()
                if joined:
                    parts.append(f"[tool result: {joined[:240]}]")
    return "\n".join(parts).strip()


def _extract_codex_content(content):
    if isinstance(content, str):
        return _strip_boilerplate(content)
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in ("input_text", "output_text", "text") and isinstance(block.get("text"), str):
            t = _strip_boilerplate(block["text"])
            if t:
                parts.append(t)
    return "\n".join(parts).strip()


def _merge_messages(raw_msgs):
    """Normalize role alternation (user/assistant) and drop empty/leading assistant turns."""
    merged: list[dict[str, str]] = []
    for role, text in raw_msgs:
        text = (text or "").strip()
        if not text or role not in ("user", "assistant"):
            continue
        if not merged and role != "user":
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"] += "\n\n" + text
        else:
            merged.append({"role": role, "content": text})
    return merged


def _scan_meta(source, path, st):
    """Fast header scan (reads at most 48 KB) to extract title, cwd, and session id without parsing entire logs."""
    sid = path.stem
    cwd = ""
    title = ""
    try:
        with open(path, "rb") as f:
            head = f.read(49_152).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in head.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if source == "claude":
            if not cwd and isinstance(obj.get("cwd"), str):
                cwd = obj["cwd"]
            if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                sid = obj["sessionId"]
            if obj.get("isMeta") or obj.get("isSidechain"):
                continue
            if obj.get("type") == "summary" and isinstance(obj.get("summary"), str) and not title:
                title = obj["summary"].strip()
            elif obj.get("type") == "user" and not title:
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                txt = _extract_claude_content(msg.get("content"))
                if txt and not txt.startswith("[tool result:"):
                    title = txt
        else:
            t = obj.get("type")
            p = obj.get("payload")
            if not isinstance(p, dict):
                continue
            if t == "session_meta":
                if isinstance(p.get("id"), str) and p["id"]:
                    sid = p["id"]
                if isinstance(p.get("cwd"), str) and p["cwd"]:
                    cwd = p["cwd"]
            elif t == "turn_context" and not cwd and isinstance(p.get("cwd"), str):
                cwd = p["cwd"]
            elif t == "response_item" and p.get("type") == "message" and p.get("role") == "user" and not title:
                txt = _extract_codex_content(p.get("content"))
                if txt:
                    title = txt
            elif t == "event_msg" and p.get("type") == "user_message" and not title:
                txt = _strip_boilerplate(str(p.get("message") or ""))
                if txt:
                    title = txt
        if title and cwd:
            break
    clean_title = " ".join(title.split())[:80] if title else sid
    return ExternalSession(
        source=source,
        id=sid,
        path=path,
        title=clean_title,
        cwd=cwd,
        updated_ts=st.st_mtime,
        size=st.st_size,
    )


def _iter_candidates(source, home):
    root = Path(home or Path.home()).expanduser()
    files: list[tuple[float, str, Path, os.stat_result]] = []
    if source in ("all", "claude"):
        cdir = root / ".claude" / "projects"
        if cdir.is_dir():
            for p in cdir.glob("*/*.jsonl"):
                try:
                    st = p.stat()
                    if st.st_size > 0:
                        files.append((st.st_mtime, "claude", p, st))
                except OSError:
                    pass
    if source in ("all", "codex"):
        for sub in (root / ".codex" / "sessions", root / ".codex" / "archived_sessions"):
            if sub.is_dir():
                for p in sub.rglob("*.jsonl"):
                    try:
                        st = p.stat()
                        if st.st_size > 0:
                            files.append((st.st_mtime, "codex", p, st))
                    except OSError:
                        pass
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def discover(source="all", limit=30, home=None):
    """Discover recent Claude Code and/or Codex CLI sessions, most recently updated first."""
    src = (source or "all").strip().lower()
    if src not in ("all", "claude", "codex"):
        src = "all"
    candidates = _iter_candidates(src, home)
    out: list[ExternalSession] = []
    for _, kind, path, st in candidates:
        if len(out) >= limit:
            break
        meta = _scan_meta(kind, path, st)
        if meta is not None:
            out.append(meta)
    return out


def parse_file(path, source=None):
    """Parse a Claude Code or Codex CLI JSONL session file into {'source', 'id', 'title', 'cwd', 'messages', 'tasks'}."""
    p = Path(path).expanduser()
    try:
        if not p.is_file():
            return None
        detected = source
        if detected is None:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                seen = 0
                for ln in f:
                    if not ln.strip():
                        continue
                    seen += 1
                    try:
                        obj = json.loads(ln)
                    except ValueError:
                        obj = None
                    if isinstance(obj, dict):
                        if obj.get("type") in ("session_meta", "response_item", "event_msg", "turn_context"):
                            detected = "codex"
                            break
                        if obj.get("type") in ("user", "assistant", "summary") and ("message" in obj or "sessionId" in obj):
                            detected = "claude"
                            break
                    if seen >= 15:
                        break
            if seen == 0:
                return None
            detected = detected or ("codex" if ".codex" in p.parts else "claude")

        sid = p.stem
        cwd = ""
        raw_msgs: list[tuple[str, str]] = []
        tasks: list[str] = []
        any_line = False

        with p.open("r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if not ln.strip():
                    continue
                any_line = True
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if detected == "claude":
                    if not cwd and isinstance(obj.get("cwd"), str):
                        cwd = obj["cwd"]
                    if isinstance(obj.get("sessionId"), str) and obj["sessionId"]:
                        sid = obj["sessionId"]
                    if obj.get("isMeta") or obj.get("isSidechain"):
                        continue
                    t = obj.get("type")
                    if t in ("user", "assistant"):
                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        role = msg.get("role") or t
                        txt = _extract_claude_content(msg.get("content"))
                        if txt:
                            raw_msgs.append((role, txt))
                            if role == "user" and not txt.startswith("[tool result:"):
                                tasks.append(txt[:200])
                else:
                    t = obj.get("type")
                    pl = obj.get("payload")
                    if not isinstance(pl, dict):
                        continue
                    if t == "session_meta":
                        if isinstance(pl.get("id"), str) and pl["id"]:
                            sid = pl["id"]
                        if isinstance(pl.get("cwd"), str) and pl["cwd"]:
                            cwd = pl["cwd"]
                    elif t == "turn_context" and not cwd and isinstance(pl.get("cwd"), str):
                        cwd = pl["cwd"]
                    elif t == "response_item" and pl.get("type") == "message":
                        role = pl.get("role")
                        if role in ("user", "assistant"):
                            txt = _extract_codex_content(pl.get("content"))
                            if txt:
                                raw_msgs.append((role, txt))
                                if role == "user":
                                    tasks.append(txt[:200])
                    elif t == "event_msg" and pl.get("type") == "user_message":
                        txt = _strip_boilerplate(str(pl.get("message") or ""))
                        if txt and (not raw_msgs or raw_msgs[-1] != ("user", txt)):
                            raw_msgs.append(("user", txt))
                            tasks.append(txt[:200])
                    elif t == "event_msg" and pl.get("type") == "agent_message":
                        txt = _strip_boilerplate(str(pl.get("message") or ""))
                        if txt and (not raw_msgs or raw_msgs[-1] != ("assistant", txt)):
                            raw_msgs.append(("assistant", txt))
    except OSError:
        return None
    if not any_line:
        return None

    messages = _merge_messages(raw_msgs)
    if not messages:
        return None
    title = " ".join((tasks[0] if tasks else messages[0]["content"]).split())[:80]
    return {
        "source": detected,
        "id": sid,
        "title": title,
        "cwd": cwd,
        "messages": messages,
        "tasks": tasks[:50],
    }
