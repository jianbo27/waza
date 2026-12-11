# Security

waza runs code that a model writes. By default that code runs in a sandbox. This page covers what the sandbox allows, what it leaves open, and the other checks.

## The sandbox

The namespace lives in a separate worker process, and the worker runs inside the operating system's sandbox: Seatbelt (`sandbox-exec`) on macOS, bubblewrap (`bwrap`) on Linux. Built-in file and shell tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) execute inside that worker; waza's own process keeps the model calls, the terminal UI, and host-proxied tools (`swarm`, `remember`, `recall`, `mcp_tools`, `mcp_call`, or custom `Agent(tools=...)`), talking to the worker over a pipe.

Code in the sandbox, including `sh` commands and the programs they start:

- can read files, except these credential stores in your home directory: `.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.password-store`, `.config/gcloud`, `.config/gh`, `.config/anthropic`, `.config/waza` (where `/connect` saves your keys), `.config/magpie` and, on macOS, `Library/Keychains`. It can't write, move or replace them either, even when the working directory holds one;
- can write only in the working directory, the tools directory (`<home>/tools`), its own temporary directory, `/tmp` (on Linux a private one that goes away with the worker), and the directories listed in `WAZA_SANDBOX_WRITE`, separated by `:`. When the working directory is your home directory or `/`, it is not writable;
- can't write `.git/hooks`, `.git/config`, `.envrc`, or waza's own private metadata under `.waza/` (`sessions`, `.import`, `log.jsonl`, `history`, `.gitignore`, `memory.json`, `mcp.json`), even inside the working directory, because git, direnv, and waza read them outside the sandbox. `git add` and `git commit` work; `git init` and `git config` don't;
- has no network unless you allow it. With the network allowed it can make IP connections, but still can't connect to Unix sockets such as Docker's;
- gets waza's environment minus every variable whose name contains `KEY`, `TOKEN`, `SECRET`, `PASSW`, `CREDENTIAL`, `AUTH` or `COOKIE`, so your API keys aren't there. On macOS, code can also read the environment any of your processes *started* with, and no sandbox rule stops that; so when waza starts with such variables, it starts itself again without them and keeps their values in memory only, and hands sub-agents theirs over an unlinked file descriptor. Keys exported in your shell are still in the starting environment of other programs you run from it; keys saved with `/connect` are in a file the sandbox can't read;
- can't send Apple Events or launch apps on macOS, since both would run code outside the sandbox. On Linux it runs in its own PID namespace and terminal session.

When a block's output looks like the sandbox stopped it, waza adds a line to the output that says what the sandbox allows. The model can then tell you what it needs instead of looking for a way around it.

Arguments that sandboxed code passes to host tools cross the pipe as JSON, and nothing the worker sends back is unpickled, so the worker can't make waza's process run code.

### Changing it

| | |
|---|---|
| `waza --net` | allow the network |
| `waza --sandbox {local,e2b,daytona,off}` | choose local OS sandbox, E2B/Daytona cloud sandbox, or off |
| `waza --sandbox-template NAME` | specify a custom E2B template or Daytona snapshot |
| `waza --no-sandbox` | run code in waza's own process, with your permissions |
| `waza --bypass` | disable both permission prompts and the OS sandbox |
| `/sandbox` | pick or show what the sandbox allows |
| `/sandbox net on` / `/sandbox net off` | allow or stop the network |
| `/sandbox e2b` / `/sandbox daytona` | switch to a remote E2B or Daytona cloud sandbox |
| `/sandbox sync` / `/sandbox pull` | upload workspace files to or download a file from the active cloud sandbox |
| `/sandbox off` / `/sandbox on` | leave or return to the sandbox |

A change in the terminal UI starts a new worker. Between sandboxed workers, imported modules, functions and classes defined in the session, and values that pickle move over; leaving the sandbox (`/sandbox off` or `/permission bypass`) starts a fresh host namespace instead of unpickling worker state into the host process. waza names any variable that couldn't move, and tells the model what changed.

`waza -p`, `waza mcp`, `waza tools test` and swarm sub-agents use the same sandbox and take the same flags. Where no sandbox is available (Linux without bubblewrap: `apt install bubblewrap`), waza says so and runs code in its own process.

### What it leaves open

- Host-proxied tools (`swarm`, `remember`, `recall`, `mcp_tools`, `mcp_call`, and custom `Agent(tools=...)`) run in waza's process outside the sandbox, called with arguments the model chose. `swarm` sub-agents run in sandboxes of their own with the same settings; sandboxed `remember()`/`recall()` stay restricted to project scope (never reading or writing `~/.config/waza/memory.json`); external stdio MCP servers configured via `/mcp` run as host-side subprocesses with a cleaned environment outside the sandbox.
- Reading is broad. Code can read your source, your shell history and any file outside the list above, and what a block prints goes to the model's provider.
- The working directory is writable, so code can change or delete files in your project. Keep it under version control.
- A bug in Seatbelt, bubblewrap or the kernel is outside waza's reach.

## Confirmation

- With the sandbox on, blocks run without asking, because the sandbox limits what they can do. `/permission ask` asks before each block anyway.
- Without the sandbox, waza asks `run this block? [Y/n/a/v · Ctrl-O view]` before each block (`v` or `Ctrl-O` expands a folded block). `a` stops asking for the rest of the session, as do `/permission auto` and `-y`.
- `/permission bypass` (or `--bypass`, or cycling with `Shift+Tab`) disables both prompts and the OS sandbox; leaving `bypass` restores the sandbox.
- When input is not a terminal (a script, a pipe, a CI job), blocks run without asking.
- `waza mcp` runs whatever the client sends; approval, if any, is the client's job.
- Embedding programs decide with `Agent(confirm=...)`. The default is to run without asking.

Declining a block tells the model "The user declined to run this block." and lets it continue.

## Cloud sandboxes (E2B & Daytona)

For full remote microVM/container isolation without relying on local Seatbelt/bubblewrap, install an optional extra (`uv pip install 'waza[e2b]'`, `'waza[daytona]'`, or `'waza[cloud]'`), connect an API key (`/connect e2b` or `/connect daytona`, or set `E2B_API_KEY` / `DAYTONA_API_KEY`), and start with `waza --sandbox e2b` / `waza --sandbox daytona` (or switch mid-session with `/sandbox e2b` / `/sandbox daytona`; `WAZA_SANDBOX` and `WAZA_SANDBOX_TEMPLATE` set defaults). Use `/sandbox sync` to upload safe non-secret workspace files (symlinks, `.git`, and credential/env files are skipped) and `/sandbox pull <remote_path>` to download outputs back into the current workspace with path-traversal protection.

## Made tools

A made tool is code the model wrote that passed its own test. The test shows the tool does what the model intended on small inputs; it says nothing about whether that is safe.

Every file in `tools/` runs when a session starts (`waza`, `waza mcp`, `waza tools test`), and again when a new tool's test loads its neighbours. With the sandbox on, that happens inside the sandbox. Running waza in a cloned repository runs that repository's `.waza/tools/`, so review them like any code you run: `waza tools show NAME` prints a tool, and `waza tools rm NAME` retires it.

## Time limits

- Each code block is stopped after 600 seconds (`--timeout`, `Agent(timeout=...)`). The system prompt says so, and tells the model to run longer jobs in the background.
- In the sandbox, a block that doesn't stop, such as C code that ignores signals or a loop that swallows the timeout, is killed 15 seconds later. The worker restarts with an empty namespace and the made tools loaded. Ctrl-C stops a block and keeps the namespace.
- Without the sandbox the limit is a `SIGALRM` in waza's process (POSIX, main thread only), which code can catch.
- Time a block spends waiting on host tools doesn't count toward its limit in the sandbox.
- `sh` stops a command after 600 seconds by default and returns what it printed so far; the model can pass `timeout=`.
- Output shown to the model is clipped to 10,000 characters, keeping the start and the end.

## Credentials

waza reads API credentials from provider environment variables (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, or preset `<NAME>_API_KEY`), an `ant auth login` profile, or `~/.config/waza/keys.json` (mode `0600`, written by `/connect`). In the sandbox those variables are stripped from the worker's environment (and from `nsh-tui-host`), and both `~/.config/waza` and `~/.config/anthropic` are unreadable. Without the sandbox, code runs in waza's process and can read them.

## Personal files in a project

In a project's `.waza/` directory, waza writes a `.gitignore` that keeps `history` (what you typed), `log.jsonl` (task text and token counts), `sessions/` (saved conversations and snapshots), `memory.json`, `worktrees/`, `tools/index.json`, `tools/.index.lock`, `tools/retired/` and `.import/` (a link to the local waza install) out of git. Only the tools themselves are shared.
