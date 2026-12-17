import os
import sys


_NO_WORKER_CMDS = frozenset({"connect", "disconnect", "models", "update"})


_VALUE_FLAGS = frozenset(
    {
        "-p",
        "--prompt",
        "--goal",
        "--rounds",
        "-m",
        "--model",
        "--timeout",
        "--max-turns",
        "--python",
        "--sandbox",
        "--sandbox-template",
        "--add-dir",
        "-o",
        "--output-last-message",
        "--home",
        "--tui",
    }
)
_OPTIONAL_VALUE_FLAGS = frozenset({"-r", "--resume", "-w", "--worktree"})


def _needs_handoff(args: list[str]) -> bool:
    """Whether to re-exec with stripped credentials: whenever this run could ever start a local Seatbelt worker. An
    interactive session can turn one on at any time (/sandbox, /permission, shift+tab out of bypass), so only a
    headless run (-p or --goal) with the sandbox off, remote or bypassed is spared, besides commands with no worker."""
    if any(a in ("-h", "--help", "-V", "--version") for a in args):
        return False
    # Inspect positional command words (skipping known value-taking flags).
    pos: list[str] = []
    headless = no_sandbox = bypass = False
    sandbox = None
    skip_next = False
    for i, a in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        flag, eq, value = a.partition("=")
        if a in _VALUE_FLAGS:
            skip_next = True
            flag, value = a, (args[i + 1] if i + 1 < len(args) else "")
        elif a in _OPTIONAL_VALUE_FLAGS:
            if i + 1 < len(args) and not args[i + 1].startswith("-"):
                skip_next = True
            continue
        elif not (eq and (flag in _VALUE_FLAGS or flag in _OPTIONAL_VALUE_FLAGS)):
            if a == "--no-sandbox":
                no_sandbox = True
            elif a == "--bypass":
                bypass = True
            elif not a.startswith("-"):
                pos.append(a)
            continue
        if flag in ("-p", "--prompt", "--goal"):
            headless = True
        elif flag == "--sandbox":
            sandbox = value
    if headless and not pos:
        # The same choice cli.main makes; anything it would run in the local sandbox keeps the re-exec.
        choice = "off" if no_sandbox else (sandbox or os.environ.get("WAZA_SANDBOX") or "local").strip().lower()
        if bypass or choice in ("off", "e2b", "daytona"):
            return False
    if not pos:
        return True
    cmd = pos[0]
    if cmd in _NO_WORKER_CMDS:
        return False
    if cmd == "tools" and (len(pos) < 2 or pos[1] not in ("test", "import", "rollback")):
        return False
    return True


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) == 1 and args[0] in ("--version", "-V"):
        from . import __version__

        print(f"waza {__version__}")
        return 0
    # On macOS, run credential handoff BEFORE importing waza.cli/agent/models so re-exec doesn't pay 2x import cost.
    # Commands that never spawn a local Seatbelt worker skip handoff import and re-exec entirely.
    handoff_done = False
    if argv is None and sys.platform == "darwin":
        if "WAZA_KEYS_FD" in os.environ or _needs_handoff(args):
            from . import handoff

            taken = handoff.take()
            if not taken and _needs_handoff(args):
                handoff.restart_clean(args)
        handoff_done = True
    elif argv is None:
        handoff_done = True

    from .cli import main as cli_main

    rc = cli_main(argv, _handoff_done=handoff_done)
    if argv is None and sys.stdout.isatty():
        # Interactive CLI already closed agent/worker/TUI cleanly; skip 60-125ms CPython teardown of anthropic/pydantic/httpx.
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except OSError:
            pass
        os._exit(int(rc or 0))
    return rc


if __name__ == "__main__":
    sys.exit(main())
