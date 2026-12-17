"""Model adapters. Each is called as model(system, messages) and returns a Reply.

`provider/model` picks one: anthropic/claude-opus-5-5, openai/<model> (any OpenAI-compatible
endpoint through OPENAI_BASE_URL), or mock/<file.jsonl> for offline runs. A plain function
fn(messages) -> str | Reply works too; its messages start with the system message.

Anthropic(model, api_key=, base_url=) and OpenAI(model, api_key=, base_url=) take a key of your own; without
one they use the provider's environment variables, else what was saved with `/connect` (see keys.py).
magpie/<id> is a model of the magpie gateway's catalog (see magpie.py), and <provider>/<model> a model of any
other provider connected with /connect, such as deepseek/deepseek-chat (see keys.py).

With no model named, WAZA_MODEL or the model in ~/.config/waza/config.json is used, else DEFAULT.
"""

import contextlib
import importlib.util
import io
import json
import os
import re
import threading
import time
import tokenize
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import config, keys

DEFAULT = "anthropic/claude-opus-5-5"
LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")  # reasoning effort, least to most
_LEVEL_INDEX = {lv: i for i, lv in enumerate(LEVELS)}
ANTHROPIC_LEVELS = ("low", "medium", "high", "xhigh", "max")
_LISTED_LOCK = threading.Lock()


def retries():
    """How many times the SDKs retry a failed request (rate limits, overload, dropped connections)."""
    raw = os.environ.get("WAZA_RETRIES", "").strip()
    try:
        return max(0, int(raw)) if raw else 4
    except ValueError:
        return 4


def request_timeout():
    """Seconds one model request may take; maximum-effort replies can run for many minutes."""
    raw = os.environ.get("WAZA_REQUEST_TIMEOUT", "").strip()
    try:
        val = float(raw) if raw else 1800.0
        return val if val > 0 else 1800.0
    except ValueError:
        return 1800.0


def cache_ttl():
    """Optional prompt-cache TTL from WAZA_CACHE_TTL (e.g. '1h' or '5m' for Anthropic, '24h' for OpenAI)."""
    return os.environ.get("WAZA_CACHE_TTL", "").strip().lower() or None


FENCE_END = "\n```\n"  # a stop sequence: generation ends where the first code block closes


FENCE_LINE = re.compile(r"^[ \t]*```(.*)$", re.M)
PYTHON_TAG = re.compile(r"(?:python|py)[ \t]*$")


def cut_at_fence(text):
    """Close a reply that a FENCE_END stop sequence cut inside a code block. Returns (text, whether the block is python)."""
    fences = FENCE_LINE.findall(text)
    if len(fences) % 2 == 0:
        return text, None
    return text + "\n```", bool(PYTHON_TAG.match(fences[-1]))


def max_tokens(default=None):
    """WAZA_MAX_TOKENS, the cap on output tokens per reply, else default."""
    value = (os.environ.get("WAZA_MAX_TOKENS") or "").strip()
    if not value:
        return default
    try:
        n = int(value)
        return n if n > 0 else default
    except ValueError:
        return default


def new_session(headers, session_id=None):
    if "X-Magpie-Session" in headers:
        if session_id:
            headers["X-Magpie-Session"] = str(session_id)
        else:
            from .magpie import new_session as _new_id

            headers["X-Magpie-Session"] = _new_id()


@dataclass
class Reply:
    text: str
    content: object = None  # the provider's own assistant content, sent back unchanged next turn
    usage: dict = field(default_factory=dict)  # tokens, summed over every request behind the reply
    last: dict | None = None  # the final request's tokens when there was more than one: the conversation's size
    ttft: float | None = None  # seconds from request send to first streamed delta
    gen_s: float | None = None  # seconds from first delta to stream end
    early_cut: bool = False  # True when post-fence trailing generation was cut short on stream
    stop_reason: str | None = None  # provider finish_reason / stop_reason (e.g. "max_tokens", "length", "refusal")


def _fence_prefix_len(stripped: str) -> int:
    n = 0
    while n < len(stripped) and stripped[n] == "`":
        n += 1
    return n if n >= 3 else 0


def _code_is_unterminated(src: str) -> bool:
    """Return True when a candidate python block ends inside an unclosed triple-quoted string.

    Only a triple-quoted string can legally contain a bare ``` line. A one-line string ends at its newline and an
    unclosed bracket holds no ``` line either, so neither may swallow the real closing fence. Python 3.10-3.11 report
    "EOF in multi-line string"; 3.12+ report that or "unterminated triple-quoted ... literal". Uses tokenize rather than
    compile() so SyntaxWarnings never leak to stderr and deeply nested expressions never hit RecursionError."""
    if not src.strip():
        return False
    try:
        for _ in tokenize.generate_tokens(io.StringIO(src).readline):
            pass
    except tokenize.TokenError as exc:
        msg = str(exc.args[0] if exc.args else exc).lower()
        return "multi-line string" in msg or "triple-quoted" in msg
    except Exception:
        return False
    return False


class _PythonFenceWatcher:
    """Streaming detector for the first ```python / ```py block.

    - Fires `"closed"` the exact instant the closing fence line completes (enabling speculative execution).
    - Fires `"abort"` once >abort_after non-whitespace chars follow a closed python block (cutting wasted trailing tokens).
    - Respects opening fence length (3 vs 4+ backticks) and syntax-checks closing ``` lines so triple-backticks inside
      Python string literals never falsely abort a stream or trigger truncated speculative execution.
    - Ignores non-Python fences (```json, ```bash, ```text, etc.) so final answers are never cut prematurely.
    """

    def __init__(self, abort_after: int = 24):
        self._state = "prose"  # prose | py_code | other_code | closed_py
        self._fence_len = 3
        self._line = ""
        self._code_parts: list[str] = []
        self._total = 0
        self._after_chars = 0
        self._abort_after = abort_after
        self.code: str | None = None
        self.raw = ""  # the block's code as written, before strip()
        self.fence_end_offset = 0
        self.saw_py_open = False
        self.py_open_offset = -1

    def feed(self, delta: str) -> str | None:
        if not delta:
            return None
        if self._state == "closed_py":
            self._total += len(delta)
            self._after_chars += len("".join(delta.split()))
            return "abort" if self._after_chars >= self._abort_after else None

        pos = 0
        n = len(delta)
        event: str | None = None
        while pos < n:
            nl = delta.find("\n", pos)
            if nl == -1:
                seg = delta[pos:]
                self._line += seg
                self._total += len(seg)
                break
            seg = delta[pos : nl + 1]
            self._line += seg
            self._total += len(seg)
            pos = nl + 1
            line = self._line
            self._line = ""
            stripped = line.lstrip(" \t")
            flen = _fence_prefix_len(stripped)
            if self._state == "prose":
                if flen:
                    tag = stripped[flen:].strip().lower()
                    self._fence_len = flen
                    if tag in ("python", "py"):
                        self._state = "py_code"
                        self._code_parts.clear()
                        self.saw_py_open = True
                        self.py_open_offset = self._total - len(line)
                    else:
                        self._state = "other_code"
            elif self._state == "other_code":
                if flen >= self._fence_len and not stripped[flen:].strip():
                    self._state = "prose"
            elif self._state == "py_code":
                if flen >= self._fence_len and not stripped[flen:].strip():
                    candidate = "".join(self._code_parts)
                    if flen == self._fence_len and _code_is_unterminated(candidate):
                        # Closing backticks are inside a Python string literal; stay in py_code.
                        self._code_parts.append(line)
                        continue
                    self.raw = candidate
                    self.code = candidate.strip()
                    tail_trim = len(line) - len(line.rstrip(" \t\r\n"))
                    self.fence_end_offset = self._total - tail_trim
                    self._state = "closed_py"
                    event = "closed"
                    if pos < n:
                        rem = delta[pos:]
                        self._total += len(rem)
                        self._after_chars += len("".join(rem.split()))
                        if self._after_chars >= self._abort_after:
                            return "abort"
                    break
                else:
                    self._code_parts.append(line)
        return event


# A ```python block read loosely: it ends at the next ``` anywhere. Only a fallback for python_block().
BLOCK = re.compile(r"```[ \t]*(?:python|py)[ \t]*\r?\n(.*?)```", re.S | re.I)
OPEN = re.compile(r"```[ \t]*(?:python|py)[ \t]*\r?\n", re.I)


@dataclass(frozen=True)
class PythonBlock:
    """A ```python block of a reply: its code as written and the offset just past its closing fence."""

    raw: str
    end: int

    @property
    def code(self) -> str:
        return self.raw.strip()


def python_block(text: str, pos: int = 0) -> PythonBlock | None:
    """The first ```python block in text[pos:], read exactly as _PythonFenceWatcher reads a stream, so the code a
    speculative run started is the code the agent runs. When a real top-level ```python block opened but never closed
    cleanly (e.g. an unclosed string or inline closing ```), falls back to BLOCK starting at that opening fence so
    example ```python snippets inside non-Python fences (````markdown, ```text) are never executed."""
    watcher = _PythonFenceWatcher(abort_after=1 << 62)
    watcher.feed(text[pos:] + "\n")  # the newline completes a closing fence on the last line
    if watcher.code is not None:
        return PythonBlock(watcher.raw, pos + watcher.fence_end_offset)
    if watcher.saw_py_open and watcher.py_open_offset >= 0:
        m = BLOCK.search(text, pos + watcher.py_open_offset)
        return PythonBlock(m.group(1), m.end()) if m else None
    return None


def has_unclosed_python_block(text: str, pos: int = 0) -> bool:
    """Whether text[pos:] opened a top-level ```python block that was never closed (ignoring non-Python fences)."""
    watcher = _PythonFenceWatcher(abort_after=1 << 62)
    watcher.feed(text[pos:] + "\n")
    return watcher.saw_py_open and watcher.code is None


def python_blocks(text: str) -> list[PythonBlock]:
    """Every ```python block in text, in order, each read as python_block() reads the first."""
    found, pos = [], 0
    while (block := python_block(text, pos)) is not None:
        found.append(block)
        pos = block.end
    return found


def _preconnect_client(client):
    """Warm DNS + TLS keep-alive socket for an SDK httpx client on a background thread (non-billing, best-effort)."""
    if os.environ.get("WAZA_NO_PRECONNECT", "").strip().lower() in ("1", "true", "yes"):
        return
    try:
        from urllib.parse import urlparse

        base = str(getattr(client, "base_url", "") or "")
        parsed = urlparse(base)
        host = (parsed.hostname or "").lower()
        if not host or host in ("localhost", "127.0.0.1", "::1"):
            return
        http_client = getattr(client, "_client", None)
        if http_client is not None and hasattr(http_client, "head"):
            http_client.head(f"{parsed.scheme}://{parsed.netloc}/", timeout=1.5)
    except Exception:
        pass


def chosen_spec():
    """The model the user named for every session (WAZA_MODEL, else config.json's), or None."""
    return os.environ.get("WAZA_MODEL") or config.get("model")


def default_spec():
    """The model when none is named: WAZA_MODEL, else config.json's, else DEFAULT."""
    return chosen_spec() or DEFAULT


def effort_setting(default=None):
    """The reasoning effort asked for: WAZA_EFFORT, else config.json's, else default."""
    return os.environ.get("WAZA_EFFORT") or config.get("effort") or default


def provider(spec=None):
    """The provider a model spec names (with no spec, the default model's), or None for a model object."""
    if spec is not None and not isinstance(spec, str):
        return None
    return (spec or default_spec()).partition("/")[0]


def resolve(spec=None):
    if isinstance(spec, (Anthropic, OpenAI, Mock, Function, Unconnected)):
        return spec
    if isinstance(spec, list):
        return Mock(spec)
    if callable(spec):
        return Function(spec)
    spec = spec or default_spec()
    provider, _, name = spec.partition("/")
    if provider == "anthropic":
        return Anthropic(name)
    if provider == "openai":
        return OpenAI(name)
    if provider == "magpie":
        return magpie_model(name)
    if provider != "mock":
        return provider_model(provider, name)
    return Mock(name or os.environ.get("WAZA_MOCK", ""))


def provider_model(provider, name):
    """A model of a provider connected with /connect: an OpenAI- or Anthropic-compatible service."""
    keys.check(provider)
    kwargs, source = keys.credentials(provider)
    if source is None:
        raise ValueError(f"{provider} isn't connected; /connect {provider} (or `waza connect {provider}`) adds it")
    if not name:
        raise ValueError(f"name one of its models: {provider}/<model> (/model lists them)")
    if keys.info(provider)["api"] == "anthropic":
        m = Anthropic(name, **kwargs)
    else:
        m = OpenAI(name, **kwargs)
    m.name = m.spec = f"{provider}/{name}"
    m.inherit = False  # sub-agents read the saved provider themselves
    return m


def nearest(wanted, levels):
    """wanted if levels has it, else the nearest level below, else the lowest above."""
    if wanted in levels:
        return wanted
    target = _LEVEL_INDEX[wanted]
    below = [lv for lv in levels if _LEVEL_INDEX[lv] < target]
    return max(below, key=_LEVEL_INDEX.__getitem__) if below else min(levels, key=_LEVEL_INDEX.__getitem__)


def _supported_levels(error_text):
    """The effort levels an error message lists as supported ("Supported values are: 'low', 'medium'..."), if any."""
    m = re.search(r"(?:supported values are|one of)\b(.*)", error_text, re.I | re.S)
    if not m:
        return []
    return [v for v in dict.fromkeys(re.findall(r"['\"`]([a-z]+)['\"`]", m.group(1).lower())) if v in LEVELS]


def set_effort(model, level):
    """Use this reasoning effort from the next request on; returns the level the model will be sent."""
    if level not in LEVELS:
        raise ValueError(f"no effort {level!r}; one of {', '.join(LEVELS)}")
    levels = getattr(model, "levels", None)
    if not hasattr(model, "effort") or (levels is not None and not levels):
        raise ValueError(f"{getattr(model, 'name', 'this model')} takes no reasoning effort")
    if level == "none" and isinstance(model, Anthropic):
        model.effort = None
        model.thinking = False
        return "none"
    known = [lv for lv in levels if lv in LEVELS] if levels else []
    model.effort = nearest(level, known) if known else level
    if isinstance(model, Anthropic):
        model.thinking = True
        model._effort_ok = model._fallbacks_ok = True  # asked again: try sending it again
    return model.effort


def levels_for(spec):
    """The efforts a model takes, when known without asking it: Claude's own, magpie's catalog. None when unknown."""
    provider, _, name = spec.partition("/")
    if provider == "anthropic" or (provider != "magpie" and keys.info(provider)["api"] == "anthropic"):
        return list(ANTHROPIC_LEVELS)
    if provider == "magpie":
        from . import magpie

        entry = magpie.find_cached(name)
        return magpie.levels(entry) if entry else None
    return None


_listed = {}  # provider -> its model specs, read once per process
_MODEL_CACHE_TTL = 1800.0  # 30 minutes


def _model_cache_path():
    from pathlib import Path

    return Path.home() / ".cache" / "waza" / "models_cache.json"


def _model_cache_key(provider: str) -> str:
    import hashlib

    try:
        kw, _ = keys.credentials(provider)
        base = str(kw.get("base_url") or "")
    except Exception:
        base = ""
    # Hash base_url so embedded user:pass or query tokens never leak into sandbox-readable ~/.cache/waza/models_cache.json.
    base_tag = hashlib.sha256(base.encode("utf-8")).hexdigest()[:16] if base else ""
    return f"{provider}|{base_tag}"


def _read_disk_listing(provider: str) -> list[str] | None:
    if provider == "magpie" or os.environ.get("WAZA_NO_MODEL_CACHE") == "1":
        return None
    p = _model_cache_path()
    if p.is_symlink() or not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        entry = data.get(_model_cache_key(provider)) if isinstance(data, dict) else None
        if isinstance(entry, dict) and time.time() - float(entry.get("ts") or 0) <= _MODEL_CACHE_TTL:
            specs = entry.get("specs")
            if isinstance(specs, list) and specs:
                return [str(s) for s in specs]
    except (OSError, ValueError, TypeError):
        pass
    return None


_DISK_CACHE_LOCK = threading.Lock()


def _write_disk_listing(provider: str, specs: list[str]) -> None:
    if provider == "magpie" or not specs or os.environ.get("WAZA_NO_MODEL_CACHE") == "1":
        return
    p = _model_cache_path()
    if p.is_symlink():
        return
    with _DISK_CACHE_LOCK:
        tmp_path: str | None = None
        try:
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace")) if p.is_file() else {}
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            data[_model_cache_key(provider)] = {"ts": time.time(), "specs": specs}
            import tempfile

            fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix=".models_cache.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, separators=(",", ":")))
            os.replace(tmp_path, p)
            tmp_path = None
        except OSError:
            pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass


def listing(provider, refresh=False):
    """The models a connected provider offers, as specs (`deepseek/deepseek-chat`); empty when it can't say."""
    if not refresh:
        with _LISTED_LOCK:
            if provider in _listed:
                return list(_listed[provider])
        disk = _read_disk_listing(provider)
        if disk is not None:
            with _LISTED_LOCK:
                _listed[provider] = disk
            return list(disk)
    try:
        if provider == "magpie":
            from . import magpie

            ids = [m["id"] for m in magpie.catalog(refresh=refresh)]
        elif keys.info(provider)["api"] == "anthropic":
            import anthropic

            client = anthropic.Anthropic(max_retries=0, timeout=5, **keys.credentials(provider)[0])
            ids = [m.id for m in client.models.list(limit=100)]
        else:
            import openai

            kwargs, source = keys.credentials(provider)
            if source is None and provider != "openai":
                return []
            ids = sorted(m.id for m in openai.OpenAI(max_retries=0, timeout=5, **kwargs).models.list())
    except Exception:  # not reachable, or no list to give: try again next time
        return []
    specs = [f"{provider}/{i}" for i in ids]
    with _LISTED_LOCK:
        _listed[provider] = specs
    _write_disk_listing(provider, specs)
    return list(specs)


def cached_listings():
    """Every model listed so far, without asking anyone: for completion as you type."""
    with _LISTED_LOCK:
        values = list(_listed.values())
    return [spec for specs in values for spec in specs]


def magpie_model(model_id):
    """A model of magpie's gateway: Claude models in Anthropic Messages, the rest in Chat Completions, each with the
    window, reply limit and reasoning levels the catalog gives, and its calls named as waza's."""
    from . import magpie

    if not model_id:
        raise ValueError("name a model of magpie's: magpie/<id>, such as magpie/claude/claude-opus-5-5 (waza models lists them)")
    base, key, saved = magpie.gateway()
    if magpie.hello(base) is None:
        where = "the saved gateway" if saved else "this computer"
        raise ConnectionError(f"no magpie gateway at {keys._safe_url_display(base)} ({where}); start magpie (the app or `magpie serve`)")
    entry = magpie.find(model_id)
    if entry is None and magpie.catalog():
        raise ValueError(f"magpie has no model {model_id!r}; `waza models` lists the ones it offers")
    headers = {"User-Agent": magpie.USER_AGENT}
    levels = magpie.levels(entry) if entry else None
    env_effort = effort_setting("high")
    if magpie.speaks_anthropic(model_id, entry):
        m = Anthropic(model_id, api_key=key, base_url=base, headers=headers)
        m.levels = levels
        wanted = "none" if env_effort == "none" else (magpie.effort(env_effort, entry) if entry else env_effort)
        if wanted is None:
            m.effort = None
            m.thinking = entry is None
        else:
            try:
                set_effort(m, wanted)
            except ValueError:
                m.effort = None
                m.thinking = False
    else:
        if importlib.util.find_spec("openai") is None:
            raise RuntimeError(
                f"magpie's {model_id} goes through Chat Completions, which needs the openai package: "
                "pip install openai. Its Claude models work without it."
            )
        m = OpenAI(model_id, api_key=key, base_url=f"{base}/v1", headers=headers)
        m.levels = levels
        m.effort = None if env_effort == "none" else (magpie.effort(env_effort, entry) if entry else m.effort)
    m.name = m.spec = f"magpie/{model_id}"
    m.window = (entry or {}).get("context_window") or 128_000
    m.max_out = (entry or {}).get("max_output_tokens") or None
    m.inherit = False  # sub-agents find the gateway themselves
    m.headers["X-Magpie-Session"] = magpie.new_session()
    return m


def _anthropic_cache_control(allow_ttl=True):
    cc: dict[str, Any] = {"type": "ephemeral"}
    if allow_ttl:
        ttl = cache_ttl()
        if ttl in ("5m", "1h"):
            cc["ttl"] = ttl
    return cc


def _normalize_anthropic_messages(messages, drop_thinking=False):
    """Strip internal metadata keys (e.g. _label/_bytes) from image blocks before calling Anthropic, and drop thinking
    blocks it would reject: unsigned ones always, every one when drop_thinking (history it refused to verify)."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            clean = []
            changed = False
            for b in content:
                btype = b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
                if btype in ("thinking", "redacted_thinking"):
                    signed = btype == "redacted_thinking" or (
                        b.get("signature") if isinstance(b, dict) else getattr(b, "signature", None)
                    )
                    if drop_thinking or not signed:
                        changed = True
                        continue
                if isinstance(b, dict) and btype == "image":
                    clean.append({"type": "image", "source": b.get("source")})
                    changed = True
                else:
                    clean.append(b)
            if changed and not clean:
                clean = [{"type": "text", "text": "(empty)"}]
            out.append({**m, "content": clean} if changed else m)
        else:
            out.append(m)
    return out


def _normalize_openai_messages(messages):
    """Translate canonical image blocks into OpenAI image_url blocks and drop Anthropic thinking/SDK blocks."""
    from .compact import text_of

    def _btype(b):
        return b.get("type") if isinstance(b, dict) else getattr(b, "type", None)

    out = []
    for m in messages:
        content = m.get("content")
        if not isinstance(content, list):
            out.append(m)
            continue
        if any(_btype(b) in ("thinking", "redacted_thinking") or not isinstance(b, dict) for b in content):
            out.append({**m, "content": text_of(content)})
            continue
        has_img = any(b.get("type") == "image" for b in content)
        if not has_img:
            out.append(m)
            continue
        parts = []
        for b in content:
            btype = b.get("type")
            if btype == "text":
                parts.append({"type": "text", "text": b.get("text") or ""})
            elif btype == "image":
                src = b.get("source") or {}
                if src.get("type") == "base64" and src.get("data"):
                    mt = src.get("media_type") or "image/png"
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{mt};base64,{src['data']}"}})
        out.append({**m, "content": parts})
    return out


def _mark_anthropic_msg(target, cc):
    content = target.get("content")
    if isinstance(content, str):
        if not content.strip():
            return target
        return {**target, "content": [{"type": "text", "text": content, "cache_control": cc}]}
    if isinstance(content, list) and content:
        blocks = list(content)
        for idx in range(len(blocks) - 1, -1, -1):
            blk = blocks[idx]
            if not isinstance(blk, dict) and hasattr(blk, "model_dump"):
                try:
                    blk = blk.model_dump(exclude_none=True)
                except Exception:
                    continue
            if not isinstance(blk, dict):
                continue
            btype = blk.get("type")
            if btype == "text" and not str(blk.get("text") or "").strip():
                continue  # Anthropic rejects cache_control on empty text blocks
            if btype in ("text", "tool_result", "image"):
                blocks[idx] = {**blk, "cache_control": cc}
                return {**target, "content": blocks}
    return target


def _strip_cache_control(messages):
    """Remove any explicit cache_control keys from message content blocks when block caching is disabled."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and "cache_control" in b for b in content):
            out.append({**m, "content": [{k: v for k, v in b.items() if k != "cache_control"} if isinstance(b, dict) else b for b in content]})
        else:
            out.append(m)
    return out


def _with_anthropic_breakpoints(messages, cc, include_last: bool = False):
    """Non-destructively attach cache breakpoints on stable turn boundaries so retries and re-prompts hit cache
    (system + penultimate turn, plus latest turn when top-level cache_control is disabled)."""
    if not messages:
        return messages
    indices: list[int] = []
    if len(messages) >= 4:
        indices.append(len(messages) - 3)
    if include_last:
        last_idx = len(messages) - 1
        if last_idx not in indices:
            indices.append(last_idx)
    if not indices:
        return messages
    out = list(messages)
    for idx in indices:
        out[idx] = _mark_anthropic_msg(messages[idx], cc)
    return out


class Anthropic:
    supports_stream = True
    # Models that accept server-side refusal fallbacks.
    FALLBACKS = frozenset({"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"})

    def __init__(self, model="", api_key=None, base_url=None, headers=None):
        if importlib.util.find_spec("anthropic") is None:
            raise ModuleNotFoundError("No module named 'anthropic'", name="anthropic")
        self.auth, self.source = keys.credentials("anthropic", api_key, base_url)
        self._retries = retries()
        self._timeout = request_timeout()
        self._default_headers = dict(headers) if headers else None
        self._env_fallback: dict[str, str] = {}
        if self.source == "environment":
            if os.environ.get("ANTHROPIC_API_KEY"):
                self._env_fallback["api_key"] = os.environ["ANTHROPIC_API_KEY"]
            elif os.environ.get("ANTHROPIC_AUTH_TOKEN"):
                self._env_fallback["auth_token"] = os.environ["ANTHROPIC_AUTH_TOKEN"]
            if os.environ.get("ANTHROPIC_BASE_URL"):
                self._env_fallback["base_url"] = os.environ["ANTHROPIC_BASE_URL"]
        self._anthropic: Any = None
        self._client: Any = None
        self._client_lock = threading.Lock()
        self.model = model or "claude-opus-5-5"
        self.effort: str | None = "high"
        self.levels: list[str] | tuple[str, ...] | None = ANTHROPIC_LEVELS  # efforts it takes; None: unknown, empty: none
        self.thinking = True  # adaptive thinking; off for a model that takes no reasoning levels
        wanted = effort_setting("high")
        if wanted in LEVELS:
            set_effort(self, wanted)
        self.max_out = None  # the model's reply limit, when known
        self.headers = {}  # sent with every request (X-Magpie-Session)
        self.served = None  # the model that answered, when a gateway says (X-Magpie-Model)
        self.inherit = self.source == "given"  # a saved key: sub-agents read keys.json; the environment: inherited
        self.name = self.spec = f"anthropic/{self.model}"
        self.window = 200_000 if self.model.startswith(("claude-haiku-4", "claude-3")) else 1_000_000  # context, in tokens
        self._cache_ttl_ok = True
        self._block_cache_ok = True
        self._top_cache_ok = True
        self._fallbacks_ok = True
        self._effort_ok = True
        self._history_thinking_ok = True  # False once the API refused this conversation's earlier thinking blocks

    def _ensure_client(self):
        if self._client is not None and self._anthropic is not None:
            return self._client
        with self._client_lock:
            if self._anthropic is None:
                import anthropic

                self._anthropic = anthropic
            if self._client is None:
                kw: dict[str, Any] = {**self._env_fallback, **self.auth}
                self._client = self._anthropic.Anthropic(
                    max_retries=self._retries,
                    timeout=self._timeout,
                    default_headers=self._default_headers,
                    **kw,
                )
        return self._client

    @property
    def anthropic(self):
        if self._anthropic is None:
            self._ensure_client()
        return self._anthropic

    @anthropic.setter
    def anthropic(self, value):
        self._anthropic = value

    @property
    def client(self):
        return self._ensure_client()

    @client.setter
    def client(self, value):
        self._client = value

    def warm(self):
        """Pre-import the Anthropic SDK, construct the HTTP client, and pre-warm TLS connection in the background."""
        try:
            client = self._ensure_client()
            _preconnect_client(client)
        except Exception:
            pass

    def env(self):
        """Environment variables that give a sub-agent the same key and endpoint."""
        return keys.child_env("anthropic", self.auth) if self.inherit else {}

    def new_session(self, session_id=None):
        """A new conversation: a gateway that groups requests by session sees a new one (or sticks to resumed id)."""
        new_session(self.headers, session_id=session_id)
        self._history_thinking_ok = True

    def __call__(self, system, messages, on_delta=None, on_thinking=None, on_code_ready=None, *, stop_on_code=True):
        allow_early_cut = stop_on_code and os.environ.get("WAZA_EARLY_CUT", "1").strip().lower() not in ("0", "false", "no", "off")
        t_req = time.monotonic()
        t_first: float | None = None
        early_cut = False
        cut_text = ""
        cut_content: list[dict[str, Any]] = []
        cut_usage: dict[str, int] = {}
        msg = None
        clean_msgs = _normalize_anthropic_messages(messages, drop_thinking=not getattr(self, "_history_thinking_ok", True))
        stream_retries = 0
        while True:
            cap_lock = getattr(self, "_client_lock", None) or contextlib.nullcontext()
            with cap_lock:
                used_fb = bool(self.model in self.FALLBACKS and getattr(self, "_fallbacks_ok", True))
                used_think = bool(getattr(self, "thinking", False))
                used_eff = bool(used_think and getattr(self, "effort", None) and getattr(self, "_effort_ok", True))
                used_ttl = bool(getattr(self, "_cache_ttl_ok", True))
                used_block = bool(getattr(self, "_block_cache_ok", True))
                used_top = bool(getattr(self, "_top_cache_ok", True))
                used_hist_think = bool(getattr(self, "_history_thinking_ok", True))
            extra: dict[str, Any] = {}
            if used_fb:
                extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
            if used_think:
                extra["thinking"] = {"type": "adaptive"}
            if used_eff:
                extra["output_config"] = {"effort": self.effort}
            if self.headers:
                extra["extra_headers"] = dict(self.headers)
            cc = _anthropic_cache_control(used_ttl)
            if used_block and isinstance(system, str) and system:
                sys_arg: Any = [{"type": "text", "text": system, "cache_control": cc}]
                msg_arg = _with_anthropic_breakpoints(clean_msgs, cc, include_last=not used_top)
            else:
                sys_arg = system
                msg_arg = _strip_cache_control(clean_msgs)
            call_kw = dict(extra)
            if used_top:
                call_kw["cache_control"] = cc
            t_req = time.monotonic()
            t_first = None
            early_cut = False
            watcher = _PythonFenceWatcher() if (allow_early_cut or on_code_ready is not None) else None
            code_notified = False
            text_parts: list[str] = []
            thinking_chars = 0
            completed_blocks: list[dict[str, Any]] = []
            active_block: dict[str, Any] | None = None
            start_usage: dict[str, int] = {}
            try:
                with self.client.beta.messages.stream(
                    model=self.model,
                    max_tokens=max_tokens(min(64000, self.max_out or 64000)),
                    system=sys_arg,
                    messages=msg_arg,
                    **call_kw,
                ) as stream:
                    need_events = (
                        on_delta is not None
                        or on_thinking is not None
                        or on_code_ready is not None
                        or allow_early_cut
                    )
                    if need_events and hasattr(stream, "__iter__"):
                        for ev in stream:
                            etype = getattr(ev, "type", None)
                            if etype == "message_start":
                                m_obj = getattr(ev, "message", None)
                                u_obj = getattr(m_obj, "usage", None) if m_obj is not None else None
                                if u_obj is not None:
                                    start_usage = {
                                        "in_tok": getattr(u_obj, "input_tokens", None) or 0,
                                        "cached": getattr(u_obj, "cache_read_input_tokens", None) or 0,
                                        "create": getattr(u_obj, "cache_creation_input_tokens", None) or 0,
                                    }
                            elif etype == "content_block_start":
                                cb = getattr(ev, "content_block", None)
                                ctype = getattr(cb, "type", None)
                                if ctype == "thinking":
                                    th0 = getattr(cb, "thinking", "") or ""
                                    sig0 = getattr(cb, "signature", "") or ""
                                    active_block = {
                                        "type": "thinking",
                                        "_thinking": [th0] if th0 else [],
                                        "_signature": [sig0] if sig0 else [],
                                    }
                                elif ctype == "redacted_thinking":
                                    active_block = {"type": "redacted_thinking", "data": getattr(cb, "data", "") or ""}
                                else:
                                    active_block = None
                            elif etype == "content_block_stop":
                                if active_block is not None:
                                    if active_block.get("type") == "thinking":
                                        sig_str = "".join(active_block["_signature"])
                                        if sig_str:  # Anthropic rejects unsigned thinking blocks on subsequent turns
                                            completed_blocks.append(
                                                {
                                                    "type": "thinking",
                                                    "thinking": "".join(active_block["_thinking"]),
                                                    "signature": sig_str,
                                                }
                                            )
                                    else:
                                        completed_blocks.append(active_block)
                                    active_block = None
                            elif etype == "content_block_delta":
                                d = getattr(ev, "delta", None)
                                dtype = getattr(d, "type", None)
                                if dtype == "text_delta":
                                    txt = getattr(d, "text", None)
                                    if txt:
                                        if t_first is None:
                                            t_first = time.monotonic()
                                        text_parts.append(txt)
                                        if on_delta is not None:
                                            on_delta(txt)
                                        if watcher is not None:
                                            wev = watcher.feed(txt)
                                            if wev in ("closed", "abort") and not code_notified and watcher.code:
                                                code_notified = True
                                                if on_code_ready is not None:
                                                    on_code_ready(watcher.code)
                                            if wev == "abort" and allow_early_cut and watcher.code:
                                                early_cut = True
                                                break
                                elif dtype == "thinking_delta":
                                    th = getattr(d, "thinking", None)
                                    if th:
                                        if t_first is None:
                                            t_first = time.monotonic()
                                        thinking_chars += len(th)
                                        if active_block is not None and active_block.get("type") == "thinking":
                                            active_block["_thinking"].append(th)
                                        if on_thinking is not None:
                                            on_thinking(len(th))
                                elif dtype == "signature_delta":
                                    sig = getattr(d, "signature", None)
                                    if sig and active_block is not None and active_block.get("type") == "thinking":
                                        active_block["_signature"].append(sig)
                    elif on_delta is not None:
                        text_stream = getattr(stream, "text_stream", None)
                        if text_stream is not None:
                            for chunk in text_stream:
                                if chunk:
                                    if t_first is None:
                                        t_first = time.monotonic()
                                    on_delta(chunk)
                    resp = getattr(stream, "response", None)
                    if resp is not None:
                        self.served = resp.headers.get("x-magpie-model") or self.served
                    if early_cut and watcher is not None:
                        cut_text = "".join(text_parts)[: watcher.fence_end_offset]
                        cut_content = [*completed_blocks, {"type": "text", "text": cut_text}]
                        in_tok = start_usage.get("in_tok", 0)
                        cached = start_usage.get("cached", 0)
                        create_tok = start_usage.get("create", 0)
                        out_est = max(1, (len(cut_text) + thinking_chars) // 4)
                        cut_usage = {"in": in_tok + cached + create_tok, "cached": cached, "out": out_est}
                    else:
                        msg = stream.get_final_message()
                break
            except self.anthropic.BadRequestError as e:
                said = str(e).lower()
                # An error about the history (messages.N... or invalid thinking signature) is not about what the model supports.
                in_history = re.search(r"\bmessages\.\d+", said) is not None
                has_hist_thinking = any(
                    isinstance(m.get("content"), list)
                    and any(
                        (b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) in ("thinking", "redacted_thinking")
                        for b in m["content"]
                    )
                    for m in clean_msgs
                )
                if (
                    used_hist_think
                    and "thinking" in said
                    and (in_history or ("signature" in said and has_hist_thinking))
                ):
                    with cap_lock:
                        self._history_thinking_ok = False  # e.g. signatures from another key, or stripped by a gateway
                    clean_msgs = _normalize_anthropic_messages(messages, drop_thinking=True)
                    continue
                if used_ttl and "ttl" in cc and "ttl" in said:
                    with cap_lock:
                        self._cache_ttl_ok = False
                    continue
                if used_top and "cache_control" in said:
                    with cap_lock:
                        self._top_cache_ok = False
                    continue
                if used_block and "cache_control" in said:
                    with cap_lock:
                        self._block_cache_ok = False
                    continue
                if used_fb and "fallbacks" in extra and ("fallback" in said or "beta" in said):
                    with cap_lock:
                        self._fallbacks_ok = False
                    continue
                if used_eff and "output_config" in extra and ("output_config" in said or "effort" in said):
                    with cap_lock:
                        self._effort_ok = False
                    continue
                if used_think and not in_history and ("thinking" in said or "adaptive" in said):
                    with cap_lock:
                        self.thinking = False
                    continue
                raise
            except Exception as e:
                transient = (
                    getattr(self.anthropic, "APIConnectionError", ()),
                    getattr(self.anthropic, "InternalServerError", ()),
                    getattr(self.anthropic, "APITimeoutError", ()),
                )
                transient_types = tuple(t for t in transient if isinstance(t, type))
                cls_name = type(e).__name__.lower()
                is_transient = (bool(transient_types) and isinstance(e, transient_types)) or any(
                    k in cls_name for k in ("remoteprotocolerror", "readerror", "connecterror")
                )
                if not code_notified and stream_retries < 1 and is_transient:
                    stream_retries += 1
                    if on_delta is not None:
                        on_delta(None)
                    time.sleep(0.6)
                    continue
                raise
        t_end = time.monotonic()
        ttft = (t_first - t_req) if t_first is not None else None
        gen_s = (t_end - t_first) if t_first is not None else (t_end - t_req)
        if early_cut:
            return Reply(cut_text, cut_content, cut_usage, ttft=ttft, gen_s=gen_s, early_cut=True, stop_reason="end_turn")
        assert msg is not None
        text = "".join((b.text or "") for b in msg.content if getattr(b, "type", None) == "text")
        tool_uses = [b for b in msg.content if getattr(b, "type", None) == "tool_use"]
        content: object = msg.content
        if tool_uses:
            calls = _tool_calls_markup(tool_uses)
            text = f"{text}\n{calls}" if text else calls
            content = text  # don't echo raw tool_use blocks back without matching tool_result blocks
        stop_reason = getattr(msg, "stop_reason", None)
        if stop_reason == "refusal":
            text = text or "(the model declined this request)"
        u = msg.usage
        cached = (getattr(u, "cache_read_input_tokens", None) or 0) if u is not None else 0
        in_tok = (getattr(u, "input_tokens", None) or 0) if u is not None else 0
        create_tok = (getattr(u, "cache_creation_input_tokens", None) or 0) if u is not None else 0
        out_tok = (getattr(u, "output_tokens", None) or 0) if u is not None else 0
        usage = {"in": in_tok + cached + create_tok, "cached": cached, "out": out_tok}
        return Reply(text, content, usage, ttft=ttft, gen_s=gen_s, stop_reason=stop_reason)


class OpenAI:
    supports_stream = True

    def __init__(self, model, api_key=None, base_url=None, headers=None):
        if importlib.util.find_spec("openai") is None:
            raise ModuleNotFoundError("No module named 'openai'", name="openai")
        self.auth, self.source = keys.credentials("openai", api_key, base_url)  # else OPENAI_API_KEY, OPENAI_BASE_URL
        self._retries = retries()
        self._timeout = request_timeout()
        self._default_headers = dict(headers) if headers else None
        self._env_fallback: dict[str, str] = {}
        if self.source == "environment":
            if os.environ.get("OPENAI_API_KEY"):
                self._env_fallback["api_key"] = os.environ["OPENAI_API_KEY"]
            if os.environ.get("OPENAI_BASE_URL"):
                self._env_fallback["base_url"] = os.environ["OPENAI_BASE_URL"]
        self._openai: Any = None
        self._client: Any = None
        self._client_lock = threading.Lock()
        self.model = model
        self.effort = effort_setting()  # sent as reasoning_effort only when set: not every endpoint takes it
        self.levels: list[str] | tuple[str, ...] | None = None  # unknown: any level is passed on
        self.max_out = None
        self.headers = {}  # sent with every request (X-Magpie-Session)
        self.served = None  # the model that answered, when a gateway says (X-Magpie-Model)
        self.inherit = self.source == "given"  # a saved key: sub-agents read keys.json; the environment: inherited
        self.stop = True  # end each reply where its first code block closes; off if the endpoint refuses stop sequences
        self.cache_key: str | None = f"waza-{uuid.uuid4().hex[:16]}"  # sticky KV-cache routing key (auto-disabled if refused)
        self._cache_retention_ok = True
        self._max_completion_tokens = False
        self._stream_options_ok = True
        self.name = self.spec = f"openai/{model}"
        self.window = 128_000  # unknown; WAZA_CONTEXT says otherwise

    def _ensure_client(self):
        if self._client is not None and self._openai is not None:
            return self._client
        with self._client_lock:
            if self._openai is None:
                import openai

                self._openai = openai
            if self._client is None:
                kw: dict[str, Any] = {**self._env_fallback, **self.auth}
                self._client = self._openai.OpenAI(
                    max_retries=self._retries,
                    timeout=self._timeout,
                    default_headers=self._default_headers,
                    **kw,
                )
        return self._client

    @property
    def openai(self):
        if self._openai is None:
            self._ensure_client()
        return self._openai

    @openai.setter
    def openai(self, value):
        self._openai = value

    @property
    def client(self):
        return self._ensure_client()

    @client.setter
    def client(self, value):
        self._client = value

    def warm(self):
        """Pre-import the OpenAI SDK, construct the HTTP client, and pre-warm TLS connection in the background."""
        try:
            client = self._ensure_client()
            _preconnect_client(client)
        except Exception:
            pass

    def env(self):
        """Environment variables that give a sub-agent the same key and endpoint."""
        return keys.child_env("openai", self.auth) if self.inherit else {}

    def new_session(self, session_id=None):
        """A new conversation: a gateway that groups requests by session sees a new one (or sticks to resumed id)."""
        new_session(self.headers, session_id=session_id)
        if self.cache_key is not None:
            self.cache_key = f"waza-{session_id}" if session_id else f"waza-{uuid.uuid4().hex[:16]}"

    def _extra_args(self, stop):
        extra: dict[str, Any] = {}
        if self.effort:
            extra["reasoning_effort"] = self.effort
        cap = max_tokens()
        if cap:
            extra["max_completion_tokens" if self._max_completion_tokens else "max_tokens"] = cap
        if stop:
            extra["stop"] = [FENCE_END]
        if self.cache_key:
            extra["prompt_cache_key"] = self.cache_key
        if self._cache_retention_ok and cache_ttl() == "24h":
            extra["prompt_cache_retention"] = "24h"
        if self.headers:
            extra["extra_headers"] = dict(self.headers)
        return extra

    def _create(self, messages, stop):
        extra = self._extra_args(stop)
        raw = self.client.chat.completions.with_raw_response.create(model=self.model, messages=messages, **extra)
        self.served = raw.headers.get("x-magpie-model") or self.served
        return raw.parse()

    def _stream_create(self, messages, stop, on_delta, on_thinking=None, on_code_ready=None, timing=None, allow_early_cut=True):
        from types import SimpleNamespace

        extra = self._extra_args(stop)
        extra["stream"] = True
        if self._stream_options_ok:
            extra["stream_options"] = {"include_usage": True}
        parts: list[str] = []
        tool_acc: dict[int, dict[str, list[str]]] = {}
        finish_reason = None
        usage_obj = None
        watcher = _PythonFenceWatcher() if (allow_early_cut or on_code_ready is not None) else None
        code_notified = False
        early_cut = False
        with self.client.chat.completions.with_streaming_response.create(model=self.model, messages=messages, **extra) as raw:
            self.served = raw.headers.get("x-magpie-model") or self.served
            parsed = raw.parse()
            if hasattr(parsed, "choices"):
                return parsed
            for chunk in parsed:
                u = getattr(chunk, "usage", None)
                if u is not None:
                    usage_obj = u
                choices = getattr(chunk, "choices", None)
                if not choices:
                    continue
                ch = choices[0]
                if getattr(ch, "finish_reason", None):
                    finish_reason = ch.finish_reason
                delta = getattr(ch, "delta", None)
                if delta is None:
                    continue
                rpiece = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if isinstance(rpiece, str) and rpiece:
                    if timing is not None and timing.get("first") is None:
                        timing["first"] = time.monotonic()
                    if on_thinking is not None:
                        on_thinking(len(rpiece))
                piece = getattr(delta, "content", None)
                if piece:
                    if timing is not None and timing.get("first") is None:
                        timing["first"] = time.monotonic()
                    parts.append(piece)
                    if on_delta is not None:
                        on_delta(piece)
                    if watcher is not None:
                        wev = watcher.feed(piece)
                        if wev in ("closed", "abort") and not code_notified and watcher.code:
                            code_notified = True
                            if on_code_ready is not None:
                                on_code_ready(watcher.code)
                        if wev == "abort" and allow_early_cut and watcher.code:
                            early_cut = True
                            break
                for tc in getattr(delta, "tool_calls", None) or ():
                    idx = getattr(tc, "index", 0) or 0
                    slot = tool_acc.setdefault(idx, {"name": [], "arguments": []})
                    fn = getattr(tc, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"].append(fn.name)
                        if getattr(fn, "arguments", None):
                            slot["arguments"].append(fn.arguments)
        tool_calls = [
            SimpleNamespace(function=SimpleNamespace(name="".join(v["name"]), arguments="".join(v["arguments"])))
            for _, v in sorted(tool_acc.items())
            if v["name"]
        ]
        full_text = "".join(parts)
        if early_cut and watcher is not None:
            full_text = full_text[: watcher.fence_end_offset]
        msg = SimpleNamespace(content=full_text, tool_calls=tool_calls or None)
        return SimpleNamespace(
            usage=usage_obj,
            choices=[SimpleNamespace(message=msg, finish_reason=finish_reason)],
            early_cut=early_cut,
        )

    def __call__(self, system, messages, on_delta=None, on_thinking=None, on_code_ready=None, *, stop_on_code=True):
        from .compact import text_of

        norm_messages = _normalize_openai_messages(messages)
        messages = [{"role": "system", "content": system}, *norm_messages]
        allow_early_cut = stop_on_code and os.environ.get("WAZA_EARLY_CUT", "1").strip().lower() not in ("0", "false", "no", "off")
        usage, stop = {}, (self.stop if stop_on_code else False)
        stream_ok = True
        stream_retries = 0
        while True:
            cap_lock = getattr(self, "_client_lock", None) or contextlib.nullcontext()
            with cap_lock:
                used_effort = getattr(self, "effort", None)
                used_cache_key = getattr(self, "cache_key", None)
                used_retention = bool(getattr(self, "_cache_retention_ok", False))
                used_mct = bool(getattr(self, "_max_completion_tokens", False))
                used_so = bool(getattr(self, "_stream_options_ok", False))
            t_req = time.monotonic()
            timing: dict[str, float | None] = {"first": None}
            can_stream = (
                stream_ok
                and (on_delta is not None or on_code_ready is not None)
                and hasattr(self.client.chat.completions, "with_streaming_response")
            )
            # When streaming, use _PythonFenceWatcher instead of stop=[FENCE_END] so non-Python code blocks
            # in answers never get cut off mid-stream (which used to blank the screen and retry from scratch).
            req_stop = False if can_stream else stop
            try:
                r = (
                    self._stream_create(
                        messages,
                        req_stop,
                        on_delta,
                        on_thinking=on_thinking,
                        on_code_ready=on_code_ready,
                        timing=timing,
                        allow_early_cut=allow_early_cut,
                    )
                    if can_stream
                    else self._create(messages, req_stop)
                )
            except self.openai.BadRequestError as e:
                said = str(e).lower()
                if used_effort and "reasoning_effort" in said:
                    with cap_lock:
                        if self.effort == used_effort:
                            supported = _supported_levels(said)
                            if supported and self.effort in LEVELS and self.effort not in supported:
                                self.effort = nearest(self.effort, supported)  # only the value was refused
                            else:
                                self.effort = None
                    continue
                if used_cache_key and "prompt_cache_key" in said:
                    with cap_lock:
                        self.cache_key = None
                    continue
                if used_retention and "prompt_cache_retention" in said:
                    with cap_lock:
                        self._cache_retention_ok = False
                    continue
                if not used_mct and "max_completion_tokens" in said:
                    with cap_lock:
                        self._max_completion_tokens = True
                    continue
                if used_so and "stream_options" in said:
                    with cap_lock:
                        self._stream_options_ok = False
                    continue
                if can_stream and re.search(r"\bstream\b", said):
                    stream_ok = False
                    on_delta = None
                    continue
                refused = re.search(r"\bstop\b", said) and re.search(
                    r"unsupported|not supported|unknown|unrecognized|not allowed", said
                )
                if not (req_stop and refused):
                    raise
                with cap_lock:
                    self.stop = False  # e.g. reasoning models that take no stop sequences
                stop = False
                continue
            except Exception as e:
                transient = (
                    getattr(self.openai, "APIConnectionError", ()),
                    getattr(self.openai, "InternalServerError", ()),
                    getattr(self.openai, "APITimeoutError", ()),
                )
                transient_types = tuple(t for t in transient if isinstance(t, type))
                cls_name = type(e).__name__.lower()
                is_transient = (bool(transient_types) and isinstance(e, transient_types)) or any(
                    k in cls_name for k in ("remoteprotocolerror", "readerror", "connecterror")
                )
                if can_stream and timing.get("first") is None and stream_retries < 1 and is_transient:
                    stream_retries += 1
                    if on_delta is not None:
                        on_delta(None)
                    time.sleep(0.6)
                    continue
                raise
            t_end = time.monotonic()
            t_first = timing["first"]
            ttft = (t_first - t_req) if t_first is not None else None
            gen_s = (t_end - t_first) if t_first is not None else (t_end - t_req)
            early_cut = bool(getattr(r, "early_cut", False))
            last = {}
            if r.usage:
                details = getattr(r.usage, "prompt_tokens_details", None)
                cached = getattr(details, "cached_tokens", 0) or 0
                last = {"in": r.usage.prompt_tokens or 0, "cached": cached, "out": r.usage.completion_tokens or 0}
                for k, v in last.items():
                    usage[k] = usage.get(k, 0) + v
            elif early_cut and getattr(r, "choices", None):
                out_text = r.choices[0].message.content or ""
                img_toks = sum(
                    1200
                    for m in messages
                    if isinstance(m.get("content"), list)
                    for b in m["content"]
                    if isinstance(b, dict) and b.get("type") in ("image", "image_url")
                )
                est_in = sum(len(text_of(m.get("content", ""))) for m in messages) // 4 + img_toks
                est_out = max(1, len(out_text) // 4)
                last = {"in": est_in, "cached": 0, "out": est_out}
                for k, v in last.items():
                    usage[k] = usage.get(k, 0) + v
            if not getattr(r, "choices", None):
                return Reply("", "", usage, last, ttft=ttft, gen_s=gen_s, early_cut=early_cut)
            msg = r.choices[0].message
            finish_reason = getattr(r.choices[0], "finish_reason", None)
            text = msg.content or ""
            calls = _tool_calls_markup(getattr(msg, "tool_calls", None))
            if calls:
                text = f"{text}\n{calls}" if text else calls
            if not req_stop or finish_reason == "length":
                return Reply(text, text, usage, last, ttft=ttft, gen_s=gen_s, early_cut=early_cut, stop_reason=finish_reason)
            text, python = cut_at_fence(text)
            if python is not False:  # whole, or ended where its python block closes
                return Reply(text, text, usage, last, ttft=ttft, gen_s=gen_s, stop_reason=finish_reason)
            if on_delta is not None:
                on_delta(None)
            stop = False  # cut inside a block that isn't python, like an example in an answer: ask again, uncut


def _tool_calls_markup(calls):
    """Turn structured provider tool calls into <tool_call> tags so waza's loop translates or nudges them."""
    out = []
    for call in calls or ():
        fn = getattr(call, "function", None)
        name = getattr(fn, "name", None) if fn is not None else getattr(call, "name", None)
        raw_args = getattr(fn, "arguments", None) if fn is not None else getattr(call, "input", None)
        if not name:
            continue
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args)
            except ValueError:
                args = raw_args
        else:
            args = raw_args if raw_args is not None else {}
        out.append(f"<tool_call>{json.dumps({'name': name, 'arguments': args}, ensure_ascii=False)}</tool_call>")
    return "\n".join(out)


_PREDICT_SYSTEM = (
    "Predict the single most natural short follow-up prompt the user is likely to type next in this terminal session. "
    "Match the user's language (Chinese if they wrote Chinese, English if English). "
    "Output ONLY the suggested follow-up message: one concise actionable line (under 60 characters), no quotes, no bullet, no explanation."
)


def _clean_prediction(text):
    if not text:
        return ""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if not lines:
        return ""
    line = lines[0]
    if len(line) >= 2 and line[0] == line[-1] and line[0] in ('"', "'", "`"):
        line = line[1:-1].strip()
    elif len(line) >= 2 and (line[0], line[-1]) in (("“", "”"), ("「", "」")):
        line = line[1:-1].strip()
    if line.startswith(("› ", "> ", "- ", "* ")):
        line = line[2:].strip()
    return line[:120].strip()


def _predict_excerpt(answer):
    s = str(answer or "").strip()
    if len(s) <= 1600:
        return s
    return f"{s[:400]}\n…\n{s[-1200:]}"


_FAST_MODEL_FAILED: set[tuple[str, str]] = set()


def fast_model_for(model) -> str:
    """Resolve a low-latency sibling model for background tasks (like next-prompt prediction), falling back cleanly."""
    explicit = os.environ.get("WAZA_FAST_MODEL", "").strip()
    if explicit:
        return explicit.split("/", 1)[1] if "/" in explicit else explicit
    cur = str(getattr(model, "model", "") or "")
    spec = str(getattr(model, "spec", "") or "")
    if not cur:
        return cur
    low = cur.lower()
    cand: str | None = None
    if isinstance(model, Anthropic):
        if "haiku" not in low:
            if spec.startswith("magpie/"):
                try:
                    from . import magpie

                    for entry in magpie.cached():
                        mid = str(entry.get("id") or "")
                        if "haiku" in mid.lower() and magpie.speaks_anthropic(mid, entry):
                            cand = mid
                            break
                except Exception:
                    pass
            elif spec.startswith("anthropic/") and not model.auth.get("base_url"):
                with _LISTED_LOCK:
                    ant_listed = list(_listed.get("anthropic") or ())
                haiku = next((s.split("/", 1)[1] for s in ant_listed if "haiku" in s.lower()), None)
                cand = haiku or "claude-haiku-4-5"
    elif isinstance(model, OpenAI):
        if not any(tok in low for tok in ("mini", "nano", "haiku", "flash")):
            if spec.startswith("openai/") and not model.auth.get("base_url"):
                with _LISTED_LOCK:
                    oa_listed = list(_listed.get("openai") or ())
                mini = next(
                    (s.split("/", 1)[1] for s in oa_listed if "gpt-4.1-mini" in s.lower() or "gpt-4o-mini" in s.lower()),
                    None,
                )
                cand = mini or "gpt-4o-mini"
    if cand and (spec, cand) not in _FAST_MODEL_FAILED:
        return cand
    return cur


def predict_next(model, task, answer, timeout=12.0):
    """Fast, single-shot next-prompt suggestion using a fast sibling model when available, without retries."""
    if os.environ.get("WAZA_PREDICT", "1").lower() in ("0", "false", "no", "off"):
        return ""
    if not isinstance(model, (Anthropic, OpenAI)):
        return ""
    task_s = str(task or "").strip()[:600]
    ans_s = _predict_excerpt(answer)
    if not task_s or not ans_s:
        return ""
    prompt = f"User's last message:\n{task_s}\n\nAssistant's reply:\n{ans_s}\n\nNext user message:"
    headers = {k: v for k, v in (getattr(model, "headers", None) or {}).items() if k.lower() != "x-magpie-session"}
    spec = str(getattr(model, "spec", "") or "")
    target_model = fast_model_for(model)
    try:
        if isinstance(model, Anthropic):
            client = model.client.with_options(max_retries=0, timeout=timeout)

            def _ask_ant(mid: str):
                base_kw: dict[str, Any] = {
                    "model": mid,
                    "max_tokens": 96,
                    "system": _PREDICT_SYSTEM,
                    "messages": [{"role": "user", "content": prompt}],
                }
                if headers:
                    base_kw["extra_headers"] = headers
                try:
                    return client.messages.create(thinking={"type": "disabled"}, **base_kw)
                except model.anthropic.BadRequestError:
                    return client.messages.create(**base_kw)

            try:
                msg = _ask_ant(target_model)
            except Exception:
                if target_model != model.model:
                    _FAST_MODEL_FAILED.add((spec, target_model))
                    msg = _ask_ant(model.model)
                else:
                    raise
            raw = "".join(getattr(b, "text", "") for b in msg.content if getattr(b, "type", None) == "text")
            return _clean_prediction(raw)

        client = model.client.with_options(max_retries=0, timeout=timeout)
        msgs = [{"role": "system", "content": _PREDICT_SYSTEM}, {"role": "user", "content": prompt}]
        levels = getattr(model, "levels", None)
        effort: str | None = None
        if levels:
            for lv in ("none", "minimal", "low"):
                if lv in levels:
                    effort = lv
                    break
        elif getattr(model, "effort", None):
            effort = "low"

        def _call_openai(mid, cap_key, cap_val, eff):
            kw: dict[str, Any] = {"model": mid, "messages": msgs}
            if cap_key and cap_val:
                kw[cap_key] = cap_val
            if eff:
                kw["reasoning_effort"] = eff
            if headers:
                kw["extra_headers"] = headers
            return client.chat.completions.create(**kw)

        def _ask_oa(mid: str):
            cap_key = "max_completion_tokens" if getattr(model, "_max_completion_tokens", False) else "max_tokens"
            cap_val = 256 if effort and effort != "none" else 96
            try:
                return _call_openai(mid, cap_key, cap_val, effort)
            except model.openai.BadRequestError as e:
                said = str(e).lower()
                next_cap, next_eff = cap_key, effort
                if "max_completion_tokens" in said:
                    next_cap = "max_completion_tokens"
                elif "max_tokens" in said or "max_completion" in said:
                    next_cap = None
                if "reasoning_effort" in said:
                    next_eff = None
                if (next_cap, next_eff) != (cap_key, effort):
                    cap_key, effort_local = next_cap, next_eff
                    try:
                        return _call_openai(mid, cap_key, cap_val, effort_local)
                    except model.openai.BadRequestError:
                        return _call_openai(mid, None, None, None)
                return _call_openai(mid, None, None, None)

        used_model = target_model
        try:
            r = _ask_oa(used_model)
        except Exception:
            if used_model != model.model:
                _FAST_MODEL_FAILED.add((spec, used_model))
                used_model = model.model
                r = _ask_oa(used_model)
            else:
                raise
        choice = r.choices[0] if getattr(r, "choices", None) else None
        raw = (choice.message.content or "") if choice else ""
        if not raw.strip() and choice and getattr(choice, "finish_reason", None) == "length":
            try:
                retry_cap = "max_completion_tokens" if getattr(model, "_max_completion_tokens", False) else "max_tokens"
                r = _call_openai(used_model, retry_cap, 768, effort)
                raw = (r.choices[0].message.content or "") if getattr(r, "choices", None) else ""
            except Exception:
                pass
        return _clean_prediction(raw)
    except Exception:
        return ""


class Mock:
    """Replays scripted replies: a list, or a JSONL file with one JSON string per line."""

    def __init__(self, script):
        if script == "":
            raise ValueError("the mock model needs a script: -m mock/<file.jsonl>, or set WAZA_MOCK")
        self.spec = f"mock/{script}" if isinstance(script, str) else None  # sub-agents replay the same file
        if isinstance(script, str):
            with open(script) as f:
                script = [json.loads(line) for line in f if line.strip()]
        self.replies = list(script)
        self.requests = []
        self.name = "mock"

    def __call__(self, system, messages):
        self.requests.append((system, list(messages)))
        text = self.replies.pop(0) if self.replies else "(mock script exhausted)"
        return Reply(text, text)


class Function:
    """Wraps fn(messages) -> str | Reply, where messages start with the system message."""

    def __init__(self, fn):
        self.fn = fn
        self.name = getattr(fn, "name", None) or getattr(fn, "__name__", "custom")
        self.spec = None

    def __call__(self, system, messages):
        out = self.fn([{"role": "system", "content": system}, *messages])
        return out if isinstance(out, Reply) else Reply(str(out), str(out))


class NotConnected(Exception):
    """The model's provider isn't connected, so there is nothing to ask."""


class Unconnected:
    """Stands in for a model whose provider isn't connected yet (or couldn't be reached), so that the chat can
    start and say what to do: /connect a provider, /model a model. It answers nothing until then."""

    def __init__(self, spec=None, why=None):
        self.spec = spec  # None: no model at all, since nothing is connected to give one
        self.name = spec or "none"
        self.why = why  # what went wrong when the model was tried; None when its provider just isn't connected
        self.window = 200_000

    def __call__(self, system, messages):
        raise NotConnected(self.why or (f"{provider(self.spec)} isn't connected" if self.spec else "no model"))
