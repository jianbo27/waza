"""Cloud sandbox backends (E2B and Daytona) implementing waza's persistent Python Session protocol.

Lazy-loaded only when a cloud sandbox provider (`e2b` or `daytona`) is selected — zero startup cost
and zero mandatory dependencies for local OS sandbox users.

Security:
  - Credentials come from E2B_API_KEY / DAYTONA_API_KEY or ~/.config/waza/keys.json (0600).
  - Workspace sync skips credential files (.env, *.pem, *.key) and VCS/build dirs.
  - Cloud sandboxes are always destroyed on close() and via an atexit safety net.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import importlib
import importlib.util
import inspect
import json
import os
import secrets
import tempfile
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from . import keys
from .toolbox import Toolbox, clock, render

CLOUD_PROVIDERS = ("e2b", "daytona")

_SKIP_SYNC_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".nsh",
        ".waza",
        "dist",
        "build",
        "target",
    }
)
_SENSITIVE_SYNC_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".env.development",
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
_SENSITIVE_SYNC_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})
_MAX_SYNC_FILE_BYTES = 2 * 1024 * 1024
_MAX_SYNC_TOTAL_BYTES = 15 * 1024 * 1024
_MAX_SYNC_FILES = 200

_LIVE_SESSIONS: weakref.WeakSet[Any] = weakref.WeakSet()


def _cleanup_live_sessions():
    for sess in list(_LIVE_SESSIONS):
        try:
            sess.close()
        except Exception:
            pass


atexit.register(_cleanup_live_sessions)


def _sdk_installed(provider: str) -> bool:
    if provider == "e2b":
        return importlib.util.find_spec("e2b_code_interpreter") is not None
    if provider == "daytona":
        return importlib.util.find_spec("daytona") is not None
    return False


def _resolve_credentials(provider: str, policy=None) -> tuple[str | None, str | None, str | None]:
    """Return (api_key, api_url, target) from env vars, saved keys.json, and Policy overrides."""
    policy_url = (getattr(policy, "api_url", "") or "").strip()
    if provider == "e2b":
        env_key = os.environ.get("E2B_API_KEY", "").strip()
        env_url = os.environ.get("E2B_API_URL", "").strip()
        creds, _ = keys.credentials("e2b")
        if env_key:
            return env_key, policy_url or env_url or None, None
        api_key = str(creds.get("api_key") or "").strip() or None
        api_url = policy_url or env_url or str(creds.get("base_url") or "").strip() or None
        return api_key, api_url, None
    if provider == "daytona":
        env_key = os.environ.get("DAYTONA_API_KEY", "").strip()
        env_url = os.environ.get("DAYTONA_API_URL", "").strip()
        env_target = os.environ.get("DAYTONA_TARGET", "").strip()
        target = (getattr(policy, "target", "") or "").strip() or env_target or None
        creds, _ = keys.credentials("daytona")
        if env_key:
            return env_key, policy_url or env_url or None, target
        api_key = str(creds.get("api_key") or "").strip() or None
        api_url = policy_url or env_url or str(creds.get("base_url") or "").strip() or None
        return api_key, api_url, target
    return None, None, None


def provider_status(provider: str) -> dict[str, Any]:
    """Fast, zero-import readiness check for `/sandbox` picker and `/doctor`."""
    sdk_ok = _sdk_installed(provider)
    api_key, api_url, target = _resolve_credentials(provider)
    key_ok = bool(api_key)
    pkg = "e2b-code-interpreter" if provider == "e2b" else "daytona"
    env_var = "E2B_API_KEY" if provider == "e2b" else "DAYTONA_API_KEY"
    if sdk_ok and key_ok:
        summary = "ready"
    elif not sdk_ok and not key_ok:
        summary = f"pip install {pkg} & /connect {provider}"
    elif not sdk_ok:
        summary = f"install {pkg} (uv pip install waza[{provider}])"
    else:
        summary = f"set {env_var} or /connect {provider}"
    return {
        "provider": provider,
        "sdk": sdk_ok,
        "key": key_ok,
        "api_url": api_url,
        "target": target,
        "ready": sdk_ok and key_ok,
        "summary": summary,
    }


def _filter_kwargs(callable_obj, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Keep only keyword arguments accepted by `callable_obj` (handles SDK minor version drift)."""
    clean = {k: v for k, v in kwargs.items() if v is not None and v != ""}
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return clean
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return clean
    return {k: v for k, v in clean.items() if k in params}


def _extract_execution_text(res: Any) -> tuple[str, str]:
    """Normalize E2B / Daytona execution result objects into (stdout_text, error_text)."""
    if res is None:
        return "", ""
    if isinstance(res, str):
        return res, ""
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    logs = getattr(res, "logs", None)
    if logs is not None:
        so = getattr(logs, "stdout", None)
        se = getattr(logs, "stderr", None)
        if isinstance(so, list):
            stdout_parts.extend(str(x) for x in so)
        elif isinstance(so, str) and so:
            stdout_parts.append(so)
        if isinstance(se, list):
            stderr_parts.extend(str(x) for x in se)
        elif isinstance(se, str) and se:
            stderr_parts.append(se)
    so_direct = getattr(res, "stdout", None)
    if isinstance(so_direct, str) and so_direct and not stdout_parts:
        stdout_parts.append(so_direct)
    se_direct = getattr(res, "stderr", None)
    if isinstance(se_direct, str) and se_direct and not stderr_parts:
        stderr_parts.append(se_direct)
    res_val = getattr(res, "result", None)
    if isinstance(res_val, str) and res_val and not stdout_parts:
        stdout_parts.append(res_val)
    text_val = getattr(res, "text", None)
    if isinstance(text_val, str) and text_val and not stdout_parts:
        stdout_parts.append(text_val)
    err = getattr(res, "error", None)
    err_text = ""
    if err is not None:
        if isinstance(err, str):
            err_text = err
        else:
            tb = getattr(err, "traceback", None)
            if tb:
                err_text = str(tb)
            else:
                name = getattr(err, "name", "")
                val = getattr(err, "value", "")
                err_text = f"{name}: {val}".strip(": ") or str(err)
    combined_out = "".join(stdout_parts)
    if stderr_parts:
        err_stream = "".join(stderr_parts)
        if err_stream and err_stream not in combined_out:
            combined_out = combined_out + ("\n" if combined_out and not combined_out.endswith("\n") else "") + err_stream
    return combined_out, err_text


class _E2BDriver:
    """Thin adapter over `e2b_code_interpreter.Sandbox`."""

    name = "e2b"
    remote_workdir = "/home/user"

    def __init__(self, policy, timeout: int = 600):
        try:
            mod = importlib.import_module("e2b_code_interpreter")
            Sandbox = mod.Sandbox
        except ImportError as e:
            raise RuntimeError(
                "E2B SDK is not installed. Install with: uv pip install e2b-code-interpreter (or waza[e2b])"
            ) from e
        api_key, api_url, _ = _resolve_credentials("e2b", policy)
        if not api_key:
            raise RuntimeError("E2B API key not configured. Set E2B_API_KEY or run /connect e2b.")
        template = (getattr(policy, "template", "") or "").strip() or os.environ.get("WAZA_E2B_TEMPLATE", "").strip() or None
        sbx_timeout = max(300, int(timeout or 600))
        create_fn = getattr(Sandbox, "create", None)
        if callable(create_fn):
            kw = _filter_kwargs(create_fn, {"template": template, "api_key": api_key, "api_url": api_url, "timeout": sbx_timeout})
            self._sbx = create_fn(**kw)
        else:
            kw = _filter_kwargs(Sandbox, {"template": template, "api_key": api_key, "api_url": api_url, "timeout": sbx_timeout})
            self._sbx = Sandbox(**kw)
        self.sandbox_id = str(getattr(self._sbx, "sandbox_id", "") or getattr(self._sbx, "id", "") or "e2b")

    def exec_python(self, code: str, timeout: int = 600) -> tuple[str, str]:
        sbx = self._sbx
        if sbx is None:
            raise RuntimeError("E2B sandbox is closed")
        run_fn = sbx.run_code
        kw = _filter_kwargs(run_fn, {"timeout": timeout, "request_timeout": timeout + 30})
        res = run_fn(code, **kw)
        return _extract_execution_text(res)

    def upload_bytes(self, remote_path: str, data: bytes) -> None:
        sbx = self._sbx
        if sbx is None:
            raise RuntimeError("E2B sandbox is closed")
        sbx.files.write(remote_path, data)

    def download_bytes(self, remote_path: str) -> bytes:
        sbx = self._sbx
        if sbx is None:
            raise RuntimeError("E2B sandbox is closed")
        read_fn = sbx.files.read
        kw = _filter_kwargs(read_fn, {"format": "bytes"})
        out = read_fn(remote_path, **kw)
        if isinstance(out, (bytes, bytearray)):
            return bytes(out)
        return str(out).encode("utf-8")

    def close(self) -> None:
        sbx = getattr(self, "_sbx", None)
        if sbx is None:
            return
        self._sbx = None
        for method in ("kill", "close"):
            fn = getattr(sbx, method, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                return


class _DaytonaDriver:
    """Thin adapter over the Daytona Python SDK (supports v2, v0 namespace, and stateful code_interpreter)."""

    name = "daytona"
    remote_workdir = "/home/daytona"

    def __init__(self, policy, timeout: int = 600):
        try:
            daytona_mod = importlib.import_module("daytona")
        except ImportError as e:
            raise RuntimeError("Daytona SDK is not installed. Install with: uv pip install daytona (or waza[daytona])") from e
        api_key, api_url, target = _resolve_credentials("daytona", policy)
        if not api_key:
            raise RuntimeError("Daytona API key not configured. Set DAYTONA_API_KEY or run /connect daytona.")
        Daytona = daytona_mod.Daytona
        DaytonaConfig = getattr(daytona_mod, "DaytonaConfig", None)
        if DaytonaConfig is not None:
            cfg_kw = _filter_kwargs(DaytonaConfig, {"api_key": api_key, "api_url": api_url, "server_url": api_url, "target": target})
            self._client = Daytona(DaytonaConfig(**cfg_kw))
        else:
            cli_kw = _filter_kwargs(Daytona, {"api_key": api_key, "api_url": api_url, "target": target})
            self._client = Daytona(**cli_kw)

        self._api = getattr(self._client, "v0", None) if not callable(getattr(self._client, "create", None)) else self._client
        if self._api is None or not callable(getattr(self._api, "create", None)):
            raise RuntimeError("Daytona SDK client does not expose create()")
        create_fn = self._api.create
        template = (
            (getattr(policy, "template", "") or "").strip()
            or os.environ.get("WAZA_DAYTONA_SNAPSHOT", "").strip()
            or os.environ.get("WAZA_SANDBOX_TEMPLATE", "").strip()
            or None
        )
        create_kw: dict[str, Any] = {}
        if template:
            params_cls = getattr(daytona_mod, "CreateSandboxFromSnapshotParams", None) or getattr(
                daytona_mod, "CreateSandboxParams", None
            )
            if params_cls is not None:
                p_kw = _filter_kwargs(params_cls, {"snapshot": template, "image": template, "language": "python"})
                if p_kw:
                    create_kw["params"] = params_cls(**p_kw)
            else:
                create_kw = _filter_kwargs(create_fn, {"snapshot": template, "image": template, "language": "python"})
        self._sbx = create_fn(**_filter_kwargs(create_fn, create_kw)) if create_kw else create_fn()
        self.sandbox_id = str(getattr(self._sbx, "id", "") or getattr(self._sbx, "sandbox_id", "") or "daytona")
        self._ctx = None
        ci = getattr(self._sbx, "code_interpreter", None)
        if ci is not None and callable(getattr(ci, "create_context", None)):
            try:
                self._ctx = ci.create_context()
            except Exception:
                self._ctx = None
        get_dir = getattr(self._sbx, "get_user_root_dir", None)
        if callable(get_dir):
            try:
                root = get_dir()
                if isinstance(root, str) and root:
                    self.remote_workdir = root
            except Exception:
                pass

    def exec_python(self, code: str, timeout: int = 600) -> tuple[str, str]:
        ci = getattr(self._sbx, "code_interpreter", None)
        if ci is not None and callable(getattr(ci, "run_code", None)):
            kw = _filter_kwargs(ci.run_code, {"context": self._ctx, "timeout": timeout})
            res = ci.run_code(code, **kw)
            return _extract_execution_text(res)
        proc = getattr(self._sbx, "process", None)
        if proc is not None and callable(getattr(proc, "code_run", None)):
            kw = _filter_kwargs(proc.code_run, {"timeout": timeout})
            res = proc.code_run(code, **kw)
            return _extract_execution_text(res)
        raise RuntimeError("Daytona sandbox does not expose code_interpreter.run_code or process.code_run")

    def upload_bytes(self, remote_path: str, data: bytes) -> None:
        fs = getattr(self._sbx, "fs", None)
        if fs is None:
            raise RuntimeError("Daytona sandbox does not expose fs")
        upload_fn = getattr(fs, "upload_file", None)
        if not callable(upload_fn):
            raise RuntimeError("Daytona sandbox fs does not expose upload_file")
        try:
            upload_fn(data, remote_path)
            return
        except TypeError:
            pass
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name
        try:
            upload_fn(tmp_path, remote_path)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def download_bytes(self, remote_path: str) -> bytes:
        fs = getattr(self._sbx, "fs", None)
        if fs is None or not callable(getattr(fs, "download_file", None)):
            raise RuntimeError("Daytona sandbox does not expose fs.download_file")
        out = fs.download_file(remote_path)
        if isinstance(out, (bytes, bytearray)):
            return bytes(out)
        return str(out).encode("utf-8")

    def close(self) -> None:
        sbx = getattr(self, "_sbx", None)
        if sbx is None:
            return
        self._sbx = None
        for target in (self._api, self._client, sbx):
            if target is None:
                continue
            for method in ("delete", "remove", "stop"):
                fn = getattr(target, method, None)
                if callable(fn):
                    try:
                        if target is sbx:
                            fn()
                        else:
                            fn(sbx)
                        return
                    except Exception:
                        pass


_REMOTE_BOOTSTRAP = r'''
import ast as __ast
import base64 as __b64
import fnmatch as __fnmatch
import importlib as __importlib
import inspect as __inspect
import io as __io
import json as __json
import os as __os
import pickle as __pickle
import re as __re
import subprocess as __subprocess
import sys as __sys
import textwrap as __textwrap
import traceback as __tb
import types as __types
from contextlib import redirect_stdout as __red_out, redirect_stderr as __red_err
from pathlib import Path as __Path

__WAZA_SENTINEL__ = "__SENTINEL__"
__WAZA_ANSI__ = __re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
__WAZA_SKIP__ = frozenset({".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "target"})


class __WazaSubmit(BaseException):
    def __init__(self, value):
        self.value = value


def __waza_clean(text):
    if not text:
        return ""
    if "\x1b" in text:
        text = __WAZA_ANSI__.sub("", text)
    if "\r" in text:
        text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    out = []
    prev = None
    rep = 0
    for ln in lines:
        if "\r" in ln:
            parts = ln.split("\r")
            ln = next((p for p in reversed(parts) if p), "")
        if ln and ln == prev:
            rep += 1
        else:
            if rep >= 4 and prev is not None:
                out.append(f"… (repeated {rep - 1} more times)")
            elif rep > 1 and prev is not None:
                out.extend([prev] * (rep - 1))
            rep = 1
            prev = ln
            out.append(ln)
    if rep >= 4 and prev is not None:
        out.append(f"… (repeated {rep - 1} more times)")
    elif rep > 1 and prev is not None:
        out.extend([prev] * (rep - 1))
    return "\n".join(out)


def __waza_clip(text, limit=10000):
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n... ({len(text) - limit} chars omitted) ...\n" + text[-half:]


def __waza_sh(cmd, timeout=600, raw=False):
    """Run a shell command inside the cloud sandbox; returns output (non-zero exit appended)."""
    try:
        p = __subprocess.run(cmd, shell=True, stdout=__subprocess.PIPE, stderr=__subprocess.STDOUT, text=True, timeout=timeout)
        out = p.stdout if raw else __waza_clean(p.stdout)
        if p.returncode != 0:
            out = (out + f"\n[exit {p.returncode}]").lstrip("\n")
        return out
    except __subprocess.TimeoutExpired as e:
        part = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return (part + f"\n[timed out after {timeout}s]").lstrip("\n")


def __waza_read(path, start=1, lines=400):
    """Read lines of a file with line numbers."""
    p = __Path(path)
    all_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    s = max(1, int(start))
    chunk = all_lines[s - 1 : s - 1 + int(lines)]
    body = "\n".join(f"{s + i:4d}: {ln}" for i, ln in enumerate(chunk))
    if s - 1 + len(chunk) < len(all_lines):
        body += f"\n... ({len(all_lines) - (s - 1 + len(chunk))} more lines)"
    return body


def __waza_edit(path, old, new, count=1):
    """Replace exact substring `old` with `new` in `path`."""
    p = __Path(path)
    src = p.read_text(encoding="utf-8")
    n = src.count(old)
    if n == 0:
        raise ValueError(f"{path}: target text not found")
    if count == 1 and n > 1:
        raise ValueError(f"{path}: target text appears {n} times; pass more context or count={n}")
    updated = src.replace(old, new, count if count and count > 0 else n)
    p.write_text(updated, encoding="utf-8")
    return f"edited {path} ({min(n, count) if count and count > 0 else n} replacement(s))"


def __waza_read_many(paths, start=1, lines=200):
    """Read several files in one call."""
    out = []
    for path in paths:
        try:
            out.append(f"=== {path} ===\n{__waza_read(path, start=start, lines=lines)}")
        except Exception as e:
            out.append(f"=== {path} ===\n[error: {type(e).__name__}: {e}]")
    return "\n\n".join(out)


def __waza_find_files(pattern="*", path=".", max_results=200):
    """Find files matching glob pattern under path."""
    root = __Path(path)
    hits = []
    for dirpath, dirnames, filenames in __os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in __WAZA_SKIP__)
        for fn in sorted(filenames):
            rel = __os.path.relpath(__os.path.join(dirpath, fn), root)
            if __fnmatch.fnmatch(fn, pattern) or __fnmatch.fnmatch(rel, pattern):
                hits.append(rel)
                if len(hits) >= max_results:
                    return hits
    return hits


def __waza_grep(pattern, path=".", glob=None, ignore_case=False, max_results=60, context=0):
    """Search files under path for regex pattern."""
    rx = __re.compile(pattern, __re.I if ignore_case else 0)
    root = __Path(path)
    targets = [root] if root.is_file() else [root / r for r in __waza_find_files(glob or "*", path=str(root), max_results=2000)]
    hits = []
    for fp in targets:
        try:
            raw = fp.read_bytes()
            if b"\x00" in raw[:4096]:
                continue
            lns = raw.decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        rel = str(fp) if root.is_file() else __os.path.relpath(fp, root)
        for i, ln in enumerate(lns):
            if rx.search(ln):
                hits.append(f"{rel}:{i + 1}: {ln}")
                if len(hits) >= max_results:
                    return "\n".join(hits)
    return "\n".join(hits) if hits else "(no matches)"


def __waza_edit_many(edits):
    """Apply multiple file edits atomically."""
    staged = {}
    for item in edits:
        path = item["path"] if isinstance(item, dict) else item[0]
        old = item["old"] if isinstance(item, dict) else item[1]
        new = item["new"] if isinstance(item, dict) else item[2]
        count = item.get("count", 1) if isinstance(item, dict) else (item[3] if len(item) > 3 else 1)
        src = staged[path] if path in staged else __Path(path).read_text(encoding="utf-8")
        n = src.count(old)
        if n == 0:
            raise ValueError(f"{path}: target text not found")
        if count == 1 and n > 1:
            raise ValueError(f"{path}: target appears {n} times")
        staged[path] = src.replace(old, new, count if count and count > 0 else n)
    for path, content in staged.items():
        __Path(path).write_text(content, encoding="utf-8")
    return f"edited {len(staged)} file(s): {', '.join(staged)}"


def __waza_submit(value=None):
    raise __WazaSubmit(value)


__WAZA_NS__ = {}
__WAZA_SOURCES__ = {}
__WAZA_TOOLS__ = {}
__WAZA_PENDING_MADE__ = []
__WAZA_USED_TOOLS__ = []
__WAZA_FAILED_TOOLS__ = []
__WAZA_TRANSCRIPT__ = []


def __waza_wrap_tool(name, fn):
    def _wrapped(*args, **kwargs):
        try:
            res = fn(*args, **kwargs)
            __WAZA_USED_TOOLS__.append(name)
            return res
        except Exception:
            __WAZA_FAILED_TOOLS__.append(name)
            raise
    _wrapped.__name__ = name
    _wrapped.__doc__ = getattr(fn, "__doc__", None)
    return _wrapped


def __waza_tool_env():
    env = dict(__WAZA_BUILTINS__)
    for tname in __WAZA_TOOLS__:
        if tname in __WAZA_NS__:
            env[tname] = __WAZA_NS__[tname]
    return env


def __waza_load_tool(name, source):
    ns = __waza_tool_env()
    exec(compile(source, f"<tool:{name}>", "exec"), ns)
    fn = ns.get(name)
    if callable(fn):
        __WAZA_TOOLS__[name] = source
        __WAZA_NS__[name] = __waza_wrap_tool(name, fn)


def __waza_make_tool(fn, test, force=False, new=False):
    if not callable(fn):
        raise TypeError("make_tool expects a function as its first argument")
    name = fn.__name__
    fn_src = __WAZA_SOURCES__.get(name)
    if not fn_src:
        fn_src = __textwrap.dedent(__inspect.getsource(fn))
    if callable(test):
        t_src = __WAZA_SOURCES__.get(test.__name__) or __textwrap.dedent(__inspect.getsource(test))
        test_code = t_src + f"\n{test.__name__}()\n"
    else:
        test_code = __textwrap.dedent(str(test))
    isolated = __waza_tool_env()
    exec(compile(fn_src, f"<tool:{name}>", "exec"), isolated)
    exec(compile(test_code, f"<test:{name}>", "exec"), isolated)
    __WAZA_TOOLS__[name] = fn_src
    __WAZA_NS__[name] = __waza_wrap_tool(name, isolated[name])
    __WAZA_PENDING_MADE__.append({"name": name, "source": fn_src, "test": test_code, "force": bool(force), "new": bool(new)})
    return f"kept {name} as a tool (tests pass)"


def __waza_find_tools(query=""):
    q = (query or "").strip().lower()
    hits = []
    for name, src in __WAZA_TOOLS__.items():
        first = src.splitlines()[0] if src else name
        if not q or q in name.lower() or q in src.lower():
            hits.append(f"{name}: {first}")
    return "\n".join(hits) if hits else "no matching tools"


__WAZA_BUILTINS__ = {
    "sh": __waza_sh,
    "read": __waza_read,
    "edit": __waza_edit,
    "read_many": __waza_read_many,
    "find_files": __waza_find_files,
    "grep": __waza_grep,
    "edit_many": __waza_edit_many,
    "submit": __waza_submit,
    "make_tool": __waza_make_tool,
    "find_tools": __waza_find_tools,
    "transcript": __WAZA_TRANSCRIPT__,
}
__WAZA_NS__.update(__WAZA_BUILTINS__)


def __waza_record_defs(code):
    try:
        tree = __ast.parse(code)
    except SyntaxError:
        return
    lines = code.splitlines()
    for node in tree.body:
        if isinstance(node, (__ast.FunctionDef, __ast.AsyncFunctionDef, __ast.ClassDef)):
            start = min([d.lineno for d in getattr(node, "decorator_list", ())] + [node.lineno])
            seg = "\n".join(lines[start - 1 : getattr(node, "end_lineno", node.lineno)])
            if seg:
                __WAZA_SOURCES__[node.name] = seg


def __waza_inventory():
    skip = set(__WAZA_BUILTINS__) | set(__WAZA_TOOLS__)
    rows = []
    for k, v in __WAZA_NS__.items():
        if k.startswith("_") or k in skip or isinstance(v, __types.ModuleType):
            continue
        r = repr(v)
        if len(r) > 100:
            r = r[:97] + "..."
        rows.append(f"- {k}: {type(v).__name__} = {r}")
    return "\n".join(rows)


def __waza_snapshot():
    skip = set(__WAZA_BUILTINS__) | set(__WAZA_TOOLS__)
    values, modules, sources, lost = {}, {}, {}, []
    for k, v in list(__WAZA_NS__.items()):
        if k.startswith("_") or k in skip:
            continue
        if isinstance(v, __types.ModuleType):
            modules[k] = v.__name__
            continue
        if k in __WAZA_SOURCES__ and callable(v):
            sources[k] = __WAZA_SOURCES__[k]
            continue
        try:
            values[k] = __pickle.dumps(v)
        except Exception:
            lost.append(k)
    blob = __pickle.dumps({"values": values, "modules": modules, "sources": sources})
    return __b64.b64encode(blob).decode("ascii"), lost


def __waza_restore(b64_blob):
    lost = []
    data = __pickle.loads(__b64.b64decode(b64_blob.encode("ascii")))
    for k, mod in data.get("modules", {}).items():
        try:
            __WAZA_NS__[k] = __importlib.import_module(mod)
        except Exception:
            lost.append(k)
    for k, src in data.get("sources", {}).items():
        try:
            exec(compile(src, f"<restored:{k}>", "exec"), __WAZA_NS__)
            __WAZA_SOURCES__[k] = src
        except Exception:
            lost.append(k)
    for k, raw_v in data.get("values", {}).items():
        try:
            __WAZA_NS__[k] = __pickle.loads(raw_v) if isinstance(raw_v, (bytes, bytearray)) else raw_v
        except Exception:
            lost.append(k)
    return lost


def __waza_exec(code_b64):
    code = __b64.b64decode(code_b64.encode("ascii")).decode("utf-8")
    __WAZA_PENDING_MADE__.clear()
    __WAZA_USED_TOOLS__.clear()
    __WAZA_FAILED_TOOLS__.clear()
    buf = __io.StringIO()
    has_submit = False
    submitted = None
    err_str = ""
    try:
        __waza_record_defs(code)
        tree = __ast.parse(code, "<block>", "exec")
        last_expr = None
        if tree.body and isinstance(tree.body[-1], __ast.Expr):
            last_expr = __ast.Expression(tree.body.pop().value)
        with __red_out(buf), __red_err(buf):
            if tree.body:
                exec(compile(tree, "<block>", "exec"), __WAZA_NS__)
            if last_expr is not None:
                val = eval(compile(last_expr, "<block>", "eval"), __WAZA_NS__)
                if val is not None:
                    __WAZA_NS__["_"] = val
                    print(val if isinstance(val, str) else repr(val))
    except __WazaSubmit as s:
        has_submit = True
        submitted = s.value
    except BaseException as exc:
        err_str = f"{type(exc).__name__}: {exc}"
        buf.write(__tb.format_exc())
    try:
        __json.dumps(submitted, ensure_ascii=False, allow_nan=False)
        safe_submitted = submitted
    except (TypeError, ValueError):
        safe_submitted = repr(submitted)
    payload = {
        "out": __waza_clip(buf.getvalue()),
        "has_submit": has_submit,
        "submitted": safe_submitted,
        "error": err_str,
        "made": list(__WAZA_PENDING_MADE__),
        "used": list(__WAZA_USED_TOOLS__),
        "failed": list(__WAZA_FAILED_TOOLS__),
    }
    print(__WAZA_SENTINEL__ + __json.dumps(payload, ensure_ascii=False))
'''


class CloudSession:
    """Drop-in remote sandbox Session backed by E2B or Daytona."""

    thread_safe_run = False

    def __init__(self, home=None, tools=None, timeout: int = 600, policy=None, defer_start: bool = False, driver=None):
        self.home = Path(home) if home is not None else Path.home() / ".waza"
        self.host = dict(tools or {})
        self.timeout = timeout
        self.policy = policy
        self.provider = getattr(policy, "provider", "e2b")
        self.toolbox = Toolbox(self.home / "tools")
        self.made: dict[str, Any] = {}
        self.new: list[str] = []
        self.on_make: Any = None
        self.transcript: list[Any] = []
        self.error: Any = None
        self._lock = threading.RLock()
        self._sentinel = f"__WAZA_CLOUD_{secrets.token_hex(8)}__:"
        self._driver = driver
        self._booted = False
        self._closed = False
        self._sandbox_id = ""
        self._refresh_local_tools()
        _LIVE_SESSIONS.add(self)
        if not defer_start:
            try:
                self._ensure_ready()
            except BaseException:
                self.close()
                raise

    @property
    def sandbox_id(self) -> str:
        return self._sandbox_id

    @property
    def remote_workdir(self) -> str:
        return getattr(self._driver, "remote_workdir", "/home/user") if self._driver else "/home/user"

    def _refresh_local_tools(self) -> None:
        self.made = {name: True for name in self.toolbox.names()}

    def _ensure_ready(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError(f"{self.provider} sandbox session is closed")
            if self._booted:
                return
            created_driver = False
            if self._driver is None:
                if self.provider == "e2b":
                    self._driver = _E2BDriver(self.policy, timeout=self.timeout)
                elif self.provider == "daytona":
                    self._driver = _DaytonaDriver(self.policy, timeout=self.timeout)
                else:
                    raise ValueError(f"unsupported cloud sandbox provider: {self.provider!r}")
                created_driver = True
            try:
                self._sandbox_id = str(getattr(self._driver, "sandbox_id", "") or self.provider)
                boot_code = _REMOTE_BOOTSTRAP.replace("__SENTINEL__", self._sentinel)
                out, err = self._driver.exec_python(boot_code, timeout=min(120, max(30, self.timeout)))
                if err:
                    raise RuntimeError(f"failed to initialize {self.provider} workbench: {err.strip() or out.strip()}")
                self._booted = True
                self._load_tools_into_remote()
                if self.transcript:
                    self._push_archive(self.transcript)
            except BaseException:
                self._booted = False
                if created_driver and self._driver is not None:
                    try:
                        self._driver.close()
                    except Exception:
                        pass
                    self._driver = None
                raise

    def _load_tools_into_remote(self) -> None:
        names = self.toolbox.names()
        if not names or self._driver is None:
            return
        chunks = []
        for name in names:
            try:
                src = self.toolbox.read_tool(name)
            except OSError:
                continue
            b64 = base64.b64encode(src.encode("utf-8")).decode("ascii")
            chunks.append(
                f"try:\n    __waza_load_tool({name!r}, __b64.b64decode({b64!r}).decode('utf-8'))\nexcept Exception:\n    pass"
            )
        if chunks:
            self._driver.exec_python("\n".join(chunks), timeout=60)

    def _parse_sentinel(self, out: str) -> tuple[dict[str, Any] | None, str]:
        idx = out.rfind(self._sentinel)
        if idx == -1:
            return None, out
        tail = out[idx + len(self._sentinel) :].splitlines()
        raw = tail[0] if tail else ""
        extra_tail = "\n".join(tail[1:]).strip("\n")
        prefix = out[:idx]
        if extra_tail:
            prefix = (prefix.rstrip("\n") + "\n" + extra_tail).lstrip("\n")
        try:
            return json.loads(raw), prefix
        except ValueError:
            return None, out

    def run(self, code: str):
        """Run a block inside the remote cloud sandbox. Returns (output, submitted, value)."""
        with self._lock:
            self._ensure_ready()
            assert self._driver is not None
            b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
            raw_out, raw_err = self._driver.exec_python(f"__waza_exec({b64!r})", timeout=self.timeout)
            payload, prefix = self._parse_sentinel(raw_out)
            if payload is None:
                err_msg = (raw_err or raw_out or f"{self.provider} execution returned no output").strip()
                self.error = err_msg
                return err_msg, False, None
            self.error = payload.get("error") or (raw_err.strip() if raw_err else None)
            for rec in payload.get("made") or ():
                if not isinstance(rec, dict):
                    continue
                name = str(rec.get("name") or "")
                source = str(rec.get("source") or "")
                test_src = str(rec.get("test") or "assert True")
                if self._save_verified_tool(name, source, test_src):
                    self.made[name] = True
                    if name not in self.new:
                        self.new.append(name)
                    if callable(self.on_make):
                        try:
                            self.on_make(name)
                        except Exception:
                            pass
            for name in payload.get("used") or ():
                if name in self.made:
                    self.toolbox.used.add(name)
            for name in payload.get("failed") or ():
                if name in self.made:
                    self.toolbox.failed.add(name)
            out_text = str(payload.get("out") or "")
            if prefix.strip() and prefix.strip() not in out_text:
                out_text = (prefix.rstrip("\n") + "\n" + out_text).strip("\n")
            if raw_err and raw_err.strip() not in out_text:
                out_text = (out_text + "\n" + raw_err.strip()).strip("\n")
            if payload.get("has_submit"):
                val = payload.get("submitted")
                return out_text or f"submitted {val!r}", True, val
            return out_text, False, None

    def tools_text(self) -> str:
        from .cli import outline

        names = self.toolbox.names()
        self._refresh_local_tools()
        builtin_lines = [
            "  sh(cmd, timeout=600, raw=False): run a shell command in the cloud sandbox",
            "  read(path, start=1, lines=400): read a file with line numbers",
            "  edit(path, old, new, count=1): replace exact substring in a file",
            "  read_many(paths, start=1, lines=200): read several files in one call",
            "  find_files(pattern='*', path='.', max_results=200): find workspace files",
            "  grep(pattern, path='.', glob=None, ignore_case=False, max_results=60): regex search",
            "  edit_many(edits): apply multiple file edits atomically",
            "  make_tool(fn, test): test a helper in a fresh namespace and save it to ~/.waza/tools",
            "  find_tools(query=''): search saved tools",
            "  submit(value=None): finish the task and return value",
        ]
        if not names:
            return "\n".join(builtin_lines)
        made_lines = []
        for n in self.toolbox.ranked(names):
            sig, doc = outline(self.toolbox.path(n), n)
            made_lines.append(f"  {sig}: {doc}" if doc else f"  {sig}")
        return "\n".join(builtin_lines + ["", "Saved tools:"] + made_lines)

    def listing(self) -> str:
        from .cli import outline

        names = self.toolbox.names()
        self._refresh_local_tools()
        if not names:
            return ""
        rows = []
        for n in self.toolbox.ranked(names):
            sig, doc = outline(self.toolbox.path(n), n)
            rows.append(f"  {sig} — {doc}" if doc else f"  {sig}")
        return "\n".join(rows)

    def inventory(self) -> str:
        with self._lock:
            if not self._booted or self._driver is None:
                return ""
            out, err = self._driver.exec_python(
                f"print({self._sentinel!r} + __json.dumps({{'inv': __waza_inventory()}}))",
                timeout=30,
            )
            if err:
                return ""
            payload, _ = self._parse_sentinel(out)
            return str(payload.get("inv") or "") if payload else ""

    def _push_archive(self, items) -> None:
        if not self._booted or self._driver is None or not items:
            return
        b64 = base64.b64encode(json.dumps(list(items), ensure_ascii=False, default=str).encode("utf-8")).decode("ascii")
        self._driver.exec_python(
            f"__WAZA_TRANSCRIPT__.extend(__json.loads(__b64.b64decode({b64!r}).decode('utf-8')))",
            timeout=30,
        )

    def archive(self, items) -> None:
        self.transcript.extend(items)
        with self._lock:
            self._push_archive(items)

    def _save_verified_tool(self, name: str, source: str, test_src: str) -> bool:
        """Persist a cloud-verified tool to local ~/.waza/tools after strict static AST validation on the host."""
        import ast
        import keyword

        reserved = {*self.host, "sh", "read", "edit", "read_many", "find_files", "grep", "edit_many", "make_tool", "find_tools", "submit", "transcript", "parallel", "bg", "jobs", "wait", "cancel_job", "read_output"}
        if not name or not name.isidentifier() or keyword.iskeyword(name) or name.startswith(("_", "test_")) or name in reserved:
            return False
        if not source or not source.strip():
            return False
        # Validate statically via AST so an untrusted cloud payload cannot plant broken syntax or top-level exec code.
        try:
            src_tree = ast.parse(source)
            ast.parse(test_src or "assert True")
        except SyntaxError:
            return False
        if len(src_tree.body) != 1 or not isinstance(src_tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)) or src_tree.body[0].name != name:
            return False
        text = render(name, source, test_src)
        self.toolbox.root.mkdir(parents=True, exist_ok=True)
        dest = self.toolbox.path(name)
        if dest.is_symlink():
            return False
        existed = dest.exists() and not dest.is_symlink()
        prev_text = ""
        if existed:
            with contextlib.suppress(OSError):
                prev_text = self.toolbox._read_no_follow(dest)
        fd, tmp_s = tempfile.mkstemp(dir=self.toolbox.root, prefix=f".{name}.", suffix=".py.tmp")
        tmp = Path(tmp_s)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        from .toolbox import _digest, _safe_int

        if existed and prev_text:
            raw_e = self.toolbox._stats_raw().get(name)
            prev_v = max(1, _safe_int(raw_e.get("version") if isinstance(raw_e, dict) else 0, 1))
            prev_sha = _digest(prev_text)[:16]
            if not any(h.get("name") == name and h.get("sha256") == prev_sha for h in self.toolbox.history(name, limit=20)):
                prev_snap = self.toolbox._save_snapshot(name, prev_v, prev_text)
                if prev_snap:
                    self.toolbox._append_journal(
                        {"ts": now, "action": "snapshot", "name": name, "version": prev_v, "sha256": prev_sha, "lines": len(prev_text.splitlines()), "snapshot": prev_snap}
                    )
        hist_max = self.toolbox._max_history_version(name)
        new_ver = [1]

        def bump(stats):
            entry = stats.setdefault(name, {"uses": 0, "fails": 0, "made": now, "born": clock(stats)})
            entry["version"] = max(_safe_int(entry.get("version"), 0), hist_max, 1 if existed else 0) + 1
            entry["updated"] = now
            new_ver[0] = entry["version"]

        self.toolbox._update(bump)
        snap_name = self.toolbox._save_snapshot(name, new_ver[0], text)
        self.toolbox._append_journal(
            {
                "ts": now,
                "action": "update" if existed else "make",
                "name": name,
                "version": new_ver[0],
                "sha256": _digest(text)[:16],
                "lines": len(text.splitlines()),
                **({"snapshot": snap_name} if snap_name else {}),
            }
        )
        return True

    def own(self) -> set[str]:
        """Names in the remote namespace that waza put there."""
        return {*self.host, *self.made, "sh", "read", "edit", "read_many", "find_files", "grep", "edit_many", "make_tool", "find_tools", "submit", "transcript", "read_output"}

    def end_task(self) -> tuple[list[str], list[str]]:
        """Record which tools the task used. Returns (used, retired)."""
        used = sorted(self.toolbox.used | self.toolbox.failed)
        retired = self.toolbox.end_task()
        for name in retired:
            self.made.pop(name, None)
        if retired:
            with self._lock:
                if self._booted and self._driver is not None:
                    drop = "\n".join(
                        f"__WAZA_NS__.pop({n!r}, None)\n__WAZA_TOOLS__.pop({n!r}, None)" for n in retired
                    )
                    try:
                        self._driver.exec_python(drop, timeout=15)
                    except Exception:
                        pass
        return used, retired

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Build MCP tool schemas statically via AST inspection without executing untrusted tool code on the host."""
        import ast

        _TYPE_MAP = {"str": "string", "int": "integer", "float": "number", "bool": "boolean", "list": "array", "dict": "object"}
        schemas: list[dict[str, Any]] = []
        for name in self.toolbox.names():
            if name not in self.made:
                continue
            try:
                src = self.toolbox.read_tool(name)
                tree = ast.parse(src)
            except (OSError, UnicodeDecodeError, SyntaxError):
                continue
            fn = next((n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name), None)
            if fn is None:
                continue
            doc = (ast.get_docstring(fn) or "").strip() or name
            args_all = [*fn.args.posonlyargs, *fn.args.args]
            n_req = len(args_all) - len(fn.args.defaults)
            props: dict[str, Any] = {}
            required: list[str] = []
            for idx, arg in enumerate(args_all):
                ann = ast.unparse(arg.annotation) if arg.annotation is not None else ""
                jtype = _TYPE_MAP.get(ann)
                props[arg.arg] = {"type": jtype} if jtype else {}
                if idx < n_req:
                    required.append(arg.arg)
            for arg, default in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True):
                ann = ast.unparse(arg.annotation) if arg.annotation is not None else ""
                jtype = _TYPE_MAP.get(ann)
                props[arg.arg] = {"type": jtype} if jtype else {}
                if default is None:
                    required.append(arg.arg)
            schemas.append(
                {
                    "name": name,
                    "description": doc,
                    "inputSchema": {"type": "object", "properties": props, "required": required},
                }
            )
        return schemas

    def call_tool(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        if name not in self.made or not name.isidentifier():
            return f"unknown tool {name}", True
        arg_b64 = base64.b64encode(json.dumps(args or {}, ensure_ascii=False, default=str).encode("utf-8")).decode("ascii")
        out, _, _ = self.run(
            f"import base64 as _ub64, json as _ujson\n"
            f"_uargs = _ujson.loads(_ub64.b64decode({arg_b64!r}).decode('utf-8'))\n"
            f"print({name}(**_uargs))\n"
            f"del _ub64, _ujson, _uargs\n"
        )
        return out, self.error is not None

    def check_all(self) -> list[tuple[str, str | None]]:
        out: list[tuple[str, str | None]] = []
        for name in self.toolbox.names():
            try:
                src = self.toolbox.read_tool(name)
            except OSError as e:
                out.append((name, str(e)))
                continue
            b64 = base64.b64encode(src.encode("utf-8")).decode("ascii")
            seed_names = ("sh", "read", "edit", "read_many", "find_files", "grep", "edit_many", *self.made)
            code = (
                f"import base64 as _ub64\n"
                f"_uns = {{'__builtins__': __builtins__, **{{k: globals()[k] for k in {seed_names!r} if k in globals()}}}}\n"
                f"exec(compile(_ub64.b64decode({b64!r}).decode('utf-8'), {name + '.py'!r}, 'exec'), _uns)\n"
                f"assert callable(_uns.get({name!r})), 'not callable'\n"
                f"_utest = _uns.get({'test_' + name!r})\n"
                f"if callable(_utest): _utest()\n"
                f"del _ub64, _uns, _utest\n"
                f"print('ok')\n"
            )
            res, _, _ = self.run(code)
            out.append((name, None if self.error is None and res.strip() == "ok" else (self.error or res.strip())))
        return out

    def rollback_tool(self, name: str, version: int | None = None) -> tuple[bool, str]:
        """Verify a previous snapshot inside the cloud sandbox, persist it on the host toolbox, and reload it remotely."""
        chosen, snap_text, err = self.toolbox.resolve_rollback(name, version=version)
        if chosen is None or snap_text is None:
            return False, err
        b64 = base64.b64encode(snap_text.encode("utf-8")).decode("ascii")
        seed_names = ("sh", "read", "edit", "read_many", "find_files", "grep", "edit_many", *self.made)
        check_code = (
            f"import base64 as _ub64\n"
            f"_uns = {{'__builtins__': __builtins__, **{{k: globals()[k] for k in {seed_names!r} if k in globals()}}}}\n"
            f"exec(compile(_ub64.b64decode({b64!r}).decode('utf-8'), {name + '.py'!r}, 'exec'), _uns)\n"
            f"assert callable(_uns.get({name!r})), 'not callable'\n"
            f"_utest = _uns.get({'test_' + name!r})\n"
            f"if callable(_utest): _utest()\n"
            f"del _ub64, _uns, _utest\n"
            f"print('ok')\n"
        )
        res, _, _ = self.run(check_code)
        if self.error is not None or res.strip() != "ok":
            return False, f"rollback aborted: snapshot for `{name}` failed fresh-namespace tests:\n{self.error or res.strip()}"
        ok, msg = self.toolbox.commit_rollback(name, chosen, snap_text)
        if ok:
            reload_code = (
                f"import base64 as _ub64\n"
                f"exec(compile(_ub64.b64decode({b64!r}).decode('utf-8'), {name + '.py'!r}, 'exec'), globals())\n"
                f"del _ub64\n"
            )
            self.run(reload_code)
            self.made[name] = None
        return ok, msg

    def snapshot(self) -> tuple[str, list[str]]:
        with self._lock:
            if not self._booted or self._driver is None:
                return "", []
            out, err = self._driver.exec_python(
                f"__b, __l = __waza_snapshot()\nprint({self._sentinel!r} + __json.dumps({{'blob': __b, 'lost': __l}}))",
                timeout=30,
            )
            if err:
                return "", []
            payload, _ = self._parse_sentinel(out)
            if not payload or not payload.get("blob"):
                return "", []
            return str(payload["blob"]), list(payload.get("lost") or [])

    def restore(self, blob: str | bytes) -> list[str]:
        if not blob:
            return []
        b64 = base64.b64encode(blob).decode("ascii") if isinstance(blob, (bytes, bytearray)) else str(blob)
        with self._lock:
            self._ensure_ready()
            assert self._driver is not None
            out, err = self._driver.exec_python(
                f"__l = __waza_restore({b64!r})\nprint({self._sentinel!r} + __json.dumps({{'lost': __l}}))",
                timeout=30,
            )
            if err:
                return ["(cloud restore failed)"]
            payload, _ = self._parse_sentinel(out)
            return list(payload.get("lost") or []) if payload else []

    def sync_to_sandbox(self, local_path: str | Path = ".", remote_root: str | None = None) -> tuple[int, list[str]]:
        """Upload safe non-secret workspace files into the active cloud sandbox."""
        with self._lock:
            self._ensure_ready()
            drv = self._driver
            assert drv is not None
            raw_src = Path(local_path)
            if raw_src.is_symlink():
                return 0, [f"{raw_src.name} (symlink)"]
            src = raw_src.resolve()
            if not src.exists():
                raise FileNotFoundError(f"no such file or directory: {local_path}")
            dest_root = (remote_root or self.remote_workdir).rstrip("/")
            uploaded = 0
            skipped: list[str] = []
            total_bytes = 0

            from .sandbox import credential_paths

            cred_roots = credential_paths()

            def _is_sensitive(p: Path) -> bool:
                low = p.name.lower()
                if low in _SENSITIVE_SYNC_NAMES or (low.startswith(".env.") and low not in (".env.example", ".env.sample")):
                    return True
                return p.suffix.lower() in _SENSITIVE_SYNC_EXTS

            def _push_one(fp: Path, rel: str) -> None:
                nonlocal uploaded, total_bytes
                if fp.is_symlink():
                    skipped.append(f"{rel} (symlink)")
                    return
                try:
                    resolved = fp.resolve()
                except OSError:
                    return
                if not resolved.is_relative_to(src) or any(resolved.is_relative_to(cr) for cr in cred_roots):
                    skipped.append(f"{rel} (sensitive)")
                    return
                if _is_sensitive(fp) or _is_sensitive(resolved):
                    skipped.append(f"{rel} (sensitive)")
                    return
                try:
                    st = fp.stat()
                except OSError:
                    return
                import stat as _stat

                if not _stat.S_ISREG(st.st_mode):
                    skipped.append(f"{rel} (special file)")
                    return
                if st.st_size > _MAX_SYNC_FILE_BYTES:
                    skipped.append(f"{rel} (>{_MAX_SYNC_FILE_BYTES // 1024 // 1024}MB)")
                    return
                if total_bytes + st.st_size > _MAX_SYNC_TOTAL_BYTES:
                    skipped.append(f"{rel} (batch cap)")
                    return
                try:
                    data = fp.read_bytes()
                except OSError:
                    skipped.append(f"{rel} (unreadable)")
                    return
                remote = f"{dest_root}/{rel.lstrip('/')}"
                drv.upload_bytes(remote, data)
                uploaded += 1
                total_bytes += len(data)

            if src.is_file():
                _push_one(src, src.name)
            else:
                for dirpath, dirnames, filenames in os.walk(src):
                    dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SYNC_DIRS)
                    for fn in sorted(filenames):
                        if uploaded >= _MAX_SYNC_FILES:
                            skipped.append("(file count cap reached)")
                            return uploaded, skipped
                        fp = Path(dirpath) / fn
                        rel = os.path.relpath(fp, src).replace("\\", "/")
                        _push_one(fp, rel)
            return uploaded, skipped

    def sync_from_sandbox(self, remote_path: str, local_path: str | Path | None = None) -> Path:
        """Download a file from the cloud sandbox safely into the current working directory."""
        import re as _re

        with self._lock:
            self._ensure_ready()
            assert self._driver is not None
            cwd = Path.cwd().resolve()
            raw_target = Path(local_path) if local_path else (cwd / Path(remote_path).name)
            if raw_target.is_symlink():
                raise ValueError(f"refusing to overwrite symlink: {raw_target}")
            target = raw_target.resolve()
            if target == cwd:
                raise ValueError(f"refusing to overwrite workspace root: {target}")
            try:
                rel_path = target.relative_to(cwd)
            except ValueError as e:
                raise ValueError(f"refusing to write outside current directory: {target}") from e
            from .sandbox import GIT_CONTROL, PROTECTED

            rel_str = str(rel_path).replace("\\", "/")
            rel_low = rel_str.lower()
            if (
                any(rel_low == p.lower() or rel_low.startswith(p.lower() + "/") for p in PROTECTED)
                or any(part.lower() == ".git" for part in rel_path.parts)
                or _re.search(GIT_CONTROL, "/" + rel_str, _re.IGNORECASE)
            ):
                raise ValueError(f"refusing to overwrite protected path: {rel_str}")
            data = self._driver.download_bytes(remote_path)
            if len(data) > _MAX_SYNC_TOTAL_BYTES:
                raise ValueError(f"remote file too large ({len(data)} bytes > {_MAX_SYNC_TOTAL_BYTES} byte limit)")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            return target

    def close(self) -> None:
        with self._lock:
            self._closed = True
            drv = self._driver
            self._driver = None
            self._booted = False
            if drv is not None:
                try:
                    drv.close()
                except Exception:
                    pass
