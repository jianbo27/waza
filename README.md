<img src="https://raw.githubusercontent.com/jianbo27/waza/main/site/assets/logo-square.png" alt="" width="88">

# waza

An agent that acts in Python and makes its own tools. A tool it makes and tests in one session is there in the next.

The [website](https://jianbo27.github.io/waza/) has a tour; the [documentation](https://github.com/jianbo27/waza/blob/main/docs/getting-started.md) has the details.

## Install

```sh
brew install jianbo27/tap/waza   # Homebrew (macOS & Linux)
uv tool install waza             # or: pipx install waza
waza update                      # check for updates and upgrade (or /update inside waza)
```

waza needs Python 3.10 or newer. Models go through the official `anthropic` and `openai` SDKs; the default interactive terminal UI runs on [`longbridge/nsh`](https://github.com/longbridge/nsh) (auto-downloaded and SHA-256 verified on first run, with a `prompt_toolkit` + `rich` fallback via `--tui classic`).

It runs on your own API key from the environment or `/connect` (built-in providers or any custom OpenAI- or Anthropic-compatible endpoint; see [models](https://github.com/jianbo27/waza/blob/main/docs/models.md#providers)), and `/model` switches models live. If you use [magpie](https://github.com/yetone/magpie), waza finds its gateway automatically (see [magpie](https://github.com/jianbo27/waza/blob/main/docs/magpie.md)); without it, nothing changes.

## Quick start

```sh
waza                              # open the default nsh terminal UI (/plan, /review, /commit, /memory, /mcp, /worktree)
waza --resume                     # resume the latest saved session (messages, goal, and Python namespace)
waza --worktree feat-cache        # work inside an isolated git worktree & branch (.waza/worktrees/feat-cache)
waza --tui classic                # force the classic prompt_toolkit + rich TUI fallback
waza -p "which files changed most this month?"   # one task; the answer goes to stdout
git diff | waza -p "review this" -o review.md    # pipe stdin context & write final answer to file
waza --goal "make the tests pass"                 # rounds of work until a check shows it is done
waza -m openai/<model>            # any provider/model (default anthropic/claude-opus-5-5)
waza -m magpie/<id>               # a model of magpie's gateway; waza models lists them
waza --sandbox read-only          # OS-enforced read-only local sandbox (workspace writes blocked)
waza --net                        # let sandboxed code use the network
waza tools                        # list, show, test, history, rollback, approve, rm, export, or import tools
waza mcp                          # serve the namespace and the made tools over MCP (stdio)
```

To give another agent the same namespace and toolbox, add waza as a stdio MCP server:

```json
{ "mcpServers": { "waza": { "command": "waza", "args": ["mcp"] } } }
```

## How it works

Each turn the model writes a Python block. Variables, functions, and a persistent `asyncio` event loop stay alive in the namespace between blocks, so dependent steps run in one block with native top-level `await`, `parallel()`, and `bg()` background jobs instead of one call each. Clipped block outputs stay retained in memory (`read_output(id, start, lines, grep=...)`) so the model can paginate or grep long logs without re-running commands.

The namespace runs in its own process inside the operating system's sandbox (Seatbelt on macOS, bubblewrap on Linux). Built-in file/shell tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) execute inside that sandbox: code can read files but not credential stores such as `~/.ssh`; it can write only in the working directory, the tools directory, extra `--add-dir` directories, and temp (or temp only with `--sandbox read-only`); it has no network unless you pass `--net` or type `/sandbox net on`; and your API keys aren't in its environment. Because the sandbox limits what a block can do, waza doesn't stop to ask before each one. While a task is running, typing a prompt and pressing `Enter` steers the active turn at the next safe step, and long `sh()` commands stream live progress into the working strip. Custom host tools (such as `llm` for bounded stateless sub-inferences over slices of context, `swarm`, or functions passed via `Agent(tools=...)`) stay in waza's own process and are called over a pipe. Instructions are loaded from `~/.config/waza/{WAZA,AGENTS}.md` and from each directory down to cwd (`WAZA.override.md` / `AGENTS.override.md` override `WAZA.md` / `AGENTS.md` / `CLAUDE.md`). See [security](https://github.com/jianbo27/waza/blob/main/docs/security.md).

When the model writes logic worth keeping, it calls `make_tool(fn, test)`. waza runs the test in a fresh namespace and keeps the function only if it passes; from then on the function is a tool in every session. Remaking a tool must still pass the tests it passed before, and every make/update/retire writes an append-only journal (`tools/history.jsonl` + `.history/`) so `waza tools rollback NAME [VERSION]` can re-verify and restore any earlier version.

waza counts which tasks use each tool and lists the most useful first. A tool that fails in 3 or more tasks, and more often than it works, is retired. After a recurring task that took two or more code blocks, or more than 8 lines of code, and made nothing, interactive sessions show a non-blocking tip to run `/learn` (or enable `/learn auto on`); headless runs (`-p`) ask the model once automatically.

For work that takes more than one answer, `/goal` (or `waza --goal`) runs rounds: after each one the model checks the goal by running code and says GOAL MET with the evidence, or NOT MET with what is left, which becomes the next round's task.

Long sessions stay within a token budget. What a task produced is in variables, which survive compaction, so the conversation only has to keep intent. When it fills up, waza first trims old outputs; if that isn't enough, the model writes a note to carry on from, and a list of the namespace goes under it. Messages that leave the conversation go to `transcript`, a list the model can search with Python.

Each tool is a plain `<name>.py` file with its test. Put a `.waza/` directory in a repository and everyone who runs waza there shares the tools. `waza mcp` serves each made tool as an MCP tool of its own, so other agents can call them.

## Embedding

```python
from waza import Agent

def get_orders():
    """All orders as dicts."""
    ...

agent = Agent(tools={"get_orders": get_orders}, home="./.waza")
result = agent.run("Net revenue of paid orders in NA")
print(result.answer, result.turns, result.made, result.used)
```

`model` can be `"provider/model"` or any callable that takes a message list and returns a string. Code runs in your process unless you pass `sandbox=True`, which puts the namespace in a sandboxed worker as the CLI does; your host tools stay in your process either way. See [embedding](https://github.com/jianbo27/waza/blob/main/docs/embedding.md).

## Documentation

- [Getting started](https://github.com/jianbo27/waza/blob/main/docs/getting-started.md): the terminal UI, commands, long sessions
- [Tools](https://github.com/jianbo27/waza/blob/main/docs/tools.md): making, testing, sharing and retiring
- [Embedding](https://github.com/jianbo27/waza/blob/main/docs/embedding.md): the Python API
- [Security](https://github.com/jianbo27/waza/blob/main/docs/security.md): the sandbox, and what it leaves open
- [MCP](https://github.com/jianbo27/waza/blob/main/docs/mcp.md) · [Models](https://github.com/jianbo27/waza/blob/main/docs/models.md) · [magpie](https://github.com/jianbo27/waza/blob/main/docs/magpie.md)
- [examples/orders.py](https://github.com/jianbo27/waza/blob/main/examples/orders.py): two sessions sharing one toolbox, with a scripted model or a real one

## Development

```sh
uv venv && uv pip install -e .
.venv/bin/python -m unittest discover -s tests
uvx ty check                                            # types, with ty
uvx ruff check --select F,B src tests scripts examples  # lint, with ruff
nsh check tui-nsh && nsh test tui-nsh                   # nsh TUI typecheck & tests
(cd tui-nsh && nsh build --release) && cp tui-nsh/.nsh/out/{bundle.js,app.json,capabilities.json} src/waza/nsh_tui/  # rebuild embedded nsh bundle
```

The sandbox tests run where a sandbox is available: macOS, or Linux with `bwrap` installed.

Before pushing to `main` or tagging a release, run `scripts/ci_local.sh`. It runs what CI runs: the tests on every Python version in the CI matrix, on this machine and on Linux in Docker (as a non-root user, with bubblewrap working), plus the type, lint, wheel and nsh checks. It takes about three minutes; `--no-docker` skips the Linux runs.

## License

Apache-2.0
