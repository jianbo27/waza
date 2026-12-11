# Changelog

All notable changes to **waza** are documented here and published to the [GitHub Pages changelog](https://jianbo27.github.io/waza/changelog.html).

This project uses 4-part PEP 440 versioning (`major.minor.patch.micro`, e.g. `0.0.0.1` → `0.0.0.2`), prerelease candidates (`rc1`) / TestPyPI rehearsal before final PyPI approval, and `.postN` for repackaging hotfixes.

## [0.0.0.2] - 2026-12-10

### Added
- **Read-Only Plan Mode (`/plan [TASK|go|clear]`)**: Draft concrete file-by-file implementation plans without mutating workspace files, review them, and run `/plan go` to execute.
- **Structured Local Code Review (`/review [BASE|--staged|PATH]`)**: Reviews git diffs for P0/P1/P2 bugs, edge cases, and security risks while automatically stripping sensitive credential files (`.env`, keys, etc.) and skipping clean trees at 0 tokens.
- **Interactive Conventional Commits (`/commit [-a|--all] [HINT]`)**: Drafts a Conventional Commit message from the staged diff (or tracked changes with `-a`) and commits only after explicit approval (`Commit` / `Edit` / `Cancel`).
- **Interactive Toolbox Management & Portable Sharing (`/tools show|test|rm|export|import`)**: Inspect source/tests, run fresh-namespace verification, retire tools, export standalone `.py` tools, and import `.py` tools through the credential-stripped sandboxed `make_tool` gate (full CLI parity via `waza tools export` / `waza tools import`).
- **Native `WAZA.md` Instructions + `/init [--force] [WAZA.md|AGENTS.md]`**: Loads `WAZA.md` first (with `AGENTS.md` and `CLAUDE.md` fallback) and generates concise repo instructions on demand.

### Fixed
- **TUI Welcome Banner**: Replaced the leftover `USO` Unicode block banner in the native `nsh` TUI with an aligned `WAZA` pixel banner.

## [0.0.0.1] - 2026-12-10

### Added
- **Persistent Python Agent & Self-Tested Toolbox**: Acts by writing Python inside a persistent namespace, tests reusable functions in a fresh namespace (`make_tool`, `find_tools`), and carries learned tools across sessions with built-in `sh`, `read`, `edit`, `grep`, `glob`, `/goal`, `/swarm`, `/skills`, `/undo`, `/rewind`, `/diff`, `/test`, `/review`, `/import` (Claude Code & Codex sessions), `/resume`, `/search`, `/export`, `/update`, and MCP server mode.
- **Native Rust `nsh` TUI + Classic Fallback**:
  - Default terminal UI powered by `longbridge/nsh` with zero-lag native input, smooth live Markdown streaming (`TextView options={{ streaming: true }}`), clean two-rule mode-aware composer (`Auto` / `Ask` / `Bypass` modes with `Shift+Tab` cycling, zero blue/slate background fills across dark, light, and 256-color terminals), full scrollable `/` command and `@file` completion viewport (`PageUp`/`PageDown`, `i/N` counter), `Ctrl-R` history search, one-click `copy` button, expandable long outputs (`▸ show +N more lines`), and seamless automatic fallback to the classic `prompt_toolkit` TUI when needed.
- **OS & Cloud Sandboxing**:
  - Local OS isolation via macOS `sandbox-exec` and Linux `bwrap` (including worktree `.git` protection and in-band interrupts), plus remote cloud sandboxes via **E2B** and **Daytona** (`/sandbox e2b`, `/sandbox daytona`).
- **Low-Latency Runtime & Context Caching**:
  - Streaming prose and reasoning updates across Anthropic and OpenAI-compatible providers (including custom endpoints/keys via `/connect`), speculative execution and early-cut trailing token suppression on ` ```python ` blocks via `_PythonFenceWatcher` (never interrupting non-Python code blocks), prompt-cache breakpoints, automatic context compaction, and concurrent REPL helpers (`map_async`, `sh_all`, `fetch_all`).
