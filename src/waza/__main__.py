import sys


_NO_WORKER_CMDS = frozenset({"connect", "disconnect", "models", "update"})


def _needs_handoff(args: list[str]) -> bool:
    """Only re-exec with stripped credentials when the invocation may spawn a sandboxed worker."""
    if any(a in ("-h", "--help", "-V", "--version") for a in args):
        return False
    # Inspect positional command words (skipping known value-taking flags).
    pos: list[str] = []
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a in ("-p", "--prompt", "--goal", "--rounds", "-m", "--model", "--timeout", "--max-turns", "--python", "--sandbox", "--sandbox-template", "--home", "--tui"):
            skip_next = True
            continue
        if a.startswith("-"):
            continue
        pos.append(a)
    if not pos:
        return True
    cmd = pos[0]
    if cmd in _NO_WORKER_CMDS:
        return False
    if cmd == "tools" and (len(pos) < 2 or pos[1] not in ("test", "import")):
        return False
    return True


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) == 1 and args[0] in ("--version", "-V"):
        from . import __version__

        print(f"waza {__version__}")
        return 0
    # On macOS, run credential handoff BEFORE importing waza.cli/agent/models so re-exec doesn't pay 2x import cost.
    # Commands that never spawn a worker (--help, models, update, connect, disconnect, non-test tools) skip re-exec.
    handoff_done = False
    if argv is None:
        from . import handoff

        taken = handoff.take()
        if not taken and _needs_handoff(args):
            handoff.restart_clean(args)
        handoff_done = True

    from .cli import main as cli_main

    rc = cli_main(argv, _handoff_done=handoff_done)
    if argv is None and sys.stdout.isatty():
        # Interactive CLI already closed agent/worker/TUI cleanly; skip 60-125ms CPython teardown of anthropic/pydantic/httpx.
        import os

        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except OSError:
            pass
        os._exit(int(rc or 0))
    return rc


if __name__ == "__main__":
    sys.exit(main())
