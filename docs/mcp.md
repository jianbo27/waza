# MCP

```sh
waza mcp
```

runs waza as an MCP server over stdio. Any MCP client gets the same persistent namespace and the same `make_tool`, so the tools it makes join the toolbox.

## What it exposes

- `python` takes `{"code": "..."}`, runs it in the namespace and returns what it printed plus the value of the last expression. The tool description lists the host tools and the made tools, and explains `make_tool`.
- Each made tool, as an MCP tool of the same name. Its input schema comes from the function signature: parameters annotated `str`, `int`, `float`, `bool`, `list` or `dict` get that JSON type, others accept any value, and parameters without defaults are required. Calling it runs `print(name(**arguments))` in the namespace.

A result has `isError: true` when the code raised. The namespace persists for the life of the server process. The server provides the built-in host tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) and uses the same home as the CLI (`--home`, `WAZA_HOME`, `./.waza`, `~/.waza`).

Code runs in the [sandbox](security.md#the-sandbox), as in the CLI: add `--net` to allow the network, `--python PATH` to choose the sandboxed interpreter, or `--no-sandbox` to run in the server's process.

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
