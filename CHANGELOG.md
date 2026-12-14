# Changelog

All notable changes to **waza** are documented here and published to the [GitHub Pages changelog](https://jianbo27.github.io/waza/changelog.html).

## [0.0.0.4] - 2026-12-13

### Upgrade notes
- **Project memories moved**: in a project without its own `.waza/`, project memories are now kept per repository in `~/.waza/projects/<hash>/memory.json`, so one project's notes no longer reach another's prompt. Notes saved by 0.0.0.3 in `~/.waza/memory.json` are not moved and no longer load.
- **Approval bar key**: in the default TUI, `Shift+A` now switches the session to auto-approve (was `a`); other letters typed while the bar is open go into your draft. The classic TUI still uses `a`.
- **Git in the macOS sandbox**: `git init`, `git clone`, `git submodule` and `git worktree add` inside a writable directory no longer work (cloning into the temp directory still does). On Linux, waza gives the repository's `.git` a `hooks/` directory and a `commondir` file that names its own directory before starting the worker.
- **Symlinked config**: a symlinked `~/.config/waza/config.json` is ignored and not written (`/model` reports `refusing to overwrite symlink`), a symlinked `./.waza` is no longer used as the home, and `config.json` is written with mode 0600.
- **Image paths in prose**: a prompt made only of dropped image paths attaches them as before. In a prompt with other text, only a quoted, backslash-escaped or `file://` absolute path is attached; use `@path` or quotes for others.

### Security
- **Project MCP servers need approval**: servers defined in a repository's `.waza/mcp.json` don't start until you run `/mcp trust NAME`, and a changed definition needs approving again. `/mcp list` marks unapproved servers; approvals are kept in `~/.config/waza/mcp_trust.json`.
- **Saved tools outside the sandbox**: with the sandbox off, waza loads only tool files created outside the sandbox or approved with `/tools approve NAME` / `waza tools approve NAME` (stored by SHA-256 in `~/.config/waza/approved-tools.json`). Tools made by earlier versions need approving once.
- **Sandbox writes**: on macOS, sandboxed code can no longer write anywhere in `.waza/` except `.waza/tools`, as was already the case on Linux, and `.waza/memory.lock` and `.waza/projects` are now protected on both. It can no longer redirect git through `.git/commondir` or `.git/config.worktree`, or escape through a symlinked `.waza` or `.waza/tools`. waza checks for a forged `.git` before every git command it runs on the host.
- **Sandbox reads**: sandboxed code can no longer read other agents' sign-ins (`.codex/auth.json`, `.claude.json`, ...), more token files (git, Copilot, 1Password, npm, Hugging Face, Cargo, Vault, Terraform, Kaggle), shell and database histories, or browser profiles. On Linux it also loses `/run/user` and the Docker, Podman, containerd and system D-Bus sockets; on macOS it can't open your other terminals (`/dev/ttys*`).
- **Host processes ignore the project's Python path**: `swarm` sub-agents and the macOS credential re-exec no longer import a `waza/` package planted in the working directory. `waza update` runs its upgrade command from a temp directory with `PYTHONSAFEPATH=1` and `UV_NO_CONFIG=1`, so a planted `pip.py` or `uv.toml` isn't used.
- Project skill files are checked for symlinks when read, not only when found; retiring a tool and syncing tools back from a cloud sandbox refuse symlinks; `waza tools export` / `/tools export` refuse to write through a symlink and no longer overwrite a different existing file without `--force`.

### Fixed
- **Interrupts**: in the local sandbox, `Esc` / `Ctrl+C` also stop the `sh()` commands in the block's `parallel` threads, while `bg` jobs and processes from earlier blocks keep running. `Esc` also stops a waiting `mcp_call()`, and waza sends the server `notifications/cancelled` when a call is interrupted or times out. When a block that ignores `SIGINT` is ended, the next block's output says its variables are gone.
- **Code fences**: ` ```python ` examples inside ````` ````markdown ````` or ` ```text ` fences are no longer executed, and a ` ``` ` line inside a triple-quoted string no longer ends the block early.
- **Ask mode**: keys typed before an approval prompt appears no longer answer it (the `a` in "please" used to switch the session to auto-approve).
- **Images**: image-path detection no longer deletes file names from ordinary prose or joins multi-line prompts onto one line, and `/retry` keeps attached images.
- **Model compatibility**: when a proxy rejects top-level `cache_control`, block-level prompt caching stays on; rejected `betas`, `effort` and `thinking` are dropped and stay off, and a rejected `reasoning_effort` moves to the nearest level the error lists as supported; a stream that drops before its first token is retried; and a reply cut off at `max_tokens` says so.
- **"Tools are disabled" replies**: the system prompt now says waza leaves out JSON tool schemas on purpose, and a reply that claims tools are off before any code has run gets an automatic correction.
- Context compaction no longer turns attached images into base64 text.
- **REPL**: `bg()` of an async function that calls `parallel()` no longer deadlocks, and printed output over 200,000 characters keeps the final value or traceback.
- **`waza mcp` server**: UTF-8 I/O, serialized writes and JSON-RPC parameter validation.
- `.gitignore` matching: negated and POSIX character classes, ignore files in parent directories and linked-worktree excludes; a `**` not between slashes no longer matches across `/`.
- The test suite no longer reads or writes your real home directory.

### Improved
- **Status bar**: hides `0 tools` (shows `N saved` once you have made tools) and shows `no-net` when the sandbox has no network. When your draft contains a URL, an `enable net` button runs `/sandbox net on`.
- **Scrolling**: a `↓ jump to bottom` button appears when you scroll up, and held `PageUp` / `PageDown` no longer lose their place.
- **Approval bar**: scroll through long blocks and copy them with `Ctrl+Y`.
- **Completions**: `/model <provider/model> <effort>`; live arguments for `/mcp`, `/tools`, `/vars` and `/rewind` in the default TUI, and for `/mcp`, `/tools` and `/worktree` in the classic TUI. The header shows the goal round (`goal r2 ×`).
- `/doctor` reports unapproved MCP servers and tools.
- Changing `/sandbox` mid-session keeps the prompt cache, except when switching between a local and a cloud sandbox.

## [0.0.0.3] - 2026-12-11

### Added
- **Direct multimodal image paste & drag-and-drop**: Press `Ctrl+V` / `Alt+V` or drop image paths directly into the prompt to stage images for Anthropic and OpenAI turns without a separate slash command.
- **Persistent project & global memory (`/memory`)**: Save, list, and remove durable notes across sessions in `.waza/memory.json` and `~/.config/waza/memory.json`.
- **MCP client integration (`/mcp`)**: Connect external MCP servers and invoke their tools directly from Python blocks.
- **Git worktree isolation (`/worktree`)**: Spin up, switch, and clean up isolated git worktrees for parallel tasks.

### Fixed & Improved
- **Zero-flash streaming & viewport scrolling**: Stream directly into the tail timeline item in-place to eliminate full-viewport blank flashes on tall `stream → answer` and `stream → action` transitions; `PageUp`/`PageDown` now scroll by viewport height so middle lines of long answers are smoothly reachable.
- **Input, completion & exit speed**: Fixed `Ctrl+J` multiline input and `Ctrl+V` text paste in `nsh-tui-host`, fixed `@file` Tab completion trailing-character corruption, enabled single-Enter execution for zero-arg/picker slash commands, kept composer and completion popup persistently mounted, added 30-minute disk caching + parallel fetching for `/model`, fixed Classic TUI `Live` spinner leaks, and cut `Ctrl+D` exit latency to ~16ms.
- **Goal, resume & 80-col polish**: Fixed `/goal clear` stopping active loops without overwriting output, fixed `/resume` hydrating full history, removed empty-sandbox bypass false warnings, and tightened 80-column `/help` and status rail layouts.

## [0.0.0.2] - 2026-12-10

### Added
- **Read-only plan mode (`/plan [TASK|go|clear]`)**: Draft concrete file-by-file implementation plans without mutating workspace files, review them, and run `/plan go` to execute.
- **Structured local code review (`/review [BASE|--staged|PATH]`)**: Reviews git diffs for P0/P1/P2 bugs, edge cases, and security risks while stripping sensitive files (`.env`, keys) and skipping clean trees at 0 tokens.
- **Interactive commits (`/commit [-a|--all] [HINT]`)**: Drafts a Conventional Commit message from the staged diff (or tracked changes with `-a`) and commits only after explicit approval (`Commit` / `Edit` / `Cancel`).
- **Interactive toolbox & portable sharing (`/tools show|test|rm|export|import`)**: Inspect source/tests, run fresh-namespace verification, retire tools, export standalone `.py` tools, and import `.py` tools with sandboxed `make_tool` verification (CLI parity via `waza tools export` / `import`).
- **Native `WAZA.md` & `/init [--force] [WAZA.md|AGENTS.md]`**: Loads `WAZA.md` first (with `AGENTS.md` and `CLAUDE.md` fallback) and generates concise repo instructions on demand.

### Fixed
- **TUI welcome banner**: Replaced the leftover `USO` Unicode block banner in the `nsh` TUI with an aligned `WAZA` pixel banner.

## [0.0.0.1] - 2026-12-10

### Added
- **Persistent Python agent & self-tested toolbox**: Acts in a persistent Python namespace, tests reusable functions in a fresh namespace (`make_tool`, `find_tools`), and carries learned tools across sessions alongside built-in file/shell tools, `/goal`, `/swarm`, `/skills`, `/undo`, `/rewind`, `/resume`, `/import`, `/update`, and MCP server mode.
- **`nsh` TUI & classic fallback**: Default terminal UI powered by `longbridge/nsh` with native input, incremental Markdown streaming, a mode-aware composer (`Auto` / `Ask` / `Bypass` cycled with `Shift+Tab` across dark, light, and 256-color terminals), scrollable `/` and `@file` completions, `Ctrl+R` history search, answer copy, expandable long outputs, and automatic fallback to the classic `prompt_toolkit` TUI.
- **OS & Cloud Sandboxing**:
  - Local OS isolation via macOS `sandbox-exec` and Linux `bwrap` (including worktree `.git` protection and in-band interrupts), plus remote cloud sandboxes via **E2B** and **Daytona** (`/sandbox e2b`, `/sandbox daytona`).
- **Streaming Runtime & Context Caching**:
  - Streaming prose and reasoning updates across Anthropic and OpenAI-compatible providers (including custom endpoints/keys via `/connect`), speculative execution and early-cut trailing token suppression on ` ```python ` blocks, prompt-cache breakpoints, automatic context compaction, and concurrent REPL helpers (`parallel`, `bg`, `jobs`, `wait`, `cancel_job`).
