# MCP

```sh
waza mcp
```

runs waza as an MCP server over stdio. Any MCP client gets the same persistent namespace and the same `make_tool`, so the tools it makes join the toolbox.

## What it exposes

- `python` takes `{"code": "..."}`, runs it in the namespace and returns what it printed plus the value of the last expression. The tool description lists the host tools and the made tools, and explains `make_tool`.
- Each made tool, as an MCP tool of the same name. Its input schema comes from the function signature: parameters annotated `str`, `int`, `float`, `bool`, `list` or `dict` get that JSON type, others accept any value, and parameters without defaults are required. Calling it runs `print(name(**arguments))` in the namespace.

A result has `isError: true` when the code raised. The namespace persists for the life of the server process. The server provides the built-in host tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) and uses the same home as the CLI (`--home`, `WAZA_HOME`, `./.waza`, `~/.waza`).

Code runs in the [sandbox](security.md#the-sandbox), as in the CLI: add `--net` to allow the network, `--sandbox read-only` to block workspace writes, `--add-dir DIR` for extra writable directories, `--python PATH` to choose the sandboxed interpreter, or `--no-sandbox` to run in the server's process.

## Client configuration

Most clients take a JSON entry like this:

```json
{
  "mcpServers": {
    "waza": { "command": "waza", "args": ["mcp"] }
  }
}
```

With a project toolbox, start the server in that directory or pass `--home`:

```json
{ "command": "waza", "args": ["mcp", "--home", "/path/to/project/.waza"] }
```

## New tools

When a `python` call keeps a tool, or a call ends with a tool retired, the server sends `notifications/tools/list_changed`. Clients that follow it list the tools again.

## Counting

Each `tools/call` counts as one task for the use counts in `index.json`. A tool called in that call gets one use; if it raised, one failure. Retirement works the same as in the CLI. Calls are not written to `log.jsonl`.

## Output

Code in the namespace cannot corrupt the protocol stream. The server keeps its own copies of stdin and stdout for protocol messages, gives code `/dev/null` as stdin, and points file descriptor 1 at stderr. Inside a call, printed output is captured and returned as the result; in the sandbox that includes output from `os.system` and child processes.

## Connecting external MCP servers

waza can also act as a stdio MCP client so code blocks can call external MCP tools directly from Python.

Configure servers in `<home>/mcp.json` (project) or `~/.config/waza/mcp.json` (global), or manage them in the TUI:

```text
/mcp add [--global] github npx -y @modelcontextprotocol/server-github
/mcp list
/mcp tools github
/mcp rm github
/mcp reload
```

In Python blocks, the model calls:

- `mcp_tools(server="")` to inspect configured servers and their tool schemas.
- `mcp_call(server, tool, args=None, timeout=60.0)` to invoke a tool on an external server.

External MCP servers start lazily as host-side subprocesses (with a cleaned environment plus any explicit `env` from `mcp.json`), outside the local OS sandbox. `.waza/mcp.json` is write-protected inside the sandbox.

A project's `.waza/mcp.json` comes with the repository, so a server defined there doesn't start until you approve it:

```text
/mcp list            # marks servers waiting for approval
/mcp trust github    # approve this definition
```

Until then `mcp_tools()` lists it as not started and `mcp_call()` raises an error that asks for `/mcp trust NAME`. Servers you add with `/mcp add`, and those in `~/.config/waza/mcp.json`, need no approval. An approval is kept in `~/.config/waza/mcp_trust.json`, which sandboxed code can't read or write, and covers the server's name, command, arguments and `env` in that project; change any of them and it needs approving again. It doesn't cover the files the command runs: a server started from a script in the project runs whatever the script holds at the time, and code in the sandbox can edit it.

On macOS any process can read the environment another process of yours started with, sandboxed code included, so a running server's `env` values are readable from the sandbox. Prefer servers that read their tokens from a file, or keep tokens out of `env` for servers you don't trust the sandbox with.

When a call is interrupted or times out, waza sends the server `notifications/cancelled` for it.
