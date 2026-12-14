"""Providers you connect: an API key and endpoint per provider, saved for waza in ~/.config/waza/keys.json.

The file sits outside every project, since ./.waza can be shared through git, is readable only by you, and is
hidden from sandboxed code like the other credential stores.

anthropic and openai are reached through their SDKs, which also read their own environment variables; magpie is a
gateway (see magpie.py); every other provider is an OpenAI-compatible service, a preset such as deepseek or one you
name with its URL, and its models are named `<provider>/<model>`.

A key and its endpoint always come from the same place: a key given in Python, else the provider's environment
variables, else the saved entry, else whatever the SDK finds on its own (an `ant auth login` profile). Taking them
as a pair means a key is never sent to an endpoint that came from somewhere else.
"""

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Built in: reached through their own SDK (or gateway), with the environment variables the SDK reads.
PROVIDERS: dict[str, dict[str, Any]] = {
    "anthropic": {
        "label": "Anthropic",
        "api": "anthropic",
        "keys": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
        "env": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE"),
        "key_var": "ANTHROPIC_API_KEY",
        "url_var": "ANTHROPIC_BASE_URL",
        "url": "https://api.anthropic.com",
    },
    "openai": {
        "label": "OpenAI",
        "api": "openai",
        "keys": ("OPENAI_API_KEY",),
        "env": ("OPENAI_API_KEY", "OPENAI_BASE_URL"),
        "key_var": "OPENAI_API_KEY",
        "url_var": "OPENAI_BASE_URL",
        "url": "https://api.openai.com/v1",
    },
    "magpie": {  # this computer's gateway needs no key; one on another computer takes one of its gateway keys
        "label": "magpie gateway",
        "api": "magpie",
        "keys": (),
        "env": (),
        "url": None,
    },
}

# OpenAI-compatible services, connected by name: /connect deepseek. A key in <NAME>_API_KEY works too.
PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {"label": "DeepSeek", "url": "https://api.deepseek.com"},
    "openrouter": {"label": "OpenRouter", "url": "https://openrouter.ai/api/v1"},
    "moonshot": {"label": "Moonshot (Kimi)", "url": "https://api.moonshot.ai/v1"},
    "zhipu": {"label": "Zhipu (GLM)", "url": "https://open.bigmodel.cn/api/paas/v4"},
    "qwen": {"label": "Qwen (DashScope)", "url": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
    "groq": {"label": "Groq", "url": "https://api.groq.com/openai/v1"},
    "mistral": {"label": "Mistral", "url": "https://api.mistral.ai/v1"},
    "xai": {"label": "xAI", "url": "https://api.x.ai/v1"},
    "gemini": {"label": "Google Gemini", "url": "https://generativelanguage.googleapis.com/v1beta/openai"},
    "together": {"label": "Together", "url": "https://api.together.xyz/v1"},
    "ollama": {"label": "Ollama (this computer)", "url": "http://localhost:11434/v1", "keyless": True},
    "lmstudio": {"label": "LM Studio (this computer)", "url": "http://localhost:1234/v1", "keyless": True},
}

# Cloud sandbox services connected via /connect e2b or /connect daytona (not LLM model providers).
SANDBOX_SERVICES: dict[str, dict[str, Any]] = {
    "e2b": {"label": "E2B Cloud Sandbox", "url": "https://api.e2b.dev", "key_var": "E2B_API_KEY", "url_var": "E2B_API_URL"},
    "daytona": {
        "label": "Daytona Cloud Sandbox",
        "url": "https://app.daytona.io/api",
        "key_var": "DAYTONA_API_KEY",
        "url_var": "DAYTONA_API_URL",
    },
}

RESERVED = {"mock"}
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
DIR = ".config/waza"  # under the home directory; the sandbox hides it
LOCAL_KEY = "local"  # what a server that takes no key is sent, since the SDKs want one
_LOAD_CACHE: tuple[str, tuple[int, int, int], dict[str, dict[str, Any]]] | None = None
_LOGGED_IN_CACHE: tuple[tuple[str, ...], tuple[str, int, int] | None, bool] | None = None
_KEY_VAR_CACHE: dict[str, str] = {}
_ANTHROPIC_LOGIN_ENV = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_PROFILE",
    "ANTHROPIC_FEDERATION_RULE_ID",
    "ANTHROPIC_ORGANIZATION_ID",
    "ANTHROPIC_IDENTITY_TOKEN",
    "ANTHROPIC_IDENTITY_TOKEN_FILE",
    "ANTHROPIC_CONFIG_DIR",
)


def path():
    return Path.home() / DIR / "keys.json"


def _load_raw():
    global _LOAD_CACHE
    p = path()
    try:
        st = os.stat(p)
    except OSError:
        return {}
    key = str(p)
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    if _LOAD_CACHE is not None and _LOAD_CACHE[0] == key and _LOAD_CACHE[1] == sig:
        return _LOAD_CACHE[2]
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    parsed = {k: e for k, e in data.items() if isinstance(e, dict)}  # {} too: magpie on this computer needs nothing
    _LOAD_CACHE = (key, sig, parsed)
    return parsed


def load():
    """Every saved entry, {provider: {"key", "base_url"}}; empty when there is no file or it can't be read."""
    return {p: dict(e) for p, e in _load_raw().items()}


@contextmanager
def _locked():
    """One /connect at a time across waza sessions, so neither loses what the other saved."""
    folder = path().parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / ".keys.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _update(change):
    """Read keys.json, change it, write it back whole: a new private file under a new name each time, put in place
    at once. A file that doesn't parse is kept aside as keys.json.damaged-<time> rather than written over."""
    with _locked():
        p = path()
        if p.is_symlink():
            raise OSError(f"{p} is a symlink; waza doesn't write keys through one")
        data = {}
        if p.exists():
            try:
                data = json.loads(p.read_text())
            except ValueError:
                data = None
            if not isinstance(data, dict):
                os.replace(p, p.with_name(f"keys.json.damaged-{int(time.time())}"))
                data = {}
        result = change(data)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".keys.", suffix=".tmp")  # 0600, and never a planted path
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        global _LOAD_CACHE
        _LOAD_CACHE = None
        return result


def check(provider):
    if provider in RESERVED or not NAME.match(provider or ""):
        raise ValueError("a provider's name is lower-case letters, digits, '.', '_' or '-'")  # not repeated: it may be a key


def info(provider):
    """What waza knows of a provider: label, api ("anthropic", "openai" or "magpie"), default url, whether it needs a key."""
    if provider in PROVIDERS:
        return {"keyless": False, **PROVIDERS[provider]}
    if provider in PRESETS:
        return {"api": "openai", "keyless": False, "env": (), **PRESETS[provider]}
    if provider in SANDBOX_SERVICES:
        return {"api": "sandbox", "keyless": False, "env": (), **SANDBOX_SERVICES[provider]}
    entry = _load_raw().get(provider) or {}
    api = entry.get("api") if entry.get("api") in ("anthropic", "openai") else "openai"
    return {"label": provider, "api": api, "url": None, "keyless": False, "env": ()}


def save(provider, key, base_url=None, api=None):
    """Save a provider's key, optional custom endpoint, and optional protocol ("openai" | "anthropic")."""
    check(provider)

    def _put(data):
        rec: dict[str, Any] = {"key": key or None, "base_url": base_url or None}
        if provider not in PROVIDERS and provider not in PRESETS and provider not in SANDBOX_SERVICES:
            if api in ("anthropic", "openai"):
                rec["api"] = api
            else:
                prev_api = (data.get(provider) or {}).get("api")
                if prev_api in ("anthropic", "openai"):
                    rec["api"] = prev_api
        data[provider] = rec

    _update(_put)


def remove(provider):
    """Forget a provider. Returns whether it was saved."""
    return _update(lambda data: data.pop(provider, None) is not None)


def key_var(provider):
    """The environment variable that holds a preset's or a named provider's key: DEEPSEEK_API_KEY."""
    cached = _KEY_VAR_CACHE.get(provider)
    if cached is None:
        cached = re.sub(r"[^A-Z0-9]", "_", provider.upper()) + "_API_KEY"
        _KEY_VAR_CACHE[provider] = cached
    return cached


def environment(provider, _data=None):
    """The provider's credential variables set in the environment. anthropic's and openai's win over a saved key;
    a preset's <NAME>_API_KEY goes only to the preset's own URL; a provider you named reads none."""
    if provider in PROVIDERS:
        names = PROVIDERS[provider]["env"]
    elif provider in SANDBOX_SERVICES and not ((_load_raw() if _data is None else _data).get(provider) or {}).get("base_url"):
        names = (SANDBOX_SERVICES[provider]["key_var"],)
    elif provider in PRESETS and not ((_load_raw() if _data is None else _data).get(provider) or {}).get("base_url"):
        names = (key_var(provider),)
    else:
        names = ()
    return [v for v in names if os.environ.get(v)]


def saved(provider):
    entry = _load_raw().get(provider)
    return dict(entry) if entry is not None else None


def credentials(provider, api_key=None, base_url=None, _data=None):
    """Client arguments for the provider's SDK: the ones given, else the environment's, else the saved entry.
    For anthropic and openai the SDK reads its own variables, so none are passed. Returns (kwargs, source)."""
    if api_key or base_url:
        kwargs = {k: v for k, v in (("api_key", api_key), ("base_url", base_url)) if v}
        # Never let an explicit key inherit a different endpoint from the environment's *_BASE_URL.
        url_var = PROVIDERS.get(provider, {}).get("url_var")
        if api_key and not base_url and url_var and os.environ.get(url_var) and PROVIDERS[provider].get("url"):
            kwargs["base_url"] = PROVIDERS[provider]["url"]
        return kwargs, "given"
    data = _load_raw() if _data is None else _data
    if provider in PROVIDERS:
        if environment(provider, data):
            return {}, "environment"
        entry = data.get(provider)
        if entry:
            return {k: v for k, v in (("api_key", entry.get("key")), ("base_url", entry.get("base_url"))) if v}, "saved"
        return {}, None
    spec, entry = info(provider), data.get(provider) or {}
    url = entry.get("base_url") or spec["url"]
    env_key = os.environ.get(key_var(provider)) if environment(provider, data) else None  # only with the preset's own URL
    key = env_key or entry.get("key")
    if provider in SANDBOX_SERVICES:
        if not key:
            return {}, None
        return {"api_key": key, "base_url": url}, ("environment" if env_key else "saved")
    if not url or not (key or entry or spec["keyless"]):  # a provider nobody connected
        return {}, None
    source = "environment" if env_key else "saved" if entry else "preset"
    return {"api_key": key or LOCAL_KEY, "base_url": url}, source


def _anthropic_config_dir():
    env = os.environ.get("ANTHROPIC_CONFIG_DIR")
    if env:
        return Path(env)
    if os.name == "nt":
        base = Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else Path.home() / "AppData" / "Roaming"
        return base / "Anthropic"
    return Path.home() / ".config" / "anthropic"


def _anthropic_config_sig():
    """Return a non-None stat signature only if an Anthropic login config could actually exist, else None."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return None  # SDK step 2a: default_credentials() always returns None when ANTHROPIC_API_KEY is set
    if any(os.environ.get(v) for v in _ANTHROPIC_LOGIN_ENV[:-2]):
        return ("env", 1, 0)
    cfg = _anthropic_config_dir()
    active = cfg / "active_config"
    active_sig = None
    try:
        st = os.stat(active)
        active_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        pass
    token_file = os.environ.get("ANTHROPIC_IDENTITY_TOKEN_FILE")
    token_sig = None
    if token_file:
        try:
            tst = os.stat(token_file)
            token_sig = (tst.st_mtime_ns, tst.st_size)
        except OSError:
            pass
    configs = cfg / "configs"
    latest = 0
    count = 0
    dir_mtime = 0
    try:
        with os.scandir(configs) as it:
            for entry in it:
                count += 1
                try:
                    latest = max(latest, entry.stat().st_mtime_ns)
                except OSError:
                    pass
        dir_mtime = os.stat(configs).st_mtime_ns
    except OSError:
        pass
    if active_sig is not None or count > 0 or token_sig is not None:
        return (str(cfg), active_sig, max(dir_mtime, latest), count, token_sig)
    return None


def logged_in():
    """Whether the anthropic SDK finds credentials of its own, such as an `ant auth login` profile."""
    global _LOGGED_IN_CACHE
    sig = _anthropic_config_sig()
    if sig is None:
        return False
    env_sig = tuple(os.environ.get(v, "") for v in _ANTHROPIC_LOGIN_ENV)
    if _LOGGED_IN_CACHE is not None and _LOGGED_IN_CACHE[0] == env_sig and _LOGGED_IN_CACHE[1] == sig:
        return _LOGGED_IN_CACHE[2]
    try:
        from anthropic.lib.credentials import default_credentials

        res = default_credentials() is not None
    except Exception:
        res = False
    _LOGGED_IN_CACHE = (env_sig, sig, res)
    return res


def missing(provider, _data=None):
    """True when waza can't reach the provider: no variables, nothing saved, no login. magpie is used only once
    connected with /connect magpie; whether its gateway answers is checked on use."""
    if provider in RESERVED:
        return False
    data = _load_raw() if _data is None else _data
    if provider == "magpie":
        return provider not in data
    if provider in PROVIDERS:
        if environment(provider, data) or data.get(provider):
            return False
        return not (provider == "anthropic" and logged_in())
    return credentials(provider, _data=data)[1] is None


def connected():
    """The providers waza can use now, built in first, then the saved ones in the order they were added."""
    data = _load_raw()
    names = [p for p in ("anthropic", "openai", "magpie") if not missing(p, data)]
    seen = set(names)
    for p in data:
        if p not in seen and p not in PROVIDERS and p not in SANDBOX_SERVICES and not missing(p, data):
            names.append(p)
            seen.add(p)
    for p in PRESETS:
        if p not in seen and os.environ.get(key_var(p)):
            names.append(p)
            seen.add(p)
    return names


def child_env(provider, kwargs):
    """Environment variables that hand client arguments to a sub-agent, which reads them as its own environment."""
    spec = PROVIDERS.get(provider, {})
    env = {}
    if kwargs.get("api_key") and spec.get("key_var"):
        env[spec["key_var"]] = kwargs["api_key"]
    if kwargs.get("base_url") and spec.get("url_var"):
        env[spec["url_var"]] = kwargs["base_url"]
    return env


def mask(key):
    """Enough of a key to tell it from another, never much of it: 7 and 4 characters of a long one, 3 and 2 of a
    shorter one."""
    if len(key) >= 40:
        return f"{key[:7]}…{key[-4:]}"
    return f"{key[:3]}…{key[-2:]}" if len(key) >= 16 else "…"


def _safe_url_display(url: str | None) -> str:
    """Display a URL without leaking embedded user:pass credentials or query tokens."""
    if not url:
        return ""
    from urllib.parse import urlparse

    p = urlparse(url)
    if not p.scheme or not p.hostname:
        return url
    try:
        port = p.port
    except ValueError:
        port = None
    host = f"{p.hostname}:{port}" if port else p.hostname
    return f"{p.scheme}://{host}{p.path}"


def status(provider):
    """One line on how waza reaches the provider."""
    if provider == "magpie":
        from . import magpie

        return magpie.status()
    spec, entry, env = info(provider), saved(provider), environment(provider)
    if provider in PROVIDERS and env:
        names = [v for v in env if v in spec["keys"]]
        line = f"{provider}: from the environment ({', '.join(env)})"
        if names:
            line += f", key {mask(os.environ[names[0]])}"
        return line + ("; the saved key is not used while these are set" if entry else "")
    kwargs, source = credentials(provider) if provider not in PROVIDERS else ({}, None)
    if entry or source:
        key = (entry or {}).get("key") if provider in PROVIDERS else kwargs.get("api_key")
        url = (entry or {}).get("base_url") or spec["url"] if provider in PROVIDERS else kwargs.get("base_url")
        shown = "no key" if not key or key == LOCAL_KEY else f"key {mask(key)}"
        where = f" from {key_var(provider)}" if source == "environment" else ""
        proto = " (anthropic)" if (entry or {}).get("api") == "anthropic" and provider not in PROVIDERS else ""
        return f"{provider}: {shown}{where}, endpoint {_safe_url_display(url)}{proto}"
    if provider == "anthropic" and logged_in():
        return f"{provider}: the anthropic SDK's own login (ant auth login)"
    return f"{provider}: not connected; /connect {provider}"


def looks_like_url(text):
    from urllib.parse import urlparse

    if "://" not in text:
        return False
    p = urlparse(text.strip())
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        return False
    try:
        _ = p.port
    except ValueError:
        return False
    return True


def summary(provider):
    """A few words on how a connected provider is reached, for a list: $ANTHROPIC_API_KEY, sk-ant…abcd, a URL."""
    if provider == "magpie":
        from . import magpie

        base, _, remote = magpie.gateway()
        return _safe_url_display(base) if remote else "this computer's gateway"
    env = environment(provider)
    if env:
        return "$" + env[0]
    entry = saved(provider) or {}
    base_url = entry.get("base_url")
    proto = " · anthropic" if entry.get("api") == "anthropic" and provider not in PROVIDERS else ""
    if entry.get("key"):
        if base_url:
            from urllib.parse import urlparse

            parsed = urlparse(base_url)
            try:
                port = parsed.port
            except ValueError:
                port = None
            host = (f"{parsed.hostname}:{port}" if port else parsed.hostname) if parsed.hostname else _safe_url_display(base_url)
            return f"{mask(entry['key'])} · {host}{proto}"
        return mask(entry["key"])
    if provider == "anthropic" and logged_in():
        return "ant auth login"
    return _safe_url_display(base_url or info(provider)["url"] or "") + proto
