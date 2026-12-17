# Tools

Two kinds of tools sit in the namespace. Built-in/host tools come from whoever runs waza: the CLI provides `sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`, `llm`, `swarm`, `remember`, `recall`, `mcp_tools`, and `mcp_call`, described below, and an embedding program passes its own (see [embedding](embedding.md)). Made tools are functions the model wrote, tested and kept; the system prompt marks them `[made]`.

## The CLI's host tools

`sh(cmd, timeout=600)` runs a shell command and returns what it printed, stdout then stderr, with `[exit N]` added when it fails. A command still running after `timeout` seconds is stopped, and `sh` returns its output so far with `[stopped after Ns]`. With the sandbox on, `sh` runs inside it. In interactive sessions, long-running commands also stream throttled live output lines to the TUI working strip without changing the returned output.

`read(path, start=1, lines=400)` returns lines of a text file with their numbers, and says how to read on when there are more.

`read_many(paths, start=1, lines=200)` reads several files in one call, returning each file's numbered contents with headings.

`edit(path, old, new, count=1)` replaces `old` with `new` in a file. It matches exact text first; for single-occurrence edits (`count=1`), it also tolerates CRLF/LF line-ending mismatches (preserving the file's endings) and unique trailing-whitespace differences. It raises an error—including a line-numbered closest-match excerpt when a similar block exists—and changes nothing when `old` isn't found or occurs a different number of times than `count`; `count=0` replaces every occurrence. A plain `str.replace` that finds nothing changes nothing without a word, which is how an edit gets lost.

`edit_many(edits)` applies a sequence of `(path, old, new[, count])` edits atomically per file (and skips nothing silently).

`grep(pattern, path=".", glob=None, ignore_case=False, max_results=60, context=0)` searches text files with regex and returns `path:line: text` matches.

`find_files(pattern="*", path=".", max_results=200)` lists matching files under `path` while skipping `.git` and dependency caches.

`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep` and `find_files` run inside the sandbox.

`llm(prompt, context=None, *, as_json=False)` runs a stateless, budget-bounded sub-inference over explicit `context` in waza's host process without polluting the main conversation or its prompt cache. Context is placed before the task (with an Anthropic prompt-cache breakpoint when supported), so sibling calls over shared data—especially inside `parallel()`—reuse the cached prefix. With `as_json=True`, the response is parsed as JSON with one bounded repair turn on malformed output. Per-task limits default to `WAZA_LLM_MAX_CALLS=24` (`6` inside `swarm` sub-agents) and `WAZA_LLM_MAX_TOKENS=250000`, and usage folds into the task's token totals.

`swarm(tasks, timeout=900)` runs each task string as its own `waza -p` sub-agent and returns their answers in order. Up to eight run at once. Each starts with an empty namespace and sees only its own string, so each string must say everything the sub-agent needs. Sub-agents use the same model and home, so they load the made tools and can make new ones, and each adds a row to `log.jsonl`. They run with `-y --no-learn` in a sandbox with the same settings, and can't start swarms of their own. `swarm` needs a model given as `provider/model`, so it doesn't work with a model passed as a Python function. `/swarm TASK` asks the model to split a task this way.

`remember(note, scope="project")` and `recall(query="")` save and search persistent cross-session memories (see `/memory`). When sandboxed, `remember` and `recall` stay scoped to project memory; use `/memory global` in the TUI for global preferences.

`mcp_tools(server="")` and `mcp_call(server, tool, args=None, timeout=60.0)` inspect and call external stdio MCP servers configured via `/mcp` or `mcp.json` (see [MCP](mcp.md#connecting-external-mcp-servers)).

## Making a tool

The model defines a function in a code block, then calls `make_tool`:

```python
def net_paid(orders):
    """Net revenue (amount minus refund) of paid orders."""
    return sum(o["amount"] - o["refund"] for o in orders if o["status"] == "paid")

make_tool(net_paid, """
assert net_paid([{"amount": 10, "refund": 1, "status": "paid"}]) == 9
assert net_paid([{"amount": 10, "refund": 0, "status": "void"}]) == 0
""")
```

`make_tool(fn, test, force=False, new=False)` keeps `fn` only if all of these hold:

- The name is a valid identifier, does not start with `_` or `test_`, and isn't one of waza's own names (`submit`, `make_tool`, `find_tools`, `transcript`, `parallel`, `bg`, `jobs`, `wait`, `cancel_job`, `read_output`, or a host tool).
- `test` is a string of assertions, a list of assertion strings, or a zero-argument test function; it must parse, contain at least one `assert`, and call the function by name. A multi-line string literal in the test is refused, because the test is indented into a function and that would change the string; build such strings with `\n`.
- The function and the test pass in a fresh namespace that holds only the host tools and the other made tools. Anything the function needs from the session (a variable, an import done in an earlier block) makes it fail here. Imports belong inside the function.
- If a tool with that name exists, its earlier tests pass too, unless `force=True`.

`make_tool` prints what happened. On success the tool replaces the session's copy of the function and is available in every later session. On failure it prints the error output of the test.

`fn` can be the function or its name. The source comes from the latest `def` of that name in the session. Calling `make_tool` on an existing tool without redefining it adds new tests to the current source.

The tool list in the system prompt is built when a session starts, so a tool made mid-session appears there from the next session on; in the session that made it, it is already in the namespace.

Made tools may call host tools and each other.

## The file

Each tool is one file, `<home>/tools/<name>.py`:

```python
def net_paid(orders):
    """Net revenue (amount minus refund) of paid orders."""
    return sum(o["amount"] - o["refund"] for o in orders if o["status"] == "paid")


def test_net_paid():
    assert net_paid([{"amount": 10, "refund": 1, "status": "paid"}]) == 9
    assert net_paid([{"amount": 10, "refund": 0, "status": "void"}]) == 0
```

You can edit it by hand. Keep the layout: the function, two blank lines, then `def test_<name>():`. The first docstring line is what the model sees in the tool list.

## Commands

```sh
waza tools               # every tool, most useful first, with use counts
waza tools show NAME     # print the file
waza tools test          # run every tool's test in a fresh namespace; exit 1 if any fail
waza tools history [NAME]          # inspect the append-only tool mutation journal
waza tools rollback NAME [VERSION] # re-verify a prior snapshot in the sandbox and restore it
waza tools approve NAME [NAME...]  # approve saved tool(s) to run outside the sandbox
waza tools rm NAME                 # retire a tool
waza tools export NAME [PATH] [--force]  # export a tool as a portable .py file
waza tools import PATH             # verify inside the sandbox via make_tool and install
```

Inside an interactive session, `/tools [show NAME | test [NAME] | history [NAME] | rollback NAME [VERSION] | approve NAME [NAME...] | rm NAME | export NAME [PATH] [--force] | import PATH]` exposes the same operations at 0 tokens.

`waza tools test` and `waza tools rollback` provide the built-in host tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) and run inside the sandbox unless you pass `--no-sandbox`. Every `make_tool`, update, retirement, and rollback records a snapshot under `tools/.history/` (up to 50 snapshots per tool, symlinks refused) and appends an entry to `tools/history.jsonl`; rollback refuses snapshots whose fresh-namespace tests fail and can also restore retired tools. Tools that depend on `swarm` or on an embedding program's host tools fail in standalone CLI tests; test them from that program with `Toolbox.check`.

## Use, ranking and retirement

Each loaded tool is wrapped to record whether a task called it and whether it raised. At the end of a task, `tools/index.json` is updated:

| Field | Meaning |
|---|---|
| `uses` | tasks that called the tool |
| `fails` | tasks in which the tool raised |
| `last` | when it was last used |
| `last_task`, `born` | the task count when it was last used, and when it was kept |
| `made` | when it was first kept |
| `updated` | when it was last remade |
| `version` | how many times it has been kept |

`index.json` also counts every task (`_tasks`), and the tools' ages are measured in tasks, not days. Each tool has a tier, which `waza tools` shows:

| Tier | Meaning |
|---|---|
| core | used in 3 tasks or more, and failed in fewer than half of them |
| used | used at least once |
| new | not used by any task since it was kept |
| dormant | not used in the last 50 tasks |

The prompt lists tools core first, then used, then new, and within a tier by `uses - 2 * fails` divided by how long the tool has sat idle; it shows the top 40 and leaves the dormant out, saying how many there are. `find_tools(query)` searches all made tools, the dormant too: it returns those whose name, signature and first docstring line contain every word of the query.

A tool is retired when no task uses it within 10 tasks of being kept, or when `fails >= 3` and `fails * 2 > uses`: its file moves to `tools/retired/<name>.<timestamp>.py`, its counts are dropped from `index.json`, and it leaves the namespace. `waza tools rm NAME` does the same by hand. To bring one back, move the file back to `tools/<name>.py`; it starts with fresh counts.

## Sharing

waza uses `./.waza` when the current directory has one. Create it in a repository, run waza there, and commit the tools it makes:

```sh
mkdir .waza
waza                      # tools made now go to .waza/tools/
git add .waza/tools
```

waza writes `.waza/.gitignore` so that `index.json` (use counts), `.index.lock`, `history.jsonl`, `.history/`, `retired/`, `sessions/`, `memory.json`, `memory.lock`, `worktrees/`, `.import/`, `log.jsonl` and `history` stay per person. Remove `tools/index.json` from it if you want shared ranking.

Everyone who runs waza in the repository runs these tools inside the sandbox. When running *outside* the sandbox (`--no-sandbox` / `/permission bypass`), waza only loads tool files whose exact contents were created outside the sandbox or explicitly approved with `waza tools approve NAME` (or `/tools approve NAME` after inspecting via `waza tools show NAME`); approvals live in `~/.config/waza/approved-tools.json`. Review committed tools like any other code.

## Async and concurrent helpers

Code blocks also have built-in concurrency primitives in the persistent namespace:

- Top-level `await`, `async for`, and `async with` run on a persistent session `asyncio` event loop, so async clients and pools survive across blocks.
- `parallel(fn, items, max_workers=None, timeout=None, return_exceptions=False)` or `parallel([tasks...])` runs sync callables, coroutines, or host-tool calls concurrently and returns results in input order.
- `bg(fn_or_coro, *args, name=None, **kwargs)` launches a persistent background `Job` with isolated output capture (`job.output`, `await job`, `job.result()`). Inspect, wait on, or stop jobs with `jobs()`, `wait()`, `cancel_job()`, or `/jobs` at 0 LLM tokens.
- `read_output(id=None, start=1, lines=200, grep=None)` paginates or regex-searches full outputs that were clipped from earlier code blocks (kept in a bounded in-memory ring buffer: up to 16 entries, 2M chars per entry, 8M chars total) so the model can inspect the middle of a long test or build log without re-running it.

## When waza asks for a tool

Most work is one-off, so waza doesn't ask for a tool the first time a kind of work comes up; it notices the second time. After a completed task that took two or more code blocks, or more than 8 lines of code, and made no tool, waza notes what the code imported and called, leaving out builtins, its own functions and made tools. When half or more of that matches a task among the last 100 that did the same, interactive sessions show a non-blocking tip so you can run `/learn` on demand (or opt into automatic reflection with `/learn auto on`); headless runs (`-p`) ask the model once automatically, adding at most three turns. `--no-learn` (or `Agent(learn=False)`) turns it off. The notes are kept in `index.json` under `_seen`.

The prompt puts the order plainly: use a made tool, else extend one that almost fits, else do the work in a block, and make a new tool only when the work comes back. `make_tool` turns away a tool whose name and docstring share half their words with a tool already made, and says which one to extend; `make_tool(fn, test, new=True)` keeps it anyway.
