"""Stdio MCP client bridge for waza: connect external MCP servers and call their tools from Python.

Reads standard `{"mcpServers": {"name": {"command": ..., "args": [...], "env": {...}}}}` config files from:
  1. `~/.config/waza/mcp.json` (global)
  2. `<home>/mcp.json` (project override; write-protected inside the OS sandbox)

A project file comes with the repository, so its servers don't start until the user approves each definition with
`/mcp trust NAME`; approvals live in `~/.config/waza/mcp_trust.json`, which sandboxed code can't read or write.

MCP server subprocesses run lazily on the host side, outside the sandbox, and are cleaned up when
`McpHub.close_all()` runs on session exit. The worker's environment never holds a server's `env`, but on macOS any
process of the same user, sandboxed ones included, can read the environment another one started with, so a running
server's `env` values are not secret from sandboxed code there.
"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import hashlib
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


def trust_path() -> Path:
    return global_config_path().with_name("mcp_trust.json")


def _read_json(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: Any, prefix: str) -> None:
    if path.is_symlink():
        raise OSError(f"refusing to overwrite symlink {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_s = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=".tmp")
    tmp = Path(tmp_s)
    try:
        os.chmod(tmp_s, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def server_fingerprint(home: str | Path, name: str, cfg: dict[str, Any]) -> str:
    """sha256 of a project server's definition and of the project it comes from; an approval covers exactly this."""
    ident = {
        "config": os.path.realpath(project_config_path(home)),
        "name": name,
        "command": cfg.get("command", ""),
        "args": list(cfg.get("args") or []),
        "env": dict(cfg.get("env") or {}),
    }
    return hashlib.sha256(json.dumps(ident, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _trusted_fingerprints() -> dict[str, Any]:
    raw = _read_json(trust_path())
    trusted = raw.get("trusted") if isinstance(raw, dict) else None
    return trusted if isinstance(trusted, dict) else {}


def _is_trusted(home: str | Path, name: str, cfg: dict[str, Any], trusted: dict[str, Any]) -> bool:
    return cfg.get("scope") != "project" or server_fingerprint(home, name, cfg) in trusted


@contextmanager
def _locked(path: Path):
    """Advisory file lock around JSON read-modify-write so concurrent waza processes don't overwrite each other."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_name(f".{path.name}.lock")
    fd = None
    try:
        import fcntl

        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except (ImportError, OSError):
        if fd is not None:
            os.close(fd)
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            os.close(fd)


def trust_server(home: str | Path, name: str, cfg: dict[str, Any]) -> None:
    """Approve a project server's current definition, so the hub may start it."""
    if cfg.get("scope", "project") != "project":
        return
    tp = trust_path()
    with _locked(tp):
        trusted = _trusted_fingerprints()
        trusted[server_fingerprint(home, name, cfg)] = {"name": name, "config": os.path.realpath(project_config_path(home))}
        _write_json(tp, {"trusted": trusted}, ".mcp_trust.")


def untrusted_message(home: str | Path, name: str) -> str:
    return (
        f"MCP server {name!r} comes from the project file {project_config_path(home)} and hasn't been approved, so it "
        f"was not started. Ask the user to review its command and run `/mcp trust {name}`."
    )


def _read_config(path: Path) -> dict[str, dict[str, Any]]:
    raw = _read_json(path)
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
        raw_args = cfg.get("args")
        args = [str(a) for a in raw_args if a is not None] if isinstance(raw_args, list) else []
        env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()} if isinstance(cfg.get("env"), dict) else {}
        out[name] = {"command": cmd.strip(), "args": args, "env": env}
    return out


def _write_config(path: Path, servers: dict[str, dict[str, Any]]) -> None:
    _write_json(path, {"mcpServers": servers}, ".mcp.")


def load_servers(home: str | Path) -> dict[str, dict[str, Any]]:
    """Load merged MCP server definitions (global + project override), each with its scope and whether it's trusted."""
    merged: dict[str, dict[str, Any]] = {}
    for name, cfg in _read_config(global_config_path()).items():
        merged[name] = {**cfg, "scope": "global", "trusted": True}
    project = _read_config(project_config_path(home))
    trusted = _trusted_fingerprints() if project else {}
    for name, cfg in project.items():
        entry = {**cfg, "scope": "project"}
        merged[name] = {**entry, "trusted": _is_trusted(home, name, entry, trusted)}
    return merged


def add_server(
    home: str | Path,
    name: str,
    command: str,
    args: list[str] | tuple[str, ...] = (),
    env: dict[str, str] | None = None,
    *,
    scope: str = "project",
    trust: bool = True,
) -> Path:
    """Add or replace a server definition. A project server the user adds is approved too, unless trust is False."""
    if not SAFE_SERVER_NAME.match(name or ""):
        raise ValueError(f"invalid MCP server name {name!r} (use letters, digits, ., _, -)")
    if not command or not command.strip():
        raise ValueError("MCP server command cannot be empty")
    path = global_config_path() if scope == "global" else project_config_path(home)
    with _locked(path):
        servers = _read_config(path)
        entry: dict[str, Any] = {"command": command.strip(), "args": [str(a) for a in args]}
        if env:
            entry["env"] = {str(k): str(v) for k, v in env.items()}
        servers[name] = entry
        _write_config(path, servers)
    if trust and scope != "global":
        try:
            trust_server(home, name, {"command": entry["command"], "args": entry["args"], "env": entry.get("env", {})})
        except OSError:
            pass  # added but not approved: starting it asks for /mcp trust
    return path


def remove_server(home: str | Path, name: str, *, scope: str | None = None) -> str | None:
    """Remove an MCP server from project or global config. Returns the scope removed from, or None."""
    scopes = [scope] if scope in ("project", "global") else ["project", "global"]
    for s in scopes:
        path = global_config_path() if s == "global" else project_config_path(home)
        with _locked(path):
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
        self._closed = False
        self._start_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[Any], str]] = {}
        self._next_id = 0
        self._reader: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=12)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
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
                except (OSError, ValueError):
                    pass

    def start(self, timeout: float = 20.0) -> None:
        with self._start_lock:
            with self._state_lock:
                self._closed = False
                old = self._proc
                if old is not None and old.poll() is None:
                    return
                self._proc = None
            if old is not None:
                self._terminate_proc(old)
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
            with self._state_lock:
                if self._closed:
                    self._terminate_proc(proc)
                    raise RuntimeError(f"MCP server {self.name!r} closed during startup")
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
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stderr.close()
            except (OSError, ValueError):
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
                        ev, box, _ = pair
                        box.append(msg)
                        ev.set()
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
            with self._state_lock:
                is_current = self._proc is proc
            if is_current:
                with self._pending_lock:
                    pairs = list(self._pending.values())
                    self._pending.clear()
                for ev, box, _ in pairs:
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
            self._pending[req_id] = (ev, box, method)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._send_json(msg)
        except BaseException:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise
        try:
            answered = ev.wait(timeout=timeout)
        except BaseException:  # Ctrl-C in waza's own thread
            self._abandon(req_id, "user interrupt")
            raise
        if not answered:
            self._abandon(req_id, f"timed out after {timeout:g}s")
            raise TimeoutError(f"MCP server {self.name!r} timed out on {method} after {timeout:g}s")
        resp = box[0] if box else None
        if resp is None:
            tail = f" ({self._stderr_tail[-1]})" if self._stderr_tail else ""
            raise RuntimeError(f"MCP server {self.name!r} closed unexpectedly during {method}{tail}")
        if resp == {"_cancelled": True}:
            raise KeyboardInterrupt(f"MCP server {self.name!r} request {method} interrupted")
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

    def _abandon(self, req_id: int, reason: str) -> None:
        with self._pending_lock:
            pending = self._pending.pop(req_id, None)
        if pending is not None and pending[2] != "initialize":
            self._send_cancelled([req_id], reason)

    def _send_cancelled(self, req_ids: list[int], reason: str) -> None:
        """Tell the server to stop work nobody waits for, from a thread: a server that stopped reading its input
        must not hold up the interrupt."""
        if not req_ids:
            return

        def send() -> None:
            for rid in req_ids:
                try:
                    self._notify("notifications/cancelled", {"requestId": rid, "reason": reason})
                except Exception:
                    return  # the server is gone

        threading.Thread(target=send, name=f"waza-mcp-cancel-{self.name}", daemon=True).start()

    def cancel_pending(self) -> None:
        """Wake any blocked MCP requests immediately on user interrupt, and tell the server they're cancelled."""
        with self._pending_lock:
            items = list(self._pending.items())
            self._pending.clear()
        for _, (ev, box, _) in items:
            box.append({"_cancelled": True})
            ev.set()
        # The MCP spec forbids cancelling initialize; start() closes the server when it is interrupted.
        self._send_cancelled([rid for rid, (_, _, method) in items if method != "initialize"], "user interrupt")

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        with self._write_lock:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        self._terminate_proc(proc)
        with self._pending_lock:
            pairs = list(self._pending.values())
            self._pending.clear()
        for ev, box, _ in pairs:
            box.append(None)
            ev.set()


class McpHub:
    """Lazy lifecycle manager for configured external MCP servers owned by an Agent."""

    def __init__(self, home: str | Path):
        self.home = Path(home)
        self._lock = threading.Lock()
        self._clients: dict[str, StdioMcpServer] = {}

    def configured(self) -> dict[str, dict[str, Any]]:
        return load_servers(self.home)

    def untrusted(self) -> list[str]:
        """Project servers waiting for `/mcp trust NAME`."""
        return sorted(name for name, cfg in load_servers(self.home).items() if not cfg["trusted"])

    def trust(self, server: str) -> dict[str, Any]:
        """Approve a project server's current definition, for `/mcp trust NAME`; returns that definition."""
        configs = load_servers(self.home)
        cfg = configs.get(server)
        if cfg is None:
            avail = ", ".join(sorted(configs)) or "(none configured)"
            raise KeyError(f"unknown MCP server {server!r}; configured: {avail}")
        trust_server(self.home, server, cfg)
        # Drop any already-running client so an updated command/args/env takes effect immediately on the next call.
        with self._lock:
            stale = self._clients.pop(server, None)
        if stale is not None:
            stale.close()
        return {**cfg, "trusted": True}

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
            if not cfg["trusted"]:
                raise PermissionError(untrusted_message(self.home, server))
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
            if not configs[name]["trusted"] and name not in self._clients:
                blocks.append(f"[{name}] not started: {untrusted_message(self.home, name)}")
                continue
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

    def cancel_pending(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
        for c in clients:
            try:
                c.cancel_pending()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            try:
                c.close()
            except Exception:
                pass
