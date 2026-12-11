# Changelog

All notable changes to **waza** are documented here and published to the [GitHub Pages changelog](https://jianbo27.github.io/waza/changelog.html).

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
