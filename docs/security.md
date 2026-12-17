# Security

waza runs code that a model writes. By default that code runs in a sandbox. This page covers what the sandbox allows, what it leaves open, and the other checks.

## The sandbox

The namespace lives in a separate worker process, and the worker runs inside the operating system's sandbox: Seatbelt (`sandbox-exec`) on macOS, bubblewrap (`bwrap`) on Linux. Built-in file and shell tools (`sh`, `read`, `read_many`, `edit`, `edit_many`, `grep`, `find_files`) execute inside that worker; waza's own process keeps the model calls, the terminal UI, and host-proxied tools (`llm`, `swarm`, `remember`, `recall`, `mcp_tools`, `mcp_call`, or custom `Agent(tools=...)`), talking to the worker over a pipe.

Code in the sandbox, including `sh` commands and the programs they start:

- can read files, except these credential stores in your home directory: `.ssh`, `.gnupg`, `.aws`, `.azure`, `.kube`, `.docker`, `.netrc`, `.npmrc`, `.pypirc`, `.git-credentials`, `.password-store`, `.config/gcloud`, `.config/gh`, `.config/anthropic`, `.config/waza` (where `/connect` saves your keys), `.config/magpie`, `.config/git/credentials`, `.config/github-copilot`, `.config/hub`, `.config/op`, `.config/configstore`, other agents' sign-ins (`.codex/auth.json`, `.claude/.credentials.json`, `.claude.json`, `.gemini/oauth_creds.json`), the Hugging Face token (`.cache/huggingface/token`, `.cache/huggingface/stored_tokens`, `.huggingface/token`), `.cargo/credentials(.toml)`, `.gem/credentials`, `.vault-token`, `.terraform.d/credentials.tfrc.json`, `.kaggle`, shell and database histories (`.bash_history`, `.zsh_history`, `.zsh_sessions`, `.local/share/fish/fish_history`, `.python_history`, `.psql_history`, `.mysql_history`), browser profiles and keyrings (`.mozilla`, `.config/google-chrome`, `.config/chromium`, `.local/share/keyrings`) and, on macOS, `Library/Keychains`, `Library/Cookies`, and the Chrome and Firefox profiles under `Library/Application Support`. It can't write, move or replace them either, even when the working directory holds one;
- can write only in the working directory, the tools directory (`<home>/tools`), its own temporary directory, `/tmp` (on Linux a private one that goes away with the worker), directories passed via `--add-dir` (which refuses `~`, `/`, and credential paths), and directories listed in `WAZA_SANDBOX_WRITE`, separated by `:`. When the working directory is your home directory or `/`, it is not writable. With `--sandbox read-only` (or `/sandbox read-only`), both the working directory and `<home>/tools` are read-only at the OS kernel level—even when the workspace lives under `/tmp`—leaving only temp writable;
- can't write `.git/hooks`, `.git/config`, `.git/commondir`, `.git/config.worktree`, `.envrc`, or waza's own private metadata under `.waza/` (`sessions`, `.import`, `log.jsonl`, `history`, `.gitignore`, `memory.json`, `memory.lock`, `mcp.json`, `projects`), even inside the working directory, because git, direnv, and waza read them outside the sandbox. A `.git/commondir` would make git take its config and hooks from a directory the sandbox wrote, so your next `git status` could run its commands. On macOS the same goes for every repository under a writable directory, nested ones and submodules included (their `hooks`, `config`, `config.worktree`, `commondir`, and the `.git/modules/*` and `.git/worktrees/*` entries), and no new `.git` can appear there. `git add`, `git commit`, branches, stashes and merges work; `git init`, `git clone`, `git submodule`, `git worktree add` and `git config` inside a writable directory don't (cloning into the temporary directory does). On Linux, bubblewrap can only cover files that exist when the worker starts, so waza gives the repository at the root of each writable directory, and its submodules, a `hooks` directory and a `commondir` that names its own directory (git reads that as if there were none) before it starts the worker. Before running git itself, waza checks that `.git/commondir` points where git would put it;
- has no network unless you allow it. With the network allowed it can make IP connections, but still can't connect to Unix sockets such as Docker's. On Linux, where a read-only mount doesn't stop a connection to a socket file, the sandbox hides `/run/user` (the session D-Bus, `systemd --user`, gpg-agent, keyrings) and covers the Docker, Podman, containerd and system D-Bus sockets, and the worker doesn't get `DBUS_SESSION_BUS_ADDRESS`, `DBUS_SYSTEM_BUS_ADDRESS`, `XDG_RUNTIME_DIR`, `DOCKER_HOST` or `GPG_AGENT_INFO`;
- gets waza's environment minus every variable whose name contains `KEY`, `TOKEN`, `SECRET`, `PASSW`, `CREDENTIAL`, `AUTH` or `COOKIE`, so your API keys aren't there. On macOS, code can also read the environment any of your processes *started* with, and no sandbox rule stops that; so when waza starts with such variables, it starts itself again without them and keeps their values in memory only, and hands sub-agents theirs over an unlinked file descriptor. Keys exported in your shell are still in the starting environment of other programs you run from it; keys saved with `/connect` are in a file the sandbox can't read;
- can't send Apple Events or launch apps on macOS, since both would run code outside the sandbox, and can't open your other terminals (`/dev/ttys*`), whose keystrokes it could read or type into. On Linux it runs in its own PID namespace and terminal session.

When a block's output looks like the sandbox stopped it, waza adds a line to the output that says what the sandbox allows. The model can then tell you what it needs instead of looking for a way around it.

Arguments that sandboxed code passes to host tools cross the pipe as JSON, and nothing the worker sends back is unpickled, so the worker can't make waza's process run code.

### Changing it

| | |
|---|---|
| `waza --net` | allow the network |
| `waza --sandbox {local,read-only,e2b,daytona,off}` | choose local OS sandbox (writable or read-only), E2B/Daytona cloud sandbox, or off |
| `waza --sandbox-template NAME` | specify a custom E2B template or Daytona snapshot |
| `waza --add-dir DIR` | grant local OS sandbox write access to an extra directory outside the workspace (repeatable) |
| `waza --no-sandbox` | run code in waza's own process, with your permissions |
| `waza --bypass` | disable both permission prompts and the OS sandbox |
| `/sandbox` | pick or show what the sandbox allows |
| `/sandbox read-only` | switch to OS-enforced read-only local sandbox (workspace writes blocked) |
| `/sandbox net on` / `/sandbox net off` | allow or stop the network |
| `/sandbox e2b` / `/sandbox daytona` | switch to a remote E2B or Daytona cloud sandbox |
| `/sandbox sync` / `/sandbox pull` | upload workspace files to or download a file from the active cloud sandbox |
| `/sandbox off` / `/sandbox on` | leave or return to the sandbox |

A change in the terminal UI starts a new worker. Between sandboxed workers, imported modules, functions and classes defined in the session, and values that pickle move over; leaving the sandbox (`/sandbox off` or `/permission bypass`) starts a fresh host namespace instead of unpickling worker state into the host process. waza names any variable that couldn't move, and tells the model what changed.

`waza -p`, `waza mcp`, `waza tools test`, `waza tools rollback`, and swarm sub-agents use the same sandbox and take the same flags. Where no sandbox is available (Linux without bubblewrap: `apt install bubblewrap`), waza says so and runs code in its own process.

### What it leaves open

- Host-proxied tools (`llm`, `swarm`, `remember`, `recall`, `mcp_tools`, `mcp_call`, and custom `Agent(tools=...)`) run in waza's process outside the sandbox, called with arguments the model chose. `llm()` makes stateless provider calls over explicit context capped by per-task call and token budgets (`WAZA_LLM_MAX_CALLS`, `WAZA_LLM_MAX_TOKENS`) without exposing host credentials or mutating main history; `swarm` sub-agents run in sandboxes of their own with the same settings; sandboxed `remember()`/`recall()` stay restricted to project scope (never reading or writing `~/.config/waza/memory.json`); external stdio MCP servers configured via `/mcp` run as host-side subprocesses with a cleaned environment outside the sandbox. A project's `.waza/mcp.json` comes with the repository, so its servers don't start until you approve each one with `/mcp trust NAME` (servers you add with `/mcp add` are approved, and a changed definition needs approving again). An approval covers the command line, not the files it runs: a server started from a script in the project runs whatever that script holds when it starts, and code in the sandbox can edit it.
- On macOS any process can read the environment another process of yours *started* with, sandboxed ones included. A running MCP server's `env` values from `mcp.json` (an API token, say) are therefore readable from the sandbox; prefer servers that read their token from a file.
- On Linux the sandbox can still create `.envrc` (direnv asks you to `direnv allow` a new one) and, in a project without one, `.waza/` (its `mcp.json` would still need approving, though `.waza/memory.json` would be read by a later session), and it can write the git files of repositories in subdirectories or make new ones there; bubblewrap can't cover a path that doesn't exist yet without leaving a file behind. With the network allowed it also shares the host's abstract Unix sockets (such as X11's).
- A directory that holds `HEAD`, `objects/` and `refs/` is a repository to git. Sandboxed code can make one in a subdirectory (or stage one in `/tmp` on macOS and move it into a subdirectory), with a config of its own, and git run from inside that directory uses it. `git config --global safe.bareRepository explicit` stops bare repos, and avoid running `git` inside untrusted subdirectories created by sandboxed code.
- Reading is broad. Code can read your source and any file outside the list above, and what a block prints goes to the model's provider.
- The working directory is writable, so code can change or delete files in your project. Keep it under version control.
- A bug in Seatbelt, bubblewrap or the kernel is outside waza's reach.

## Confirmation

- With the sandbox on, blocks run without asking, because the sandbox limits what they can do. `/permission ask` asks before each block anyway.
- Without the sandbox, waza displays an AST risk/intent summary (`read-only`, file edits, shell commands, `sub-llm` calls, or high-risk destructive operations) and asks before each block (`[y]` run, `[n]` skip, `[f]` guide with feedback, `[Shift+A]` / `a` auto session, `[Ctrl+O]` / `v` view code, `[Ctrl+Y]` copy, `[Esc]` stop). In the default `nsh` TUI, approval keys arm after a short typing pause so type-ahead stays in your draft instead of answering accidentally. `Shift+A` (`a` in classic TUI) stops asking for the rest of the session, as do `/permission auto` and `-y`. Saved tool files under `tools/` are not automatically loaded outside the sandbox unless created outside it or explicitly approved with `waza tools approve NAME` / `/tools approve NAME` (stored by SHA-256 in `~/.config/waza/approved-tools.json`).
- `/permission bypass` (or `--bypass`, or cycling with `Shift+Tab`) disables both prompts and the OS sandbox; leaving `bypass` restores the sandbox.
- When input is not a terminal (a script, a pipe, a CI job), blocks run without asking.
- `waza mcp` runs whatever the client sends; approval, if any, is the client's job.
- Embedding programs decide with `Agent(confirm=...)`. The default is to run without asking.

Declining a block tells the model `"The user declined to run this block."` (or `"The user declined to run this block and gave feedback: ..."` when declined with `[f]` guidance or when `confirm(code)` returns a non-empty string) and lets it continue.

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

In a project's `.waza/` directory, waza writes a `.gitignore` that keeps `history` (what you typed), `log.jsonl` (task text and token counts), `sessions/` (saved conversations and snapshots), `memory.json`, `memory.lock`, `worktrees/`, `tools/index.json`, `tools/.index.lock`, `tools/history.jsonl`, `tools/.history/`, `tools/retired/` and `.import/` (a link to the local waza install) out of git. Only the tools themselves are shared.
