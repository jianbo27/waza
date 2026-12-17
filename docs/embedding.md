# Embedding

## Agent

```python
from waza import Agent

agent = Agent(
    model=None,        # "provider/model", a callable, a list of scripted replies, or None for WAZA_MODEL / the default
    tools=None,        # {name: function}; None means built-in tools (sh, read, read_many, edit, edit_many, grep, find_files, llm, swarm, remember, recall, mcp_tools, mcp_call); {} means none
    home=None,         # directory for tools/ and log.jsonl (default WAZA_HOME, then ./.waza, then ~/.waza)
    learn=True,        # ask for reusable tools after non-trivial tasks
    max_turns=100,     # model turns per task
    timeout=600,       # seconds per code block
    confirm=None,      # confirm(code) -> bool | str; a non-empty string declines with feedback to the model
    on_event=None,     # on_event(kind, data), see below
    context=None,      # token budget for the conversation; None means WAZA_CONTEXT, else the model's window up to 200,000
    compact=True,      # compact when the conversation nears the budget, or a request is too long for the window
    sandbox=None,      # None: code runs in this process; True or a sandbox.Policy: in a sandboxed worker
    instructions="",   # project instructions added to the system prompt (the CLI loads global + override/project WAZA.md / AGENTS.md / CLAUDE.md)
    check_done=False,  # ask once whether a reply without code really ends the task (waza -p turns this on)
    python=None,       # with a sandbox: the interpreter the namespace runs under (default: waza's own)
    defer_worker=False,# when True, start a local WorkerSession in a background thread (or defer CloudSession boot until the first run())
    ephemeral=False,   # when True, skip writing session files and log.jsonl to disk
)
result = agent.run("Net revenue of paid orders in NA")  # optional: images=[...] for multimodal input
agent.close()          # stops the worker process, if there is one
```

`run` can be called again on the same agent. The namespace and the conversation carry over, like one chat.

## The sandbox

The CLI sandboxes code by default; an embedding program opts in:

```python
from pathlib import Path

from waza import Agent
from waza.sandbox import Policy

agent = Agent(tools={"get_orders": get_orders}, sandbox=True)  # write in the working directory and tools/, no network
agent = Agent(sandbox=Policy(write=[Path("/data/out")], network=True))
agent = Agent(sandbox=Policy.default("./.waza", read_only=True))  # OS-enforced read-only workspace (temp only)
```

With a sandbox, the namespace lives in a worker process (see [security](security.md#the-sandbox)), which changes a few things:

- Host tools still run in your process. The arguments the model's code passes them must be JSON values (strings, numbers, booleans, `None`, lists, dicts); their return values are pickled back, so they can be any picklable object, and exceptions they raise reach the model's code as they are.
- A value passed to `submit` comes back as JSON; a value with no JSON form comes back as its `repr`.
- Output from `os.system`, child processes and C code reaches the model too, not just Python's `print`.
- A block that won't stop, or a worker that crashes, costs the namespace but not the agent: the next block runs in a new worker with the made tools loaded.

`agent.set_sandbox(policy)` changes the policy, or leaves the sandbox with `None`. Between sandboxed workers, the namespace moves to the new process (modules, functions and classes defined in the session, values that pickle); leaving the sandbox (`policy=None`) starts a fresh unsandboxed namespace rather than unpickling untrusted worker state on the host. It returns the names of variables that couldn't move, and the model is told what changed.
Other methods:

| Method | What it does |
|---|---|
| `compact(focus="")` | replaces the conversation with the model's note on it and a list of the namespace; returns `{"before", "after", "how"}` in tokens, where `how` is `"summary"`, or `"list"` when the note couldn't be written. Returns `None` when there is no conversation. Automatic compaction may also return `"trimmed"` |
| `clear()` | starts a new conversation; the namespace and tools stay |
| `switch_model(spec)` | uses another model from now on; the conversation starts over |
| `pursue(goal=None, rounds=10)` | works toward a goal in rounds until a check shows it is met (see [goals](getting-started.md#goals)); with no goal, carries on with the current one. Returns a `Goal` |
| `clear_goal()` | cancels any active goal, records the cancellation in conversation history, and persists the session |
| `save_session(include_namespace=True, force=False, *, background=False)` / `flush_saves()` | persists the current session snapshot (synchronously or in a background thread) or waits for background saves to finish |
| `reload_memory(notice="")` | reloads persistent project & global memories into the agent without busting the prompt cache |
| `set_sandbox(policy)` | runs code under another sandbox policy, or in this process with `None` |
| `resume(target="last")` | restores a saved session by id, index, prefix, or `"last"` |
| `fork(title=None)` | branches the current session and namespace into a new session id |
| `rename_session(title)` | sets a custom title on the current session |
| `pin(note)` / `unpin(index=None)` | pins or removes persistent context that survives compaction, resume, and fork |
| `checkpoint(name=None)` / `rewind(query=None, restore_files=False)` | saves or restores a named snapshot of conversation, namespace, pins, and optional git tracked files |
| `steer(text)` / `has_pending_steers()` / `drain_steers()` / `clear_steers()` | thread-safely queues, inspects, drains, or clears mid-turn user steering notes injected at the next safe turn boundary |
| `undo()` | rewinds the last user prompt and its follow-up messages |
| `learn_now()` | runs on-demand tool extraction for recent work |
| `context_breakdown()` | returns token and cache counts across system, skills, turns, code, and outputs |
| `activate_skill(skill)` / `deactivate_skill(name=None)` | activates or deactivates a `SKILL.md` skill for this session |
| `import_conversation(parsed)` | imports a parsed Claude Code or Codex CLI session |
| `close()` | stops the worker process and closes the REPL event loop |

A `Goal` has `text`, `met`, `rounds`, `evidence` (what the check that met it showed), `left` (what the last check found left to do) and `results` (the `Result` of each round's work). `agent.goal` is the current one.

`agent.used` is the size of the next request in tokens, as last measured; `agent.budget` is the budget; `agent.compactions` counts compactions; `agent.transcript` is the list of messages that left the conversation, also in the namespace as `transcript`. See [long sessions](getting-started.md#long-sessions).

`Result` fields:

| Field | Meaning |
|---|---|
| `answer` | the final reply text, or the value passed to `submit(value)`; `None` if the task didn't finish |
| `completed` | `False` if the task hit the turn cap or got three empty replies in a row |
| `turns` | model turns in the task, not counting the follow-up that asks for tools |
| `actions` | code blocks run (declined blocks don't count) |
| `lines` | non-blank lines of code run |
| `task` | the task text |
| `made` | tools kept during the task |
| `used` | made tools the task called |
| `retired` | tools retired at the end of the task |
| `usage` | token counts, e.g. `{"in": ..., "out": ..., "cached": ...}` |
| `ttft` | time to first token in seconds (streaming providers), or `None` |
| `tok_s` | output generation throughput in tokens/sec, or `None` |
| `exec_s` | total local/sandbox Python execution time in seconds |
| `early_cuts` | count of Python blocks stopped early right after the closing fence |
| `spec_saved_s` | seconds overlapped by speculative execution while the model finished streaming |

Events passed to `on_event(kind, data)`:

| Kind | Data |
|---|---|
| `wait` | `None`; a model call is about to start |
| `working` | `str` or `(verb, detail)` tuple; live working-strip status update (e.g. `("Sub-LLM", "#1 · ...")` or `"/py ..."`) |
| `stream` | a streamed prose chunk (`str`) from a streaming-capable model |
| `stream_thinking` | `{"chars": N}`; live reasoning character count while thinking streams |
| `stream_code` | `{"lines": N}`; live line count while a ```` ```python ```` block streams |
| `stream_reset` | `None`; clear any in-progress streamed text (e.g. before a retry or compaction) |
| `stream_end` | `None`; the current streaming model turn finished |
| `usage` | the token counts of the call that just ended, e.g. `{"in": ..., "cached": ..., "out": ...}` |
| `action` | the model's reply that contains code |
| `run` | `None`; the block is about to run |
| `progress` | throttled live output line (`str`) emitted while a `sh()` command runs |
| `steer` | a mid-turn user steering note (`str`) just consumed before the next model call |
| `output` | what the block printed, clipped |
| `answer` | the final answer (text or submitted value) |
| `note` | a reply during the follow-up that asks for tools, or a line saying that follow-up stopped |
| `learn` | `None`; the follow-up is about to start |
| `learn_hint` | `str` describing the earlier matching task in deferred-learn mode (interactive tip to run `/learn`) |
| `made` | the name of a tool just kept |
| `goal` | `{"round", "status"}` with status `"working"`, `"checking"`, `"met"` or `"not met"`; the last two add `"detail"`, the evidence or what is left |
| `compacting` | `None`; the model is about to write its note |
| `compact` | `{"before", "after", "how"}`, as returned by `compact()` |

## Host tools

Host tools are plain functions. The model sees each one as `name(signature): first docstring line`, so write a good docstring:

```python
def get_orders(region: str = "") -> list:
    """Orders as dicts with id, customer, region, status, amount, refund."""
    ...

agent = Agent(tools={"get_orders": get_orders}, home="./.waza")
```

Made tools may call host tools. Keep one home per set of host tools: a tool made against `get_orders` will not pass its test where `get_orders` does not exist.

## Your own key

To use a key and endpoint of your own without environment variables, pass a model object:

```python
from waza import Agent
from waza.models import Anthropic, OpenAI

agent = Agent(model=Anthropic("claude-opus-5-5", api_key=my_key))
agent = Agent(model=OpenAI("deepseek-chat", api_key=my_key, base_url="https://api.deepseek.com"))
```

Without them, a model named as `provider/model` uses the provider's environment variables, else what was saved with `/connect`. See [providers](models.md#providers).

## Custom models

`model` can be any callable that takes a list of messages and returns a string. The first message is the system prompt:

```python
def my_model(messages):
    # messages[0] == {"role": "system", "content": "..."}
    # then alternating {"role": "user"|"assistant", "content": str}
    return call_my_endpoint(messages)

agent = Agent(model=my_model)
```

To pass back provider-specific content or report tokens, return a `Reply`:

```python
from waza import Reply

def my_model(messages):
    r = call_my_endpoint(messages)
    return Reply(text=r.text, content=r.raw_content, usage={"in": r.input_tokens, "out": r.output_tokens})
```

`text` is what waza parses for code blocks. `content` is stored as the assistant message and sent back unchanged on the next turn; it defaults to `text`.

## Scripted models for tests

`waza.models.Mock` replays fixed replies, which makes the loop deterministic:

```python
from waza import Agent
from waza.models import Mock

model = Mock([
    "```python\nx = 6 * 7\nx\n```",
    "The answer is 42.",
])
result = Agent(model=model, tools={}, home=tmpdir, learn=False).run("what is 6 * 7?")
assert result.answer == "The answer is 42."
assert result.turns == 2
```

`Mock(path)` reads a JSONL file with one JSON string per line. `model.requests` holds every `(system, messages)` it received. When the script runs out it replies `(mock script exhausted)`. The CLI accepts the same files with `-m mock/<path>`.

## Session: the namespace without a model

`Session(home=None, tools=None, timeout=600, sandboxed=False)` is the namespace with the host tools, the made tools, `make_tool`, `find_tools`, `submit`, `read_output`, and the async/concurrent helpers (`parallel`, `bg`, `jobs`, `wait`, `cancel_job`); when `sandboxed=False`, saved tools under `tools/` are only auto-loaded if approved (pass `sandboxed=True` inside a sandboxed worker). `Agent` and the MCP server are both built on it. `waza.worker.WorkerSession(home=None, tools=None, timeout=600, policy=None, python=None, defer_start=False)` has the same methods (including sandboxed `rollback_tool(name, version=None)`) with the namespace in a sandboxed worker; both expose an optional `on_progress(line)` callback for live `sh()` progress streaming. Call `close()` when done.

```python
from waza import Session

s = Session(home="./.waza", tools={})
output, submitted, value = s.run("def add(a, b):\n    return a + b\nadd(2, 3)")
s.run('make_tool(add, "assert add(2, 3) == 5")')
used, retired = s.end_task()   # record use counts for the task
print(s.tools_text())
```

## Toolbox

`Toolbox(root, host=None, approved_only=False)` is the made-tool store on its own; `root` is `<home>/tools`. When `approved_only=True`, `load()` only executes tools whose SHA-256 hash is approved in `~/.config/waza/approved-tools.json`. It has `names()`, `stats()`, `make(name, source, test, force=False)`, `check(name, text)`, `load(ns)`, `history(name=None, limit=30)`, `rollback(name, version=None)` and `retire(name)`. `make` and `rollback` return `(kept, message)`. `check` runs a tool file and its test in a fresh namespace with the given host tools, and returns the error output, or `None` if it passes.
