# Changelog

All notable changes to **waza** are documented here and published to the [GitHub Pages changelog](https://jianbo27.github.io/waza/changelog.html).

## [0.0.0.3] - 2026-12-11

### Added
- **Direct multimodal image paste & drag-and-drop**: Press `Ctrl+V` / `Alt+V` or drop image paths directly into the prompt to stage images for Anthropic and OpenAI turns without a separate slash command.
- **Persistent project & global memory (`/memory`)**: Save, list, and remove durable notes across sessions in `.waza/memory.json` and `~/.waza/memory.json`.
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
