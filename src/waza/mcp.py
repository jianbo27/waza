"""waza as an MCP server over stdio: the persistent namespace as a `python` tool, plus every made tool.

Any MCP client (a coding agent, an IDE) gets the same namespace and the same make_tool, so the
tools it makes join the toolbox, and come back as MCP tools of their own.
"""

import json
import os
import sys
import threading

from . import __version__
from .agent import open_session

PYTHON = """\
Run Python in a persistent namespace; returns what it printed and the value of its last expression. \
Variables and functions persist between calls, so keep results in variables and do dependent steps in one call.

When you write logic that will plausibly be needed again, make it a tool: define a self-contained function \
(imports inside it) with a one-line docstring, then call make_tool(fn, test), where test is assert statements \
that call it on small inputs. It is kept only if the test passes in a fresh namespace; from then on it is in \
this namespace, and an MCP tool of its own, in every session. Redefine and make_tool again to improve one: \
its earlier tests must still pass.

In the namespace:
{tools}"""


class Server:
    def __init__(self, session, out):
        self.session, self.out = session, out
        self._send_lock = threading.Lock()
        session.on_make = lambda name: self.changed()

    def send(self, msg):
        line = json.dumps(msg) + "\n"
        with self._send_lock:
            self.out.write(line)
            self.out.flush()

    def tools(self):
        s = self.session
        code = {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}
        tools = [{"name": "python", "description": PYTHON.format(tools=s.tools_text()), "inputSchema": code}]
        return tools + [t for t in s.tool_schemas() if t["name"] != "python"]

    def call(self, name, args):
        s = self.session
        if name == "python":
            out = s.run(args.get("code", ""))[0]
            failed = s.error is not None
        else:
            out, failed = s.call_tool(name, args)
        _, retired = s.end_task()  # each call counts as one use of the tools it touched
        if retired:
            self.changed()
        return {"content": [{"type": "text", "text": out}], "isError": failed}

    def changed(self):
        self.send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    def handle(self, msg):
        if not isinstance(msg, dict):
            return self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        method, id_ = msg.get("method"), msg.get("id")
        if method is None:
            if id_ is not None and "result" not in msg and "error" not in msg:
                return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32600, "message": "invalid request: missing method"}})
            return  # a response to us
        if id_ is None:
            return  # a notification
        if not isinstance(method, str):
            return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32600, "message": "invalid request: method must be a string"}})
        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32602, "message": "invalid params: expected object"}})
        params = params or {}
        try:
            if method == "initialize":
                version = params.get("protocolVersion", "2025-06-18")
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "waza", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tools()}
            elif method == "tools/call":
                tname = params.get("name")
                targs = params.get("arguments")
                if not isinstance(tname, str) or not tname:
                    return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32602, "message": "invalid params: name must be a non-empty string"}})
                if targs is not None and not isinstance(targs, dict):
                    return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32602, "message": "invalid params: arguments must be an object"}})
                targs = targs or {}
                if tname == "python" and not isinstance(targs.get("code", ""), str):
                    return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32602, "message": "invalid params: code must be a string"}})
                result = self.call(tname, targs)
            else:
                return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32601, "message": f"unknown method {method}"}})
        except Exception as e:
            return self.send({"jsonrpc": "2.0", "id": id_, "error": {"code": -32603, "message": str(e)}})
        self.send({"jsonrpc": "2.0", "id": id_, "result": result})


def serve(home=None, policy=None, python=None):
    # The protocol gets private copies of fds 0 and 1. Code that reads stdin sees /dev/null, and anything else that
    # writes to fd 1 (os.system, children) goes to stderr, so neither can disturb the protocol.
    rfile = os.fdopen(os.dup(0), "r", encoding="utf-8", errors="replace")
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", errors="replace")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)
    devnull_in = open(os.devnull)  # noqa: SIM115
    sys.stdin, sys.stdout = devnull_in, sys.stderr
    session = open_session(home, None, 600, policy, python)
    server = Server(session, out)
    try:
        for line in rfile:
            if line.strip():
                try:
                    msg = json.loads(line)
                except ValueError:
                    server.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                    continue
                server.handle(msg)
    finally:
        session.close()
        for f in (rfile, out, devnull_in):
            try:
                f.close()
            except OSError:
                pass
    return 0
