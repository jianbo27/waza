# Getting started

## Install

```sh
brew install jianbo27/tap/waza   # Homebrew (macOS & Linux)
uv tool install waza             # or: pipx install waza
```

The default model is `anthropic/claude-opus-5-5`. Set `ANTHROPIC_API_KEY`, or sign in with `ant auth login`; the official SDK finds either. Or connect a provider in waza itself: with none connected, waza starts and says so, and `/connect` adds a built-in provider or any custom OpenAI- or Anthropic-compatible API endpoint and API key; `/model` then picks one of its models (see [providers](models.md#providers)). For other models see [models](models.md).

## The terminal UI

```sh
waza
```

In a terminal, `waza` opens the default `longbridge/nsh` terminal UI (falling back to the classic `prompt_toolkit` + `rich` UI when offline, unsupported, or when you pass `--tui classic`). Streaming replies, folded Python blocks, inline `copy`/`retry` actions, and output scroll above a multiline composer with a status rail showing the model, context share, tools, sandbox, and permission mode. While a task is running, long `sh()` commands stream their latest output line into the working strip; in `nsh`, the strip also shows the current step number, and typing a non-slash/`!` prompt + `Enter` steers the active turn at the next safe step (while `/cmd` and `!cmd` queue for after the turn). Press `Ctrl+O` to expand the latest code block, `Ctrl+Y` to copy the latest answer, `Ctrl+V`/`Alt+V` to paste a clipboard screenshot or text, `Ctrl+R` to search prompt history, `Ctrl+U` to clear the composer, `Ctrl+J` for a newline (`Esc+Enter`/`Shift+Enter` in classic TUI), `Shift+Tab` to cycle permission mode (`ask` / `auto` / `bypass`), `Tab` to apply slash/`@file` completions or next-sentence suggestions, `Esc` or `Ctrl+C` to stop active work, and (in `nsh`) double-`Esc` when idle with an empty composer to undo the last turn and load its prompt back for editing. History is stored in `history` in the waza home (`Up`/`Down` and `Ctrl+P`/`Ctrl+N` in both TUIs, omitted under `--ephemeral`). Mouse clicks, drag-select, and wheel scroll are enabled by default in `nsh` (`WAZA_MOUSE_HOVER=1` re-enables hover; `WAZA_NO_MOUSE=1` disables mouse capture). With `--plain`, or when input or output is a pipe, waza uses a plain line mode instead.

Each line you type is a task. The model replies with a Python block (only the first block in a reply runs), and waza shows it and runs it in the sandbox: a separate process that may write only in the working directory, the tools directory and temp, with no network. [Security](security.md) has the details; `/sandbox net on` allows the network, and `/sandbox read-only` makes the workspace strictly read-only at the OS level.

The sandbox is why waza doesn't ask before each block. With `/permission ask`, or without the sandbox (`--no-sandbox`), waza shows a static AST risk/intent summary (e.g. `read-only`, `edits src/app.py`, `sh("pytest -q")`, or high-risk `destructive` warnings) and asks before running:

- `Enter` or `y` runs it (in the default `nsh` TUI, keys arm after a brief pause in typing so type-ahead stays in your draft instead of answering accidentally).
- `n` declines; the model is told and can try something else.
- `f` (guide) declines with an inline feedback message telling the model what to do instead.
- `Shift+A` (`a` in classic TUI) runs this block and every later one without asking.
- `Ctrl+O` (`v` or `Ctrl-O` in classic TUI) expands a folded block before deciding; `Ctrl+Y` copies the block code; `Esc` stops the turn.

The output goes back to the model. When the model replies without a code block, that reply is the answer. A footer shows the turns, the tools used and made, and the tokens.

The namespace and the conversation last for the whole session, so a later task can use variables from an earlier one. Ctrl-C stops the current task; Ctrl-D quits.

## Commands

Type `/` to list them with a description.

| Command | What it does |
|---|---|
| `/help` | lists the commands |
| `!<cmd>` | runs a shell command directly in the workspace (0 tokens) |
| `/py CODE` | runs Python directly in waza's live namespace, respecting the sandbox (0 tokens) |
| `/vars [NAME]` | lists live variables or inspects one variable's type, shape, and preview (0 tokens) |
| `/jobs [cancel ID\|all]` | lists or cancels background REPL jobs started with `bg()` (0 tokens) |
| `@file[:L1-L2]` / `Ctrl+V` / `Alt+V` / drag-drop | attaches workspace files, line ranges, or images directly (paste screenshots with `Ctrl+V`/`Alt+V`, drop an image file alone, or use `@path` / quotes when mixing an image path with prose) |
| `/tools [show\|test\|history\|rollback\|approve\|rm\|export\|import]` | list, inspect, test, audit history, verified-rollback, approve, retire, export, or sandbox-import saved tools (0 tokens) |
| `/plan [TASK\|go\|clear]` | draft a read-only implementation plan before editing; `/plan go` executes it |
| `/review [BASE\|--staged\|PATH]` | review git changes for P0/P1/P2 bugs and security risks (strips `.env`/keys; 0 tokens on clean tree) |
| `/commit [-a\|--all] [HINT]` | draft a Conventional Commit message from git diff and commit only after explicit approval |
| `/init [--force] [WAZA.md\|AGENTS.md]` | inspect the repository and generate concise project instructions |
| `/memory [add\|global\|search\|rm\|clear]` | persistent project & global memory injected across sessions (also `remember()` / `recall()` in Python) |
| `/mcp [list\|tools\|trust\|add [--global]\|rm\|reload]` | connect external stdio MCP servers (`.waza/mcp.json`) and call them via `mcp_call(server, tool, args)` |
| `/worktree [list\|new\|switch\|rm]` | isolate work in a dedicated git worktree & branch with sandbox auto-rebound (also `waza --worktree [NAME]`) |
| `/usage` | tokens this session and all time, how full the context is, and how the number of code blocks per task has changed |
| `/cost` | estimated USD spend this session and all time, including prompt-cache savings |
| `/context` | token breakdown across system, skills, messages, code, outputs, and cache |
| `/perf` | live speed telemetry: TTFT, tok/s, prompt-cache hit rate, early cuts, speculative execution, and sub-LLM calls (0 tokens) |
| `/compact [focus]` | replaces the conversation with a short note now; see [long sessions](#long-sessions) |
| `/sandbox [on\|read-only\|off\|net\|e2b\|daytona\|sync\|pull]` | manages local OS (writable or read-only) or cloud (E2B / Daytona) sandboxes; variables transfer across sandboxed workers, while leaving the sandbox starts a fresh host namespace |
| `/goal [GOAL\|clear]` | works toward a goal in rounds until a check shows it is met; see [goals](#goals) |
| `/swarm TASK` | asks the model to split the task into independent parts and run them as parallel sub-agents |
| `/model [provider/model] [effort]` | shows the model and the connected providers' models; switches to one (the conversation starts over, the namespace stays); or sets the reasoning effort |
| `/connect [NAME\|URL] [URL] [openai\|anthropic]` | connects a built-in provider or a custom OpenAI/Anthropic API endpoint and API key; see [providers](models.md#providers) |
| `/disconnect NAME` | forgets a provider |
| `/permission [ask\|auto\|bypass]` | ask before each code block, auto-run in sandbox, or bypass prompts and sandbox (`Shift+Tab` cycles) |
| `/code [N\|fold\|expand\|list]` | expands or folds Python code blocks (`Ctrl-O` expands the latest) |
| `/theme [NAME]` | picks from 8 dark and light palettes (live preview in picker) |
| `/resume [ID\|last]` | restores a saved session (conversation, goal, and Python namespace) |
| `/fork [TITLE]` | branches the current conversation and namespace into a new session |
| `/rename TITLE` | gives the current session a custom title for `/resume` and `/search` |
| `/search QUERY` | full-text search across saved sessions with pick-to-resume |
| `/skills [NAME\|show NAME\|off\|list]` | discovers and activates `SKILL.md` agent skills |
| `/import [claude\|codex\|last\|PATH]` | imports a Claude Code or Codex CLI session |
| `/learn [now\|auto on\|auto off]` | extracts a tested tool on demand or toggles automatic reflection |
| `/copy [answer\|code\|#N]` | copies the latest answer or Python block to clipboard (`Ctrl-Y` copies the latest answer; every answer also has a Copy button) |
| `/share [answer\|html [PATH]\|gist]` | copies a shareable Q&A Markdown card, exports a standalone HTML report, or publishes a secret GitHub Gist |
| `/pin [NOTE\|@file\|rm N\|clear]` | pins persistent session context that survives `/compact`, `/resume`, and `/fork` |
| `/checkpoint [NAME]` | saves a named snapshot of conversation, namespace, pins, and git tracked state |
| `/rewind [NAME\|#N] [--files]` | rewinds conversation and namespace (and optionally git files with `--files`) to a checkpoint |
| `/test [ARGS\|--fix]` | auto-detects and runs project tests locally (0 tokens) |
| `/fix [HINT]` | hands the last failed `/test` or `!<cmd>` output straight to the model to diagnose and fix |
| `/export [PATH]` | exports the conversation and code blocks to Markdown |
| `/diff [args]` | shows workspace `git status` and `git diff` (0 tokens) |
| `/doctor` | local diagnostics across TUI, sandbox, Python, providers, tools, skills, and git |
| `/update [check\|now]` | check for new `waza` releases and upgrade using the detected installer (`brew`, `uv`, `pipx`, `pip`, or `git`) |
| `/retry [NUDGE]` | rolls back and re-runs the last prompt cleanly with an optional extra instruction |
| `/undo` | rewinds the last user prompt and reply while keeping the earlier cache prefix (double-`Esc` when idle in `nsh` also loads the prompt back into the composer) |
| `/clear` | starts a new conversation; variables and tools stay |
| `/exit` | quits |

## Long sessions

A conversation can't grow forever: past a point every turn costs more and the model works worse. waza keeps it within a token budget of 200,000 tokens, or the model's context window if that is smaller (128,000 when waza doesn't know the window). `WAZA_CONTEXT` sets another budget.

Compaction leans on the namespace. What a task produced is in variables, and variables survive, so the conversation only has to keep intent: what you asked for, what was decided, what comes next.

- Before a task starts, waza compacts once the conversation is past 60% of the budget. Nothing is in flight then, so little can be lost.
- During a task, it compacts past 85%, before the next model call.
- It tries trimming first: outputs older than the latest three, if 400 characters or longer, are replaced by a pointer. If that gets the conversation under 40% of the budget, it stops there, without a model call.
- Otherwise the model writes a note to itself: your requests and preferences, each task and its result, facts that no variable holds, decisions, and the next step. The request for the note continues the same conversation, so it reads from the prompt cache. The conversation is then replaced by the note, your last ten tasks (whitespace collapsed, up to 300 characters each), a list of the namespace with each variable's type, size and the start of its value, and, mid-task, the task and its latest output.
- Nothing is deleted. Every message that leaves the conversation goes to `transcript`, a list of `{"role", "text"}` dicts in the namespace, and the model is told it can search it with Python.
- If a provider rejects a request as too long for its window, waza compacts and sends it once more.

`/usage` shows how full the context is and how many times it has been compacted. `/compact the API design` compacts now and asks the note to give the most room to the API design.

## Goals

A task ends when the model answers. A goal ends when the model can show it is done:

```
/goal make the test suite pass on Python 3.10 and 3.14
```

waza runs the goal in rounds. Each round is a task: the model works on it, then checks the goal against the actual state by running code (tests, files, outputs) and starts its reply with GOAL MET and the evidence, or NOT MET and what is left. What is left becomes the next round's task. A check that gives no verdict is asked once for one.

It stops when a check says GOAL MET, or after 10 rounds. Ctrl-C pauses it. `/goal` alone carries on with the current goal or shows the evidence once it is met, and `/goal clear` drops it. The goal is kept word for word through compaction, and the status bar shows the round.

From a script, `waza --goal "GOAL"` does the same and prints the evidence to stdout; it exits 0 when the goal is met and 1 when it isn't after `--rounds` rounds (default 10).

## One task

```sh
waza -p "count the TODO comments under src/"
git diff | waza -p "review these changes" -o review.md
```

The answer goes to stdout: text as it is, a value passed to `submit` as JSON. The code and its output go to stderr. `-p -` reads the entire task from stdin; when stdin is piped alongside `-p "TASK"`, piped stdin (up to 200,000 characters) is automatically appended in a `<stdin>` block. Pass `-o FILE` / `--output-last-message FILE` to write the final answer cleanly to a file (works alongside `--json`), and `--ephemeral` to skip persisting session history and `log.jsonl`.

Nobody is there to say "keep going", so when the model replies without code, waza asks it once whether the task is finished and its result checked; the model replies `done` or carries on. This catches a reply that only announces what the model is about to do. `--goal` has its own check after each round instead.

The exit code is 0 with an answer, 1 without one (the turn cap, three empty replies in a row, or an error such as a provider failure), and 130 after Ctrl-C.

With `--json`, stdout carries every event as one JSON line instead (`{"event": "action", "data": ...}` and so on), including a `usage` record after each model call, and ending with a `result` record: answer, completed, turns, code blocks, tools used and made, and token counts. `--goal` ends with a `goal_result` record. This is the form for programs that drive waza.

## Options

| Option | Meaning |
|---|---|
| `-p TASK` | run one task and print the answer |
| `-r, --resume [ID]` | resume the latest or a specific saved session |
| `-w, --worktree [NAME]` | work in an isolated git worktree & branch (`.waza/worktrees/NAME`) |
| `--goal GOAL` | work in rounds until a check shows the goal is met; print the evidence |
| `--rounds N` | at most N rounds for `--goal` (default 10) |
| `-m provider/model` | the model, e.g. `anthropic/claude-sonnet-5-5`, `openai/<model>` or `magpie/<id>` |
| `-y` | run code without asking first |
| `--bypass` | bypass permission prompts and the OS sandbox |
| `--net` | let local sandboxed code use the network |
| `--sandbox {local,read-only,e2b,daytona,off}` | choose local OS sandbox (writable or read-only), E2B cloud microVM, Daytona cloud workspace, or off (`WAZA_SANDBOX`) |
| `--sandbox-template NAME` | optional custom E2B template or Daytona snapshot/image (`WAZA_SANDBOX_TEMPLATE`) |
| `--add-dir DIR` | grant local OS sandbox write access to an extra directory outside the workspace (repeatable; refuses `~`, `/`, and credential paths) |
| `-o, --output-last-message FILE` | with `-p` or `--goal`, write the final answer or evidence cleanly to `FILE` (works alongside `--json`) |
| `--ephemeral` | do not persist session files or `log.jsonl` to disk |
| `--no-sandbox` | run code in waza's own process, with your permissions |
| `--timeout SECONDS` | how long one code block may run (default 600) |
| `--max-turns N` | model turns per task (default 100) |
| `--json` | with `-p` or `--goal`, print events as JSON lines on stdout |
| `--python PATH` | the interpreter sandboxed code runs under (default: the project's own; see below) |
| `--no-learn` | don't ask for reusable tools after a task |
| `--tui {nsh,classic,auto}` | terminal UI backend (default: `nsh`; `classic` for `prompt_toolkit` fallback) |
| `--plain` | plain line mode instead of the terminal UI |
| `--home DIR` | where tools and the log live |
| `--force` | with `waza tools export`, overwrite an existing target file |
| `--version` | print the installed waza version |

Interactive sessions also check for new `waza` releases asynchronously in the background (cached in `~/.cache/waza/update.json` for 30 minutes) and display a welcome-page update notice and header badge when a newer version is available. Run `/update` or `waza update` (or `waza update --check` / `waza update -y`) to upgrade; set `WAZA_NO_UPDATE_CHECK=1` to disable automatic background checks.

## Project instructions

waza loads optional global personal instructions from `~/.config/waza/WAZA.md` (or `~/.config/waza/AGENTS.md`), followed by project instructions in each directory from the git root down to the working directory. Within each directory, local override files (`WAZA.override.md`, then `AGENTS.override.md`) take precedence over shared files (`WAZA.md`, `AGENTS.md`, `CLAUDE.md`), added outermost first up to 20,000 characters. Symlinks are ignored. Run `/init` to generate a starter `WAZA.md` for the current repo.

## The project's Python

With the sandbox on, code runs under the project's own interpreter when there is one: an activated virtualenv, else `.venv` in the working directory or at the git root, if its `pyvenv.cfg` says Python 3.10 or newer. waza reads that file rather than running the interpreter, since code in the sandbox can write `.venv`. `waza tools test` and `waza mcp` use the same interpreter. Code can then import the project's packages. Only waza's own package is added to that interpreter's path, not waza's dependencies, so the project's versions are the ones it sees. `--python PATH` picks another interpreter, and `/sandbox` shows which one is in use.

## Where things live

waza uses `--home`, then `WAZA_HOME`, then `./.waza` if the current directory has one (parent directories aren't searched), then `~/.waza`.

```
<home>/               (./.waza in a project, or ~/.waza)
  tools/<name>.py     one file per made tool: the function and its test
  tools/index.json    use counts per tool
  tools/history.jsonl append-only mutation journal for /tools history & rollback
  tools/.history/     versioned tool snapshots verified before rollback
  tools/retired/      tools that were retired, with a timestamp in the name
  sessions/           saved session transcripts, metadata, and namespace snapshots for /resume
  memory.json         persistent project memories in a project ./.waza/ (shared ~/.waza stores them per-repo under ~/.waza/projects/<hash>/memory.json; global memories live in ~/.config/waza/memory.json)
  mcp.json            project external stdio MCP server definitions (/mcp)
  worktrees/          isolated git worktrees created by --worktree / /worktree (project .waza/ only)
  log.jsonl           one line per task: turns, code blocks, tools used and made, tokens;
                      and one per /compact between tasks, with its tokens
  history             what you typed in the terminal UI
```

In a project's `.waza/`, waza also writes a `.gitignore` so that only the tools are shared: `history`, `log.jsonl`, `sessions/`, `memory.json`, `memory.lock`, `worktrees/`, `tools/index.json`, `tools/.index.lock`, `tools/history.jsonl`, `tools/.history/`, `tools/retired/` and `.import/` stay out of git.

## Watching it get better

```sh
waza tools
```

The first line shows how many tasks have run, what share of them reused a made tool, and, once there are at least six tasks, the average number of code blocks per task in the earliest tasks against the latest (up to ten of each). Then each tool with its signature, docstring, use and failure counts, and version.

See [tools](tools.md) for the rest of the `waza tools` commands.
