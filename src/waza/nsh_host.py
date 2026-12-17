"""Launcher and host bootstrapper for waza's default longbridge/nsh TUI frontend.

Resolves the prebuilt `nsh-tui-host` binary from WAZA_NSH_TUI_HOST, PATH, ~/.nsh/runtime/tui/, or
~/.cache/waza/nsh/<version>/ (downloading and SHA-256 verifying from longbridge/nsh releases on first
run), probes binary compatibility once (e.g. Linux glibc version), then connects it to waza's loopback
WebSocket RPC server. Falls back to the classic prompt_toolkit TUI when unavailable or incompatible.
"""

import os
import sys
import threading
from pathlib import Path

_MAX_HOST_BYTES = 64 * 1024 * 1024  # 64 MB safety cap on downloaded / extracted host binary

NSH_VERSION = "0.10.0"
NSH_RELEASE_BASE = f"https://github.com/longbridge/nsh/releases/download/v{NSH_VERSION}"
ACTIVE = False


def _platform_asset():
    import platform

    os_name = {"darwin": "macos", "linux": "linux", "win32": "windows"}.get(sys.platform)
    mach = platform.machine().lower()
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(mach)
    if not os_name or not arch:
        return None
    return f"nsh-tui-{os_name}-{arch}.tar.gz"


def _cache_binary():
    name = "nsh-tui-host.exe" if os.name == "nt" else "nsh-tui-host"
    return Path.home() / ".cache" / "waza" / "nsh" / f"v{NSH_VERSION}" / name


def _compat_marker(host: Path, suffix: str) -> Path:
    import hashlib

    try:
        key = str(host.resolve())
    except OSError:
        key = str(host)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    return Path.home() / ".cache" / "waza" / "nsh" / "compat" / f"{digest}.{suffix}"


def _host_sig(host: Path) -> str:
    try:
        st = os.stat(host)
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def _check_compatible(host: Path, force: bool = False) -> bool:
    """Verify `nsh-tui-host` can actually execute on this OS/glibc before handing over the terminal.

    Caches pass/fail under ~/.cache/waza/nsh/compat/ so incompatible Linux hosts (e.g. glibc < 2.39) fall back in 0ms
    with zero repeated stderr spam. Explicit `--tui nsh` (force=True) always re-checks and prints why.
    """
    sig = _host_sig(host)
    ok_mark = _compat_marker(host, "ok")
    bad_mark = _compat_marker(host, "incompatible")
    if not force and sig:
        try:
            if ok_mark.is_file() and ok_mark.read_text(encoding="utf-8").strip() == sig:
                return True
            if bad_mark.is_file() and bad_mark.read_text(encoding="utf-8").splitlines()[:1] == [sig]:
                return False
        except (OSError, UnicodeDecodeError):
            pass
    import subprocess

    from .sandbox import clean_env

    try:
        probe = subprocess.run(
            [str(host), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env(),
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError) as e:
        if force:
            print(f"waza: nsh-tui-host cannot run ({e}); falling back to classic TUI", file=sys.stderr)
        return False
    if probe.returncode == 0:
        try:
            ok_mark.parent.mkdir(parents=True, exist_ok=True)
            ok_mark.write_text(sig + "\n", encoding="utf-8")
            bad_mark.unlink(missing_ok=True)
        except OSError:
            pass
        return True
    raw_err = (probe.stderr or probe.stdout or "").strip()
    err = (raw_err.splitlines()[0] if raw_err else f"exit {probe.returncode}")[:180]
    try:
        bad_mark.parent.mkdir(parents=True, exist_ok=True)
        bad_mark.write_text(f"{sig}\n{err}\n", encoding="utf-8")
        ok_mark.unlink(missing_ok=True)
    except OSError:
        pass
    if "GLIBC_" in err:
        print(
            "waza: prebuilt nsh-tui-host needs a newer glibc on this Linux host; using classic TUI (--tui nsh to retry)",
            file=sys.stderr,
        )
    else:
        print(f"waza: nsh-tui-host cannot start ({err}); falling back to classic TUI", file=sys.stderr)
    return False


def bundle_path():
    """Path to the compiled nsh TUI bundle shipped inside the waza package."""
    return Path(__file__).resolve().parent / "nsh_tui" / "bundle.js"


def find_host():
    """Locate an installed or cached `nsh-tui-host` executable without making network calls."""
    import shutil

    env = os.environ.get("WAZA_NSH_TUI_HOST", "").strip()
    if env:
        p = Path(env)
        if p.is_file() and os.access(p, os.X_OK):
            return p
    on_path = shutil.which("nsh-tui-host")
    if on_path:
        return Path(on_path)
    exe = "nsh-tui-host.exe" if os.name == "nt" else "nsh-tui-host"
    for cand in (
        _cache_binary(),
        Path.home() / ".nsh" / "runtime" / "tui" / exe,
        Path.home() / ".nsh" / "runtime" / "tui" / "bin" / exe,
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def download_host():
    """Download and SHA-256 verify `nsh-tui-host` for this platform into ~/.cache/waza/nsh/."""
    import hashlib
    import tarfile
    import tempfile
    import urllib.error
    import urllib.parse
    import urllib.request

    class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
        max_redirections = 5

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if urllib.parse.urlparse(newurl).scheme != "https":
                raise urllib.error.URLError("refusing non-HTTPS redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    asset = _platform_asset()
    if not asset:
        return None
    dest = _cache_binary()
    url = f"{NSH_RELEASE_BASE}/{asset}"
    sha_url = f"{url}.sha256"
    print(f"waza: downloading nsh TUI host v{NSH_VERSION} ({asset})...", file=sys.stderr, flush=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
        with opener.open(sha_url, timeout=10) as r:
            expected = r.read(4096).decode("ascii").strip().split()[0].lower()
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            arc = Path(tmp) / asset
            total = 0
            with opener.open(url, timeout=120) as r, open(arc, "wb") as out:
                h = hashlib.sha256()
                while chunk := r.read(1 << 16):
                    total += len(chunk)
                    if total > _MAX_HOST_BYTES:
                        raise RuntimeError("nsh-tui-host download exceeded 64 MB limit")
                    h.update(chunk)
                    out.write(chunk)
            if h.hexdigest().lower() != expected:
                raise RuntimeError("SHA-256 verification failed for nsh-tui-host download")
            with tarfile.open(arc, "r:gz") as tf:
                member = next(
                    (m for m in tf.getmembers() if m.isfile() and Path(m.name).name in ("nsh-tui-host", "nsh-tui-host.exe")),
                    None,
                )
                if member is None:
                    raise RuntimeError("nsh-tui-host binary not found in archive")
                if member.size > _MAX_HOST_BYTES:
                    raise RuntimeError("nsh-tui-host binary exceeded 64 MB limit")
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise RuntimeError("failed to extract nsh-tui-host")
                tmp_bin = Path(tmp) / dest.name
                raw_bin = extracted.read(_MAX_HOST_BYTES + 1)
                if len(raw_bin) > _MAX_HOST_BYTES:
                    raise RuntimeError("nsh-tui-host binary exceeded 64 MB limit")
                tmp_bin.write_bytes(raw_bin)
                os.chmod(tmp_bin, 0o755)
                os.replace(tmp_bin, dest)
        return dest
    except Exception as e:
        print(f"waza: couldn't install nsh-tui-host ({e}); falling back to classic TUI", file=sys.stderr)
        return None


def run_nsh_tui(agent, classic_ui, home=None, auto_download=True, on_start=None, force=False):
    """Run waza with the longbridge/nsh TUI frontend. Returns exit code, or None to fall back to classic TUI."""
    bundle = bundle_path()
    if not bundle.is_file():
        return None
    host = find_host()
    if host is None and auto_download:
        host = download_host()
    if host is None or not _check_compatible(host, force=force):
        return None

    import subprocess

    from .cli import chat
    from .rpc import LoopbackWsServer, RpcUi
    from .sandbox import SECRET

    srv = LoopbackWsServer()
    perm = getattr(classic_ui, "permission", "auto" if getattr(classic_ui, "always", False) else "ask")
    rpc_ui = RpcUi(srv, permission=perm, home=home)
    rpc_ui.attach(agent)
    prev_emit, prev_confirm = agent.emit, agent.confirm
    agent.emit = rpc_ui.event
    agent.confirm = rpc_ui.confirm
    srv.start(rpc_ui.handle_client_message)

    # Never pass API keys/secrets into nsh-tui-host's initial env (readable via macOS sysctl KERN_PROCARGS2).
    env = {k: v for k, v in os.environ.items() if not SECRET.search(k)}
    env["WAZA_TUI_WS"] = srv.url
    try:
        import json as _json
        from . import updater as _updater

        cached_upd = _updater.cached_update()
        if cached_upd:
            rpc_ui._update_latest = str(cached_upd.get("latest") or "")
            rpc_ui._update_command = str(cached_upd.get("command_display") or cached_upd.get("command") or "")
            rpc_ui._update_notes = str(cached_upd.get("notes") or "")
        env["WAZA_TUI_INIT"] = _json.dumps(rpc_ui._status_payload(), separators=(",", ":"), ensure_ascii=False)
    except Exception:
        pass
    cmd = [str(host), "--bundle", str(bundle)]
    # Mouse capture is on by default so Copy buttons, foldable code blocks, wheel scroll, and drag-select work.
    # Users who prefer raw terminal mouse handling can set WAZA_NO_MOUSE=1 (or WAZA_MOUSE=0).
    no_mouse = os.environ.get("WAZA_NO_MOUSE", "").strip().lower() in ("1", "true", "yes", "on") or os.environ.get(
        "WAZA_MOUSE", ""
    ).strip().lower() in ("0", "false", "no", "off")
    if no_mouse:
        cmd.append("--no-mouse")

    saved_termios = None
    tty_fd = None
    try:
        import termios

        if sys.stdin.isatty():
            tty_fd = sys.stdin.fileno()
            saved_termios = termios.tcgetattr(tty_fd)
    except Exception:
        saved_termios = None
        tty_fd = None

    try:
        # Capture stderr so benign Linux ld.so warnings (e.g. `weak version 'GLIBC_2.39' not found`
        # on Ubuntu 22.04) never leak onto the user's terminal before alt-screen or after Ctrl+D exit.
        proc = subprocess.Popen(cmd, env=env, stderr=subprocess.PIPE)
    except OSError:
        srv.close()
        agent.emit, agent.confirm = prev_emit, prev_confirm
        return None

    stderr_buf = bytearray()

    def _drain_stderr():
        stream = proc.stderr
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                stderr_buf.extend(chunk)
                if len(stderr_buf) > 8192:
                    del stderr_buf[:-8192]
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _watch():
        proc.wait()
        rpc_ui.handle_client_message({"type": "disconnected"})
        srv.close()

    watcher = threading.Thread(target=_watch, daemon=True)
    watcher.start()

    connected = False
    fail_why: str | None = None
    global ACTIVE
    ACTIVE = True
    try:
        if not srv.wait_connected(timeout=10.0):
            rc = proc.poll()
            fail_why = f"exit {rc}" if rc is not None else "timed out connecting"
            return None
        connected = True
        # Disable 120Hz any-event mouse-motion flood (?1003h) while explicitly re-arming button-event
        # clicks/drag-select (?1002h) and SGR wheel scroll (?1006h), since xterm modes 1000/1002/1003
        # are mutually exclusive and bare ?1003l would otherwise turn off all mouse tracking.
        if not no_mouse and os.environ.get("WAZA_MOUSE_HOVER", "").strip().lower() not in ("1", "true", "yes", "on"):
            try:
                if sys.stdout.isatty():
                    sys.stdout.write("\x1b[?1003l\x1b[?1002h\x1b[?1006h")
                    sys.stdout.flush()
            except OSError:
                pass
        # Run chat() on the main thread so SIGINT (Esc / Ctrl-C) interrupts tasks immediately via pthread_kill.
        return chat(agent, rpc_ui, on_start=on_start)
    finally:
        ACTIVE = False
        agent.emit, agent.confirm = prev_emit, prev_confirm
        srv.send({"type": "exit"})
        srv.close()
        if not connected and proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        watcher.join(timeout=1.0)
        stderr_thread.join(timeout=0.5)
        # Restore terminal state if nsh-tui-host crashed, failed to connect, timed out, or had to be killed.
        needs_restore = proc.returncode != 0 or not connected
        if needs_restore:
            if saved_termios is not None and tty_fd is not None:
                try:
                    termios.tcsetattr(tty_fd, termios.TCSANOW, saved_termios)
                except Exception:
                    pass
        try:
            if sys.stdout.isatty():
                # Clear any main-screen probe residue (e.g. `pGi=31,...` echoed by macOS Terminal.app
                # before nsh-tui-host enters alt-screen) so exiting never leaves stray text or zsh `%`.
                if needs_restore:
                    sys.stdout.write(
                        "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1004l\x1b[?1006l\x1b[?1007l\x1b[?2004l\x1b[<u\x1b[?1049l\x1b[?25h\r\x1b[2K"
                    )
                else:
                    sys.stdout.write("\r\x1b[2K")
                sys.stdout.flush()
        except OSError:
            pass
        if needs_restore:
            if fail_why is not None:
                print(f"waza: nsh-tui-host failed to start ({fail_why}); falling back to classic TUI", file=sys.stderr)
            err_lines = [
                ln
                for ln in bytes(stderr_buf).decode("utf-8", errors="replace").splitlines()
                if ln.strip() and not ("weak version" in ln and "GLIBC_" in ln)
            ]
            if err_lines:
                print("\n".join(err_lines[:4]), file=sys.stderr)
