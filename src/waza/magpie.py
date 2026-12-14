"""magpie (https://github.com/yetone/magpie): one local gateway in front of every plan, key and local model the user has.

`magpie/<id>` names a model of magpie's catalog: `claude/claude-opus-5-5`, `deepseek/deepseek-v4-pro`, a routing
group such as `group/daily-coding`. waza finds the gateway on this computer, or the one saved with `/connect magpie
URL`; names itself with the key `magpie-waza`, so magpie's Usage counts its calls as waza's; reads the catalog for each
model's context window, reply limit and reasoning levels; and talks to Claude models in Anthropic Messages (prompt
caching, thinking) and to the rest in OpenAI Chat Completions. Every request of one conversation carries the same
X-Magpie-Session, and each reply's X-Magpie-Model says which model actually answered.
"""

import json
import os
import threading
from pathlib import Path

from . import __version__, keys
from .models import LEVELS

PORT = 3425
APP_KEY = "magpie-waza"  # magpie names the app by the key it sends
USER_AGENT = f"waza/{__version__}"  # and by the User-Agent, when a gateway key of the user's is sent instead

_LOCK = threading.RLock()
_catalog = {}  # base URL -> the models, read once per process
_catalog_index = {}  # base URL -> (id(list), len(list), {model_id: entry})
_hello = {}
_opener = None
_port_cache = None  # (path_str, (mtime_ns, size, ino), port_or_None)


def settings_dir():
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return Path(xdg) / "magpie" if xdg else Path.home() / ".config" / "magpie"


def port():
    """The gateway's port: `port` in magpie's settings.json (read, never written), else MAGPIE_ADDR's, else 3425."""
    global _port_cache
    p = settings_dir() / "settings.json"
    try:
        st = os.stat(p)
    except OSError:
        st = None
    if st is not None:
        key = str(p)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        with _LOCK:
            hit = _port_cache is not None and _port_cache[0] == key and _port_cache[1] == sig
            cached = _port_cache[2] if hit and _port_cache is not None else None
        if not hit:
            cached = None
            try:
                value = json.loads(p.read_text()).get("port")
                if not isinstance(value, bool) and value is not None:
                    n = int(value)
                    if 1 <= n <= 65535:
                        cached = n
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            with _LOCK:
                _port_cache = (key, sig, cached)
        if cached:
            return cached
    addr = os.environ.get("MAGPIE_ADDR", "")
    tail = addr.rpartition(":")[2]
    if tail.isdigit():
        n = int(tail)
        if 1 <= n <= 65535:
            return n
    return PORT


def gateway():
    """(base URL, key, whether it was saved): the gateway saved with `/connect magpie URL`, else this computer's."""
    entry = keys.saved("magpie") or {}
    if entry.get("base_url"):  # another computer's, with one of its gateway keys
        return entry["base_url"].rstrip("/"), entry.get("key") or APP_KEY, True
    return f"http://127.0.0.1:{port()}", APP_KEY, False


def _get_opener():
    global _opener
    with _LOCK:
        if _opener is None:
            import urllib.request

            class _Stay(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs):
                    return None  # a redirect is an error: the key goes to the gateway and nowhere else

            _opener = urllib.request.build_opener(_Stay)
        return _opener


def _get(url, key=None, timeout=3.0):
    from urllib.parse import urlparse
    import urllib.request

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"unsupported gateway URL scheme: {parsed.scheme!r}")
    headers = {"User-Agent": USER_AGENT}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    with _get_opener().open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return json.loads(r.read(4_000_000))


def hello(base=None, refresh=False):
    """magpie's version when its gateway answers at base, else None."""
    base = base or gateway()[0]
    with _LOCK:
        if not refresh and base in _hello:
            return _hello[base]
    try:
        answer = _get(f"{base}/api/hello", timeout=1.0)
    except Exception:  # not running, not magpie, or not reachable
        with _LOCK:
            _hello.pop(base, None)
        return None
    if not isinstance(answer, dict) or answer.get("name") != "magpie":
        with _LOCK:
            _hello.pop(base, None)
        return None
    ver = answer.get("version") or "?"
    with _LOCK:
        _hello[base] = ver
    return ver


def installed():
    """Whether the user has magpie: its settings on this computer, or a gateway saved with `/connect magpie URL`.
    Without either, waza never looks for a gateway, so it costs nothing to those who don't use it."""
    return settings_dir().is_dir() or keys.saved("magpie") is not None


def available():
    return installed() and hello() is not None


def catalog(refresh=False):
    """The chat models magpie offers, as /v1/models gives them; empty when the gateway can't be reached."""
    if not installed():
        return []
    base, key, _ = gateway()
    with _LOCK:
        have = _catalog.get(base)
    if refresh or have is None:
        try:
            data = _get(f"{base}/v1/models", key)
            listed = data.get("data", []) if isinstance(data, dict) else []
            items = [m for m in listed if isinstance(m, dict) and isinstance(m.get("id"), str)]
            with _LOCK:
                _catalog[base] = items
            return list(items)
        except Exception:
            with _LOCK:
                return list(_catalog.get(base, []))
    return list(have)


def _index_for(base, items):
    with _LOCK:
        cached = _catalog_index.get(base)
        if cached is not None and cached[0] == id(items) and cached[1] == len(items):
            return cached[2]
        index = {m["id"]: m for m in items}
        _catalog_index[base] = (id(items), len(items), index)
        return index


def cached():
    """The catalog if it has been read already, without asking the gateway: for completion as you type."""
    base = gateway()[0]
    with _LOCK:
        return list(_catalog.get(base, []))


def find_cached(model_id):
    """O(1) lookup in the already-fetched catalog, without asking the gateway."""
    base = gateway()[0]
    with _LOCK:
        items = _catalog.get(base)
    return _index_for(base, items).get(model_id) if items else None


def find(model_id):
    items = catalog()
    if not items:
        return None
    return _index_for(gateway()[0], items).get(model_id)


def speaks_anthropic(model_id, entry=None):
    """Claude models go in Anthropic Messages, for prompt caching and thinking; the rest in Chat Completions."""
    if model_id.rsplit("/", 1)[-1].startswith("claude"):
        return True
    native = (entry or {}).get("native_endpoints")
    if not isinstance(native, list):
        return False
    return "/v1/messages" in native and "/v1/chat/completions" not in native


def levels(entry):
    """The reasoning levels a catalog entry takes, from either of the fields magpie gives them in; none when it
    doesn't reason."""
    if not entry or not entry.get("reasoning"):
        return []
    sup = entry.get("supported_reasoning_levels")
    out = [lv.get("effort") if isinstance(lv, dict) else lv for lv in sup] if isinstance(sup, list) else []
    fallback = entry.get("reasoning_levels")
    raw = out or (fallback if isinstance(fallback, list) else [])
    return [lv for lv in raw if lv in LEVELS]


def effort(wanted, entry):
    """The reasoning effort to send: wanted if the model takes it, else the nearest level below, else above.
    None when the model has no levels to pick from (or isn't known)."""
    from .models import nearest

    if not entry or not entry.get("reasoning"):
        return None
    have = levels(entry)
    if not have or wanted not in LEVELS:
        return None
    return nearest(wanted, have)


def new_session():
    import uuid

    return uuid.uuid4().hex


def status():
    """One line on the gateway waza would use."""
    base, key, saved = gateway()
    shown_base = keys._safe_url_display(base)
    version = hello(base)
    where = f"gateway {shown_base}" + (f", key {keys.mask(key)}" if saved else f", key {APP_KEY}")
    if version is None:
        return f"magpie: no gateway at {shown_base}; start magpie (the app or `magpie serve`), or `/connect magpie URL` for another computer's"
    return f"magpie: {where} (magpie {version}, {len(catalog())} models)"
