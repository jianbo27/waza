"""Saved conversations for /resume and `waza --resume`: messages, tasks, goal, transcript and namespace.

Each session lives in <home>/sessions/<id>.json (0600, private to the user, and kept out of git in project
`.waza/` directories). Nothing holding API keys is stored here.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path

from .compact import text_of

MAX_NAMESPACE_BYTES = 8_000_000  # skip saving huge in-memory objects so auto-save stays instant
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_INDEX_FILE = ".index.json"
_LIST_CACHE: dict[str, tuple[tuple[int, int, int], list[dict]]] = {}  # folder -> ((dir_mtime, idx_mtime, idx_size), rows)


def _session_key() -> bytes:
    """Per-user HMAC key in ~/.config/waza/.session_key (0600, blocked inside sandbox) for authenticating host snapshots."""
    cfg_dir = Path.home() / ".config" / "waza"
    key_path = cfg_dir / ".session_key"
    try:
        if not key_path.is_symlink():
            raw = key_path.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
    except OSError:
        pass
    cfg_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    secret = secrets.token_bytes(32)
    fd, tmp_s = tempfile.mkstemp(dir=cfg_dir, prefix=".session_key.", suffix=".tmp")
    try:
        os.chmod(tmp_s, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secret)
        try:
            os.link(tmp_s, key_path)
            Path(tmp_s).unlink(missing_ok=True)
        except FileExistsError:
            if key_path.is_symlink():
                Path(tmp_s).unlink(missing_ok=True)
                raise OSError("refusing symlinked .session_key") from None
            raw = key_path.read_bytes()
            if len(raw) >= 32:
                Path(tmp_s).unlink(missing_ok=True)
                return raw[:32]
            os.replace(tmp_s, key_path)
            return secret
        except OSError:
            os.replace(tmp_s, key_path)
    except BaseException:
        Path(tmp_s).unlink(missing_ok=True)
        raise
    return secret


def sign_namespace(blob: str) -> str:
    return hmac.new(_session_key(), blob.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_namespace(blob: str, mac: object) -> bool:
    if not isinstance(mac, str) or len(mac) != 64:
        return False
    try:
        expected = sign_namespace(blob)
    except OSError:
        return False
    return hmac.compare_digest(mac, expected)


def _summary_from_data(data, fallback_mtime, expected_id=None):
    if not isinstance(data, dict):
        return None
    raw_id = data.get("id")
    if not isinstance(raw_id, str) or not SAFE_ID.match(raw_id):
        return None
    if expected_id is not None and raw_id != expected_id:
        return None
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    title = data.get("title") or (tasks[0] if tasks else "")
    title = " ".join(str(title).split())[:80]
    try:
        updated_ts = float(data.get("updated_ts") or fallback_mtime)
    except (TypeError, ValueError):
        updated_ts = float(fallback_mtime)
    try:
        used = int(data.get("used") or 0)
    except (TypeError, ValueError):
        used = 0
    return {
        "id": raw_id,
        "title": title or raw_id,
        "created": str(data.get("created") or ""),
        "updated": str(data.get("updated") or ""),
        "updated_ts": updated_ts,
        "cwd": str(data.get("cwd") or ""),
        "model": str(data.get("model") or ""),
        "effort": data.get("effort") if isinstance(data.get("effort"), str) else None,
        "tasks_count": len(tasks),
        "messages_count": len(messages),
        "used": used,
        "has_namespace": bool(data.get("namespace")),
    }


def _read_index(folder):
    try:
        raw = json.loads((folder / _INDEX_FILE).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _update_index(folder, change):
    lock_file = None
    try:
        import fcntl

        lock_file = open(folder / ".index.lock", "a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if lock_file is not None:
            lock_file.close()
            lock_file = None
    try:
        index = _read_index(folder)
        if change(index) is False:
            return
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".idx.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(index, separators=(",", ":"), ensure_ascii=False))
            os.replace(tmp, folder / _INDEX_FILE)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError:
        pass
    finally:
        if lock_file is not None:
            lock_file.close()


def directory(home):
    return Path(home) / "sessions"


def new_id():
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def serialize_content(content):
    """Turn a message's content (str, dict blocks, or SDK Pydantic blocks) into plain JSON-safe data."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "image":
                    label = str(item.get("_label") or "image")
                    nbytes = int(item.get("_bytes") or 0)
                    sz = f" · {max(1, nbytes // 1024)}KB" if nbytes else ""
                    out.append({"type": "text", "text": f"[attached image: {label}{sz}]"})
                else:
                    out.append(item)
            elif hasattr(item, "model_dump"):
                try:
                    out.append(item.model_dump(exclude_none=True))
                except TypeError:
                    out.append(item.model_dump())
            else:
                out.append({"type": "text", "text": str(item)})
        return out
    return str(content) if content is not None else ""


def serialize_messages(messages):
    return [{"role": m["role"], "content": serialize_content(m.get("content", ""))} for m in messages]


def save(home, session_id, data):
    """Atomically write a session file with 0600 permissions and update the lightweight summary index."""
    if not SAFE_ID.match(session_id or ""):
        raise ValueError(f"invalid session id {session_id!r}")
    folder = directory(home)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / f"{session_id}.json"
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{session_id}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str))
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        st = os.stat(target)
        summary = _summary_from_data(data, st.st_mtime)
        if summary is not None:
            entry = {"sig": [st.st_mtime_ns, st.st_size], "summary": summary}
            _update_index(folder, lambda idx: idx.__setitem__(session_id, entry))
    except OSError:
        pass
    _LIST_CACHE.pop(str(folder), None)
    return target


def load(home, session_id):
    if not SAFE_ID.match(session_id or ""):
        return None
    p = directory(home) / f"{session_id}.json"
    if p.is_symlink():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def delete(home, session_id):
    if not SAFE_ID.match(session_id or ""):
        return False
    folder = directory(home)
    p = folder / f"{session_id}.json"
    try:
        p.unlink()
    except OSError:
        return False
    _update_index(folder, lambda idx: idx.pop(session_id, None) is not None)
    _LIST_CACHE.pop(str(folder), None)
    return True


def _summary(path, st_mtime, expected_id=None):
    if path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _summary_from_data(data, st_mtime, expected_id=expected_id)


def _dir_sig(folder):
    dir_st = os.stat(folder)
    try:
        idx_st = os.stat(folder / _INDEX_FILE)
        return (dir_st.st_mtime_ns, idx_st.st_mtime_ns, idx_st.st_size)
    except OSError:
        return (dir_st.st_mtime_ns, 0, 0)


def list_sessions(home, limit=50):
    """Saved sessions, most recently updated first (backed by lightweight sidecar index + dir/index stat cache)."""
    folder = directory(home)
    key = str(folder)
    try:
        sig = _dir_sig(folder)
    except OSError:
        _LIST_CACHE.pop(key, None)
        return []
    cached = _LIST_CACHE.get(key)
    if cached is not None and cached[0] == sig:
        return [dict(s) for s in cached[1][:limit]]
    entries = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.name.endswith(".json") and not e.name.startswith(".") and e.is_file(follow_symlinks=False):
                    sid = e.name[:-5]
                    if not SAFE_ID.match(sid):
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                        entries.append((st.st_mtime, st.st_mtime_ns, st.st_size, sid, Path(e.path)))
                    except OSError:
                        pass
    except OSError:
        return []
    entries.sort(key=lambda item: item[0], reverse=True)
    index = _read_index(folder)
    updated: dict[str, dict] = {}
    live_ids = set()
    summaries = []
    for mtime, mtime_ns, size, sid, path in entries:
        live_ids.add(sid)
        rec = index.get(sid)
        cached_sum = rec.get("summary") if isinstance(rec, dict) and rec.get("sig") == [mtime_ns, size] else None
        if (
            isinstance(cached_sum, dict)
            and cached_sum.get("id") == sid
            and SAFE_ID.match(sid)
            and isinstance(cached_sum.get("title"), str)
            and isinstance(cached_sum.get("updated_ts"), (int, float))
            and isinstance(cached_sum.get("tasks_count"), int)
        ):
            info = cached_sum
        else:
            info = _summary(path, mtime, expected_id=sid)
            if info is not None:
                updated[sid] = {"sig": [mtime_ns, size], "summary": info}
        if info is not None:
            summaries.append(info)
    summaries.sort(key=lambda s: float(s.get("updated_ts") or 0), reverse=True)
    stale = [sid for sid in index if sid not in live_ids]
    if updated or stale:
        def _merge(idx):
            for sid, rec in updated.items():
                idx[sid] = rec
            for sid in stale:
                if not (folder / f"{sid}.json").exists():
                    idx.pop(sid, None)

        _update_index(folder, _merge)
        try:
            sig = _dir_sig(folder)
        except OSError:
            pass
    if len(_LIST_CACHE) >= 64:
        _LIST_CACHE.clear()
    _LIST_CACHE[key] = (sig, summaries)
    return [dict(s) for s in summaries[:limit]]


def resolve(home, query, exclude=None):
    """Find and load a saved session by 'last', 1-based index, exact ID, or unique prefix/substring."""
    q = (query or "").strip()
    if not q or q in ("last", "latest"):
        items = list_sessions(home)
        if not items:
            return None
        chosen = next((s for s in items if s["id"] != exclude), items[0])
        return load(home, chosen["id"])
    if SAFE_ID.match(q):
        direct = load(home, q)
        if direct is not None:
            return direct
    items = list_sessions(home, limit=500)  # same window as the /resume listing and picker
    num = q.lstrip("#")
    if num.isdigit():
        idx = int(num)
        if 1 <= idx <= len(items):
            return load(home, items[idx - 1]["id"])
        if q.startswith("#"):
            return None
        if len(num) < 8:
            # A list index, not the YYYYMMDD start of an id: only an exact all-digit id suffix may still match.
            hits = [s for s in items if s["id"].rpartition("-")[2] == num]
            return load(home, hits[0]["id"]) if len(hits) == 1 else None
    low = q.lower()
    prefix = [s for s in items if s["id"].lower().startswith(low)]
    if len(prefix) == 1:
        return load(home, prefix[0]["id"])
    if len(prefix) > 1 and exclude:
        others = [s for s in prefix if s["id"] != exclude]
        if len(others) == 1:
            return load(home, others[0]["id"])
    substr = [s for s in items if low in s["id"].lower() or low in s["title"].lower()]
    if substr:
        chosen = next((s for s in substr if s["id"] != exclude), substr[0])
        return load(home, chosen["id"])
    return None


def _snippet(text, term, radius=44):
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    pos = flat.lower().find(term)
    if pos == -1:
        return flat[: radius * 2]
    start = max(0, pos - radius)
    end = min(len(flat), pos + len(term) + radius)
    frag = flat[start:end]
    return ("…" if start > 0 else "") + frag + ("…" if end < len(flat) else "")


# key -> (mtime_ns, size, parsed, text_or_raw_low, tasks_low_or_uesc, msg_texts, combined_low)
_SEARCH_CACHE: dict[str, tuple[int, int, bool, str, str, list[str], str]] = {}
_SEARCH_CACHE_MAX_CHARS = 256_000


def search_sessions(home, query, limit=50):
    """Full-text search across saved sessions (title, tasks, and message bodies). Returns ranked hits."""
    terms = [w for w in (query or "").strip().lower().split() if w]
    if not terms:
        return []
    # Raw JSON substring pre-filter is lossless only when query terms don't contain JSON-escaped chars and file lacks \u escapes.
    plain_raw_terms = all('"' not in t and "\\" not in t and "/" not in t for t in terms)
    items = list_sessions(home, limit=500)
    folder = directory(home)
    hits = []
    for s in items:
        title_low = (s.get("title") or "").lower()
        score = 0
        snippet = ""
        if all(t in title_low for t in terms):
            score = 4
            snippet = s.get("title") or ""
        else:
            sid = s.get("id") or ""
            if not SAFE_ID.match(sid):
                continue
            p = folder / f"{sid}.json"
            if p.is_symlink():
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            key = str(p)
            cached = _SEARCH_CACHE.get(key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                if cached[2]:
                    tasks_text, tasks_low, msg_texts, combined_low = cached[3], cached[4], cached[5], cached[6]
                else:
                    raw_low, has_uesc = cached[3], bool(cached[4])
                    if plain_raw_terms and not has_uesc and not all(t in raw_low for t in terms):
                        continue
                    cached = None
            else:
                cached = None
            if cached is None:
                try:
                    raw = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                # Strip top-level base64 namespace blob (never searched, often >100KB) before lowercasing or caching.
                ns_idx = raw.rfind(',"namespace":"')
                if ns_idx != -1:
                    ns_end = raw.find('"', ns_idx + 14)
                    raw_scan = raw[:ns_idx] + (raw[ns_end + 1 :] if ns_end != -1 else "")
                else:
                    raw_scan = raw
                has_uesc = "\\u" in raw_scan
                raw_low = raw_scan.lower()
                # Fast pre-filter: skip json.loads() when raw JSON cannot contain all search terms, and cache raw_low.
                if plain_raw_terms and not has_uesc and not all(t in raw_low for t in terms):
                    if len(raw_low) <= _SEARCH_CACHE_MAX_CHARS:
                        if len(_SEARCH_CACHE) >= 128:
                            _SEARCH_CACHE.clear()
                        _SEARCH_CACHE[key] = (st.st_mtime_ns, st.st_size, False, raw_low, "u" if has_uesc else "", [], "")
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                raw_tasks = data.get("tasks")
                tasks_text = "\n".join(str(t) for t in raw_tasks) if isinstance(raw_tasks, list) else ""
                tasks_low = tasks_text.lower()
                msg_texts = []
                hay_parts = [title_low, tasks_low]
                raw_msgs = data.get("messages")
                for m in raw_msgs if isinstance(raw_msgs, list) else ():
                    if not isinstance(m, dict):
                        continue
                    txt = text_of(m.get("content", ""))
                    if txt:
                        msg_texts.append(txt)
                        hay_parts.append(txt.lower())
                combined_low = "\n".join(hay_parts)
                if len(combined_low) <= _SEARCH_CACHE_MAX_CHARS:
                    if len(_SEARCH_CACHE) >= 128:
                        _SEARCH_CACHE.clear()
                    _SEARCH_CACHE[key] = (st.st_mtime_ns, st.st_size, True, tasks_text, tasks_low, msg_texts, combined_low)
            if all(t in tasks_low for t in terms):
                score = 3
                snippet = _snippet(tasks_text, terms[0])
            elif all(t in combined_low for t in terms):
                score = 1
                first_match = next((txt for txt in msg_texts if any(t in txt.lower() for t in terms)), "")
                snippet = _snippet(first_match or tasks_text, terms[0])
        if score:
            hits.append(
                {
                    "id": s["id"],
                    "title": s["title"],
                    "updated_ts": s["updated_ts"],
                    "tasks_count": s["tasks_count"],
                    "model": s.get("model") or "",
                    "snippet": snippet,
                    "score": score,
                }
            )
    hits.sort(key=lambda h: (h["score"], h["updated_ts"]), reverse=True)
    return hits[:limit]


def relative_time(ts, now=None):
    delta = max(0, int((time.time() if now is None else now) - (ts or 0)))
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def preview_messages(messages, limit=120):
    """Last user request and last assistant reply as compact single-line previews."""
    last_user = last_asst = None
    for m in reversed(messages or []):
        role = m.get("role")
        txt = " ".join(text_of(m.get("content", "")).split())
        if not txt:
            continue
        if role == "assistant" and last_asst is None:
            last_asst = txt[:limit] + ("…" if len(txt) > limit else "")
        elif role == "user" and last_user is None and not txt.startswith("Output:"):
            last_user = txt[:limit] + ("…" if len(txt) > limit else "")
        if last_user and last_asst:
            break
    out = []
    if last_user:
        out.append(("you", last_user))
    if last_asst:
        out.append(("waza", last_asst))
    return out
