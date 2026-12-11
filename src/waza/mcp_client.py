"""Stdio MCP client bridge for waza: connect external MCP servers and call their tools from Python.

Reads standard `{"mcpServers": {"name": {"command": ..., "args": [...], "env": {...}}}}` config files from:
  1. `~/.config/waza/mcp.json` (global)
  2. `<home>/mcp.json` (project override; write-protected inside the OS sandbox)

MCP server subprocesses run lazily on the host side (never exposing server env secrets to the sandboxed worker)
and are cleaned up when `McpHub.close_all()` runs on session exit.
"""

from __future__ import annotations

from collections import deque
import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from . import __version__
from .sandbox import clean_env

MAX_MCP_MESSAGE_BYTES = 16 * 1024 * 1024

SAFE_SERVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def project_config_path(home: str | Path) -> Path:
    return Path(home) / "mcp.json"


def global_config_path() -> Path:
    return Path.home() / ".config" / "waza" / "mcp.json"


def _read_config(path: Path) -> dict[str, dict[str, Any]]:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in servers.items():
        if not isinstance(name, str) or not SAFE_SERVER_NAME.match(name) or not isinstance(cfg, dict):
            continue
        cmd = cfg.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            continue
        args = [str(a) for a in (cfg.get("args") or []) if a is not None]
        env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {}
        out[name] = {"command": cmd.strip(), "args": args, "env": env}
    return out


def _write_config(path: Path, servers: dict[str, dict[str, Any]]) -> None:
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_s = tempfile.mkstemp(dir=path.parent, prefix=".mcp.", suffix=".tmp")
    tmp = Path(tmp_s)
    try:
        os.chmod(tmp_s, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": servers}, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_servers(home: str | Path) -> dict[str, dict[str, Any]]:
    """Load merged MCP server definitions (global + project override)."""
    merged: dict[str, dict[str, Any]] = {}
    for name, cfg in _read_config(global_config_path()).items():
        merged[name] = {**cfg, "scope": "global"}
    for name, cfg in _read_config(project_config_path(home)).items():
        merged[name] = {**cfg, "scope": "project"}
    return merged


def add_server(
    home: str | Path,
    name: str,
    command: str,
    args: list[str] | tuple[str, ...] = (),
    env: dict[str, str] | None = None,
    *,
    scope: str = "project",
) -> Path:
    if not SAFE_SERVER_NAME.match(name or ""):
        raise ValueError(f"invalid MCP server name {name!r} (use letters, digits, ., _, -)")
    if not command or not command.strip():
        raise ValueError("MCP server command cannot be empty")
    path = global_config_path() if scope == "global" else project_config_path(home)
    servers = _read_config(path)
    entry: dict[str, Any] = {"command": command.strip(), "args": [str(a) for a in args]}
    if env:
        entry["env"] = {str(k): str(v) for k, v in env.items()}
    servers[name] = entry
    _write_config(path, servers)
    return path


def remove_server(home: str | Path, name: str, *, scope: str | None = None) -> str | None:
    """Remove an MCP server from project or global config. Returns the scope removed from, or None."""
    scopes = [scope] if scope in ("project", "global") else ["project", "global"]
    for s in scopes:
        path = global_config_path() if s == "global" else project_config_path(home)
        servers = _read_config(path)
        if name in servers:
            servers.pop(name)
            _write_config(path, servers)
            return s
    return None


class StdioMcpServer:
    """Persistent JSON-RPC 2.0 client over stdio for a single external MCP server."""

    def __init__(self, name: str, command: str, args: list[str], env: dict[str, str] | None = None):
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = dict(env or {})
        self._proc: subprocess.Popen[bytes] | None = None
        self._start_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[Any]]] = {}
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=12)

    def start(self, timeout: float = 20.0) -> None:
        with self._start_lock:
            if self._proc is not None and self._proc.poll() is None:
                return
            self._stderr_tail.clear()
            run_env = clean_env()
            run_env.update(self.env)
            try:
                proc = subprocess.Popen(
                    [self.command, *self.args],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=run_env,
                    start_new_session=(os.name != "nt"),
                )
            except OSError as e:
                raise RuntimeError(f"failed to start MCP server {self.name!r} ({self.command}): {e}") from None
            self._proc = proc
            self._reader = threading.Thread(target=self._read_loop, args=(proc,), name=f"waza-mcp-{self.name}", daemon=True)
            self._reader.start()
            threading.Thread(target=self._drain_stderr, args=(proc,), name=f"waza-mcp-err-{self.name}", daemon=True).start()
            try:
                self._request(
                    "initialize",
                    {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "waza", "version": __version__},
                    },
                    timeout=timeout,
                )
                self._notify("notifications/initialized", {})
            except BaseException:
                self.close()
                raise

    def _drain_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    self._stderr_tail.append(line)
        except OSError:
            pass

    def _read_loop(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        stream = proc.stdout
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.lower().startswith(b"content-length:"):
                    try:
                        nbytes = int(stripped.split(b":", 1)[1].strip())
                    except ValueError:
                        continue
                    while True:
                        hdr = stream.readline()
                        if not hdr or hdr in (b"\r\n", b"\n"):
                            break
                    if nbytes <= 0 or nbytes > MAX_MCP_MESSAGE_BYTES:
                        break
                    payload = stream.read(nbytes)
                    if not payload or len(payload) < nbytes:
                        break
                    raw_text = payload.decode("utf-8", errors="replace")
                else:
                    raw_text = stripped.decode("utf-8", errors="replace")
                try:
                    msg = json.loads(raw_text)
                except ValueError:
                    continue
                if not isinstance(msg, dict) or "id" not in msg:
                    continue
                req_id = msg.get("id")
                if isinstance(req_id, int):
                    with self._pending_lock:
                        pair = self._pending.pop(req_id, None)
                    if pair is not None:
                        ev, box = pair
                        box.append(msg)
                        ev.set()
        except OSError:
            pass
        finally:
            with self._pending_lock:
                pairs = list(self._pending.values())
                self._pending.clear()
            for ev, box in pairs:
                box.append(None)
                ev.set()

    def _send_json(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            raise RuntimeError(f"MCP server {self.name!r} is not running")
        encoded = (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            proc.stdin.write(encoded)
            proc.stdin.flush()

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send_json(msg)

    def _request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> Any:
        with self._pending_lock:
            self._next_id += 1
            req_id = self._next_id
            ev = threading.Event()
            box: list[Any] = []
            self._pending[req_id] = (ev, box)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send_json(msg)
        except BaseException:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        if not ev.wait(timeout=timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"MCP server {self.name!r} timed out on {method} after {timeout:g}s")
        resp = box[0] if box else None
        if resp is None:
            tail = f" ({self._stderr_tail[-1]})" if self._stderr_tail else ""
            raise RuntimeError(f"MCP server {self.name!r} closed unexpectedly during {method}{tail}")
        if "error" in resp and resp["error"] is not None:
            err = resp["error"]
            emsg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            raise RuntimeError(f"MCP {self.name}.{method} error: {emsg}")
        return resp.get("result")

    def list_tools(self, *, timeout: float = 20.0) -> list[dict[str, Any]]:
        self.start(timeout=timeout)
        res = self._request("tools/list", {}, timeout=timeout)
        tools = res.get("tools") if isinstance(res, dict) else None
        return [t for t in tools if isinstance(t, dict)] if isinstance(tools, list) else []

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None, *, timeout: float = 60.0) -> str:
        self.start(timeout=min(timeout, 20.0))
        res = self._request(
            "tools/call",
            {"name": str(tool_name), "arguments": dict(arguments or {})},
            timeout=timeout,
        )
        if not isinstance(res, dict):
            return "" if res is None else str(res)
        parts: list[str] = []
        for item in res.get("content") or []:
            if not isinstance(item, dict):
                parts.append(str(item))
                continue
            itype = item.get("type")
            if itype == "text":
                parts.append(str(item.get("text") or ""))
            elif itype == "resource":
                rc = item.get("resource") or {}
                parts.append(str(rc.get("text") or rc.get("uri") or json.dumps(rc, default=str)))
            elif itype == "image":
                parts.append(f"[image: {item.get('mimeType', 'image')}]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False, default=str))
        text = "\n".join(p for p in parts if p)
        if not text and "structuredContent" in res:
            text = json.dumps(res["structuredContent"], ensure_ascii=False, default=str)
        if res.get("isError"):
            raise RuntimeError(text or f"MCP tool {self.name}.{tool_name} returned an error")
        return text

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        if proc.poll() is None:
            import signal

            try:
                if os.name != "nt":
                    os.killpg(proc.pid, signal.SIGTERM)
                else:
                    proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    if os.name != "nt":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    proc.wait(timeout=1.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


class McpHub:
    """Lazy lifecycle manager for configured external MCP servers owned by an Agent."""

    def __init__(self, home: str | Path):
        self.home = Path(home)
        self._lock = threading.Lock()
        self._clients: dict[str, StdioMcpServer] = {}

    def configured(self) -> dict[str, dict[str, Any]]:
        return load_servers(self.home)

    def _get(self, server: str) -> StdioMcpServer:
        with self._lock:
            existing = self._clients.get(server)
            if existing is not None:
                return existing
            configs = load_servers(self.home)
            cfg = configs.get(server)
            if cfg is None:
                avail = ", ".join(sorted(configs)) or "(none configured)"
                raise KeyError(f"unknown MCP server {server!r}; configured: {avail}")
            client = StdioMcpServer(server, cfg["command"], cfg["args"], cfg["env"])
            self._clients[server] = client
            return client

    def list_tools(self, server: str = "") -> str:
        configs = load_servers(self.home)
        if not configs:
            return "no external MCP servers configured (use `/mcp add NAME CMD [ARGS...]` or edit .waza/mcp.json)"
        names = [server] if server else sorted(configs)
        blocks: list[str] = []
        for name in names:
            if name not in configs:
                avail = ", ".join(sorted(configs))
                return f"unknown MCP server {name!r}; configured: {avail}"
            try:
                tools = self._get(name).list_tools()
            except Exception as e:
                blocks.append(f"[{name}] error: {e}")
                continue
            if not tools:
                blocks.append(f"[{name}] (no tools)")
                continue
            lines = [f"[{name}] ({len(tools)} tools):"]
            for t in tools:
                tname = str(t.get("name") or "")
                desc = " ".join(str(t.get("description") or "").split())[:100]
                raw_schema = t.get("inputSchema")
                schema: dict[str, Any] = raw_schema if isinstance(raw_schema, dict) else {}
                raw_props = schema.get("properties")
                props = list(raw_props.keys()) if isinstance(raw_props, dict) else []
                raw_req = schema.get("required")
                req = set(raw_req) if isinstance(raw_req, list) else set()
                sig = ", ".join(f"{p}*" if p in req else p for p in props[:8])
                lines.append(f"  {tname}({sig})" + (f": {desc}" if desc else ""))
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def call(self, server: str, tool: str, args: dict[str, Any] | None = None, timeout: float = 60.0) -> str:
        return self._get(server).call_tool(tool, args or {}, timeout=timeout)

    def reload(self) -> list[str]:
        self.close_all()
        return sorted(load_servers(self.home))

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
