"""Stdlib-only loopback WebSocket JSON-RPC bridge for external TUI frontends (such as longbridge/nsh).

Zero external dependencies: implements RFC 6455 framing over 127.0.0.1 with an ephemeral port and a random
per-session bearer token passed in the query string (`ws://127.0.0.1:<port>/?token=<tok>`).
"""

import base64
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import queue
import secrets
import signal
import socket
import struct
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import __version__, models, themes
from .agent import BLOCK, GOAL_CLEARED_ACK, SYNTHETIC_USER_PREFIXES, classify_code_risk, extract
from .cli import (
    COMMANDS,
    PERMISSIONS,
    _scan_workspace_files,
    code_preview,
    compacted,
    effort_of,
    goal_line,
    looks_like_sandbox_net_block,
    masked,
    model_label,
    sandbox_description,
    tilde,
)

_WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_SIGMASK_OK = hasattr(signal, "pthread_sigmask")
# Repeated Esc/Ctrl+C within one turn must not re-SIGINT the main thread while the first interrupt is still being
# handled (a second KeyboardInterrupt inside the worker's interrupt grace restarts it and wipes the namespace).
_INTERRUPT_REARM_S = 5.0
# Same cap as the TUI's hydrate slice (App.tsx maxHydrate): don't serialize entries the client would drop anyway.
_HYDRATE_MAX_ITEMS = 1200


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_handshake(conn, expected_token):
    """Perform an RFC 6455 server handshake and validate the per-session loopback token without over-reading pipelined frames."""
    raw = bytearray()
    while b"\r\n\r\n" not in raw:
        peek = conn.recv(4096, socket.MSG_PEEK)
        if not peek:
            return False
        end_idx = peek.find(b"\r\n\r\n")
        take = (end_idx + 4) if end_idx != -1 else len(peek)
        if len(raw) + take > 16384:
            return False
        raw.extend(_recv_exact(conn, take))
    head = raw.split(b"\r\n\r\n", 1)[0].decode("latin1")
    lines = head.split("\r\n")
    if not lines:
        return False
    parts = lines[0].split(" ")
    if len(parts) < 2 or parts[0] != "GET":
        return False
    qs = parse_qs(urlsplit(parts[1]).query)
    tok = (qs.get("token") or [""])[0]
    if not secrets.compare_digest(tok, expected_token):
        conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        return False
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            hk, _, hv = ln.partition(":")
            headers[hk.strip().lower()] = hv.strip()
    key = headers.get("sec-websocket-key")
    if not key:
        conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        return False
    accept = base64.b64encode(hashlib.sha1((key + _WS_MAGIC).encode("ascii")).digest()).decode("ascii")
    conn.sendall(
        (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
    )
    return True


def _ws_send(sock, text, opcode=0x1):
    payload = text.encode("utf-8") if isinstance(text, str) else text
    n = len(payload)
    b0 = 0x80 | (opcode & 0x0F)
    if n < 126:
        header = struct.pack("!BB", b0, n)
    elif n < 65536:
        header = struct.pack("!BBH", b0, 126, n)
    else:
        header = struct.pack("!BBQ", b0, 127, n)
    sock.sendall(header + payload)


def _ws_recv(sock, send_lock=None):
    """Read one WebSocket text message (handling ping/pong/close and fragmented frames). Returns None on close."""
    fragments: bytearray | None = None
    while True:
        b1, b2 = _recv_exact(sock, 2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked_flag = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked_flag else b""
        raw = _recv_exact(sock, length) if length else b""
        if masked_flag and raw:
            n = len(raw)
            if n >= 8:
                mask_rep = mask * (n // 4) + mask[: n & 3]
                raw = (int.from_bytes(raw, "big") ^ int.from_bytes(mask_rep, "big")).to_bytes(n, "big")
            else:
                raw = bytes(raw[i] ^ mask[i & 3] for i in range(n))
        if opcode == 0x8:  # close
            try:
                if send_lock is not None:
                    with send_lock:
                        _ws_send(sock, b"", opcode=0x8)
                else:
                    _ws_send(sock, b"", opcode=0x8)
            except OSError:
                pass
            return None
        if opcode == 0x9:  # ping -> pong
            try:
                if send_lock is not None:
                    with send_lock:
                        _ws_send(sock, raw, opcode=0xA)
                else:
                    _ws_send(sock, raw, opcode=0xA)
            except OSError:
                pass
            continue
        if opcode == 0xA:  # pong
            continue
        if fin and fragments is None:
            return raw.decode("utf-8", errors="replace")
        if fragments is None:
            fragments = bytearray(raw)
        else:
            fragments.extend(raw)
        if fin:
            return fragments.decode("utf-8", errors="replace")


class LoopbackWsServer:
    """Single-client loopback WebSocket server for one waza TUI session."""

    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self.port = self._srv.getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}/?token={self.token}"
        self._conn: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._connected = threading.Event()
        self._closed = threading.Event()
        self._ready = threading.Event()
        self._on_message: Any = None
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self, on_message):
        self._on_message = on_message
        self._thread.start()

    def wait_connected(self, timeout=10.0):
        self._ready.wait(timeout)
        return self._connected.is_set()

    def send(self, obj):
        if self._closed.is_set() or self._conn is None:
            return False
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        with self._send_lock:
            conn = self._conn
            if conn is None or self._closed.is_set():
                return False
            # An Esc SIGINT (pthread_kill to the main thread) mid-sendall would leave half a frame on the wire and
            # desync the TUI: hold it pending until the whole frame is written.
            block_sigint = _SIGMASK_OK and threading.current_thread() is threading.main_thread()
            old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}) if block_sigint else None
            try:
                _ws_send(conn, raw)
                return True
            except OSError:
                return False
            finally:
                if old_mask is not None:
                    signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)

    def _serve(self):
        self._srv.settimeout(0.5)
        try:
            while not self._closed.is_set():
                try:
                    conn, _ = self._srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                conn.settimeout(5.0)
                try:
                    ok = _ws_handshake(conn, self.token)
                except OSError:
                    ok = False
                if not ok:
                    conn.close()
                    continue
                conn.settimeout(None)
                self._conn = conn
                self._connected.set()
                self._ready.set()
                try:
                    while not self._closed.is_set():
                        text = _ws_recv(conn, self._send_lock)
                        if text is None:
                            break
                        try:
                            msg = json.loads(text)
                        except ValueError:
                            continue
                        if isinstance(msg, dict) and self._on_message is not None:
                            try:
                                self._on_message(msg)
                            except Exception:
                                pass
                except (EOFError, OSError):
                    pass
                finally:
                    self._conn = None
                    try:
                        conn.close()
                    except OSError:
                        pass
                    self._closed.set()
                    if self._on_message is not None:
                        try:
                            self._on_message({"type": "disconnected"})
                        except Exception:
                            pass
                break
        finally:
            try:
                self._srv.close()
            except OSError:
                pass

    def close(self):
        self._closed.set()
        self._ready.set()
        conn = self._conn
        if conn is not None:
            # Guard against stalled TCP buffers so close() can never deadlock before shutting down the socket.
            if self._send_lock.acquire(timeout=0.3):
                try:
                    try:
                        conn.settimeout(0.2)
                        _ws_send(conn, b"", opcode=0x8)
                    except OSError:
                        pass
                finally:
                    self._send_lock.release()
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass


def _load_history(path: Path | None, limit: int = 2000) -> list[str]:
    """Read prompt_toolkit FileHistory entries (excluding /connect secrets) without importing prompt_toolkit."""
    if path is None or not path.is_file():
        return []
    entries: list[str] = []
    cur: list[str] = []
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if raw.startswith("+"):
                cur.append(raw[1:])
            else:
                if cur:
                    item = "\n".join(cur).strip()
                    if item and not item.lstrip().lower().startswith("/connect"):
                        entries.append(item)
                    cur = []
        if cur:
            item = "\n".join(cur).strip()
            if item and not item.lstrip().lower().startswith("/connect"):
                entries.append(item)
    except OSError:
        return []
    out: list[str] = []
    for item in entries:
        if not out or out[-1] != item:
            out.append(item)
    return out[-limit:]


def _append_history(path: Path | None, text: str) -> None:
    if path is None:
        return
    clean = text.strip()
    if not clean or clean.lstrip().lower().startswith("/connect"):
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        body = "".join(f"+{ln}\n" for ln in clean.splitlines())
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"\n# {stamp}\n{body}")
    except OSError:
        pass


_REPLAY_SKIP_PREFIXES = tuple(
    p
    for p in SYNTHETIC_USER_PREFIXES
    if not p.startswith(("Output:", "[waza: ", "[User steering", "[The conversation was compacted"))
)
_STEER_MARKER = "[User steering — adjust your approach now]:\n"


def timeline_entries_from_messages(messages, *, fold: bool = True):
    """Convert saved conversation messages into replayable timeline items and extracted code blocks."""
    from .compact import text_of

    entries: list[dict[str, Any]] = []
    code_blocks: list[str] = []
    for m in messages or ():
        role = m.get("role")
        raw = text_of(m.get("content", ""))
        txt = raw.strip()
        if not txt:
            continue
        if role == "user":
            if raw.startswith("Output:\n"):
                body = raw[len("Output:\n") :].rstrip("\n")
                steer_note = ""
                if f"\n\n{_STEER_MARKER}" in body:
                    body, steer_note = body.split(f"\n\n{_STEER_MARKER}", 1)
                if body.strip():
                    entries.append({"kind": "output", "text": body})
                if steer_note.strip():
                    entries.append({"kind": "user", "text": f"↳ {steer_note.strip()}"})
            elif txt == "Output:":
                continue
            elif txt.startswith(_STEER_MARKER):
                steer_body = txt[len(_STEER_MARKER) :].strip()
                if steer_body:
                    entries.append({"kind": "user", "text": f"↳ {steer_body}"})
            elif txt.startswith("Output: ") and "moved to transcript[" in txt:
                entries.append({"kind": "dim", "text": txt})
            elif txt.startswith(_REPLAY_SKIP_PREFIXES):
                continue
            elif txt.startswith(("[The conversation was compacted", "[waza: ")):
                # Synthetic notices may have a real user prompt merged after `\n\n`; split so user turns stay visible on /resume.
                if txt.startswith("[The conversation was compacted"):
                    marker = "the conversation continues."
                    pos = txt.find(marker)
                    if pos != -1:
                        after = txt[pos + len(marker) :].strip()
                        if after:
                            entries.append({"kind": "dim", "text": txt[: pos + len(marker)].strip()})
                            entries.append({"kind": "user", "text": after})
                            continue
                if "\n\n" in txt:
                    blocks = txt.split("\n\n")
                    syn_end = 0
                    while syn_end < len(blocks) and blocks[syn_end].lstrip().startswith(("[waza: ", "[The conversation was compacted")):
                        syn_end += 1
                    if 0 < syn_end < len(blocks):
                        entries.append({"kind": "dim", "text": "\n\n".join(blocks[:syn_end]).strip()})
                        entries.append({"kind": "user", "text": "\n\n".join(blocks[syn_end:]).strip()})
                        continue
                entries.append({"kind": "dim", "text": txt})
            else:
                entries.append({"kind": "user", "text": txt})
        elif role == "assistant":
            if txt in (GOAL_CLEARED_ACK, "Paused."):
                continue
            src = extract(txt)
            if src:
                prose = BLOCK.sub("", txt).strip()
                code_blocks.append(src)
                idx = len(code_blocks)
                entries.append(
                    {
                        "kind": "action",
                        "id": idx,
                        "prose": prose,
                        "code": src,
                        "preview": code_preview(src, 72),
                        "lines": len(src.splitlines()) or 1,
                        "folded": fold,
                    }
                )
            else:
                entries.append({"kind": "answer", "text": txt})
    return entries, code_blocks


class _QueuedInput(str):
    """A submit the TUI added to its queued strip; read() answers it with one queue_pop."""


class _UndoToDraft(str):
    """Internal shortcut from double-Esc: undo last turn and put its prompt back into the composer."""


class RpcUi:
    """Ui adapter driving the longbridge/nsh TUI frontend over LoopbackWsServer."""

    def __init__(self, server: LoopbackWsServer, permission="ask", home=None):
        self.server = server
        self.home = Path(home) if home is not None else None
        self._history_path = (self.home / "history") if self.home is not None else None
        self.agent: Any = None
        self.permission = permission
        self.interactive = True
        self.fold = True
        self.theme = themes.current()
        self.code_blocks: list[str] = []
        self._last_code = ""
        self._predict_seq = 0
        self._predict_lock = threading.Lock()
        self._predict_timer: threading.Timer | None = None
        self.predictor: Any = models.predict_next
        self._stream_lock = threading.Lock()
        self._stream_send_lock = threading.Lock()
        self._stream_cv = threading.Condition(self._stream_lock)
        self._stream_pending: list[str] = []
        self._stream_deadline = 0.0
        self._stream_chars = 0
        self._stream_last_sent = 0.0
        self._stream_worker: threading.Thread | None = None
        self._stream_closed = False
        self._stream_started = False
        self._stream_visible = False
        self._last_code_status_at = 0.0
        self._inputs: queue.Queue[str | None] = queue.Queue()
        self._pending_lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, list[Any]]] = {}
        self._pending_confirm_id: str | None = None
        self._perm_lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._busy_lock = threading.Lock()
        self._blocks_lock = threading.Lock()
        self._images_lock = threading.Lock()
        self._staged_images: list[tuple[int, dict[str, Any]]] = []
        self._image_seq = 0
        self._req_counter = 0
        self._last_status: dict[str, Any] | None = None
        self._last_files: list[str] | None = None
        self._files_lock = threading.Lock()
        self._files_gen = 0
        self._subs_lock = threading.Lock()
        self._subs_gen = 0
        self._update_latest: str = ""
        self._update_command: str = ""
        self._update_notes: str = ""
        self._disconnected = False
        self._busy = False
        self._busy_depth = 0
        self._running_block = False
        self._active_run_preview = ""
        self._last_progress_at = 0.0
        self._interrupt_at: float | None = None
        self._net_hint_shown = False
        self._main_tid = threading.main_thread().ident

    @property
    def always(self):
        with self._perm_lock:
            return self.permission in ("auto", "bypass")

    @always.setter
    def always(self, value):
        with self._perm_lock:
            if value:
                if self.permission == "ask":
                    self.permission = "auto"
            else:
                self.permission = "ask"

    def attach(self, agent):
        self.agent = agent

    def _status_payload(self):
        a = self.agent
        if a is None:
            return {
                "updateLatest": self._update_latest,
                "updateCommand": self._update_command,
                "updateNotes": self._update_notes,
            }
        try:
            skills_list = list(getattr(a, "active_skills", {}).keys())
        except RuntimeError:
            skills_list = []
        with self._perm_lock:
            perm = self.permission
        sb_label, sb_desc, sb_active = sandbox_description(a, perm)
        # The same effective policy sandbox_description reports (the saved one right after leaving bypass).
        eff_policy = a.policy if a.policy is not None else getattr(a, "_saved_policy", None)
        return {
            "version": __version__,
            "model": model_label(a.model),
            "effort": effort_of(a.model) or "",
            "ctxPct": min(100, int(round(100 * a.used / a.budget))) if a.budget > 0 else 0,
            "tools": len(a.session.made),
            "toolsHome": tilde(a.session.home),
            "sandbox": sb_label,
            "sandboxDesc": sb_desc,
            "sandboxed": sb_active,
            "sandboxNet": bool(getattr(eff_policy, "network", False)),
            "permission": perm,
            "themeLabel": self.theme.label,
            "palette": self.theme.hex_palette(),
            "skills": skills_list,
            "goalActive": bool(a.goal is not None and not getattr(a.goal, "met", False)),
            "goalRound": int(getattr(a.goal, "rounds", 0) or 0) if (a.goal is not None and not getattr(a.goal, "met", False)) else 0,
            "cwd": tilde(Path.cwd()),
            "updateLatest": self._update_latest,
            "updateCommand": self._update_command,
            "updateNotes": self._update_notes,
        }

    def _interrupt_main(self):
        # Deliver SIGINT specifically to the main thread so blocking socket/SSL/select syscalls get EINTR immediately.
        try:
            if hasattr(signal, "pthread_kill") and self._main_tid is not None:
                signal.pthread_kill(self._main_tid, signal.SIGINT)
            else:
                signal.raise_signal(signal.SIGINT)
        except (OSError, ValueError):
            pass

    def notify_update(self, info, *, silent=False):
        latest = str(info.get("latest") or "") if isinstance(info, dict) else ""
        cmd = str(info.get("command_display") or "") if isinstance(info, dict) and latest else ""
        notes = str(info.get("notes") or "") if isinstance(info, dict) and latest else ""
        with self._status_lock:
            changed = (latest, cmd, notes) != (self._update_latest, self._update_command, self._update_notes)
            if changed:
                self._update_latest = latest
                self._update_command = cmd
                self._update_notes = notes
        if changed:
            self.push_status()
        if latest and not silent:
            self.server.send({"type": "toast", "text": f"new release v{latest} ready", "tone": "warn", "ms": 4500})

    def start_update_check(self):
        from . import updater

        updater.check_async(lambda info: self.notify_update(info, silent=bool(info.get("from_cache"))))

    def push_status(self, force=False):
        # Send under the lock: main, WS and updater threads all push, and an older frame delivered last would stick
        # (later pushes dedupe against _last_status). Lock order is always _status_lock -> server send lock.
        with self._status_lock:
            payload = self._status_payload()
            if not force and payload == self._last_status:
                return
            self._last_status = payload
            self.server.send({"type": "status", **payload})

    def _drain_queued_inputs(self) -> int:
        cleared = 0
        had_eof = False
        while True:
            try:
                queued = self._inputs.get_nowait()
            except queue.Empty:
                break
            if queued is None:
                had_eof = True
            else:
                cleared += 1
        if had_eof:
            self._inputs.put(None)
        if self.agent is not None and hasattr(self.agent, "clear_steers"):
            cleared += int(self.agent.clear_steers() or 0)
        return cleared

    def _interrupt_turn(self) -> bool:
        """SIGINT the main thread for the running turn, at most once per _INTERRUPT_REARM_S while it stays busy."""
        now = time.monotonic()
        with self._busy_lock:
            if not self._busy or (self._interrupt_at is not None and now - self._interrupt_at < _INTERRUPT_REARM_S):
                return False
            self._interrupt_at = now
        self._interrupt_main()
        return True

    def handle_client_message(self, msg):
        mtype = msg.get("type")
        if mtype == "submit":
            text = str(msg.get("text") or "")
            low = " ".join(text.strip().lower().split())
            stripped_sub = text.strip()
            with self._images_lock:
                has_images = bool(self._staged_images)
            should_stop = False
            with self._busy_lock:
                is_busy = self._busy
                if is_busy and low in ("/goal clear", "/stop", "/cancel"):
                    should_stop = True
                elif (
                    is_busy
                    and not has_images
                    and msg.get("queued") is True
                    and msg.get("mode") != "queue"
                    and stripped_sub
                    and not stripped_sub.startswith(("/", "!"))
                    and self.agent is not None
                    and hasattr(self.agent, "steer")
                ):
                    # Codex-style live steering: hold _busy_lock so set_busy(False) cannot race and strand steers.
                    self.agent.steer(text)
                    return
                else:
                    # Only the TUI knows whether it showed this prompt in its queued strip (its busy view lags ours
                    # by a round trip), so it tags those and read() answers exactly them with queue_pop.
                    self._inputs.put(_QueuedInput(text) if msg.get("queued") is True else text)
            if should_stop:
                had_goal = bool(self.agent is not None and self.agent.goal is not None)
                if self.agent is not None:
                    self.agent._goal_abort = True
                self._interrupt_turn()
                self._drain_queued_inputs()
                if low == "/goal clear" or had_goal:
                    self._inputs.put("/goal clear")
                self.server.send({"type": "queue_cleared"})
            return
        elif mtype == "undo_to_draft":
            with self._busy_lock:
                if not self._busy and self._inputs.empty():
                    self._inputs.put(_UndoToDraft("/undo --to-draft"))
        elif mtype in ("quit", "disconnected"):
            with self._predict_lock:
                if self._predict_timer is not None:
                    self._predict_timer.cancel()
                    self._predict_timer = None
                self._predict_seq += 1
            with self._pending_lock:
                already = self._disconnected
                self._disconnected = True
                pending_pairs = list(self._pending.values())
                self._pending.clear()
                self._pending_confirm_id = None
            with self._stream_cv:
                self._stream_closed = True
                self._stream_deadline = 0.0
                self._stream_pending.clear()
                self._stream_cv.notify_all()
            if not already:
                self._inputs.put(None)
            for ev, box in pending_pairs:
                box.append(None)
                ev.set()
            with self._busy_lock:
                is_busy = self._busy
            if not already and is_busy:
                self._interrupt_main()
        elif mtype in ("confirm_res", "pick_res", "line_res"):
            req_id = str(msg.get("reqId") or "")
            with self._pending_lock:
                pair = self._pending.pop(req_id, None)
            if pair is not None:
                ev, box = pair
                box.append(msg)
                ev.set()
        elif mtype == "cycle_permission":
            # Never mutate agent.session / swap workers on the WS thread; update permission and let main-thread sync_permission apply it.
            with self._perm_lock:
                prev = self.permission
                idx = PERMISSIONS.index(prev) if prev in PERMISSIONS else 0
                nxt = PERMISSIONS[(idx + 1) % len(PERMISSIONS)]
                self.permission = nxt
                is_always = self.permission in ("auto", "bypass")
            if is_always:
                pair = None
                with self._pending_lock:
                    cid = self._pending_confirm_id
                    pair = self._pending.pop(cid, None) if cid else None
                    if pair is not None:
                        self._pending_confirm_id = None
                        ev, box = pair
                        box.append({"decision": "y", "cycled": True, "prev": prev})
                        ev.set()
                if pair is not None:
                    self.server.send({"type": "confirm_close"})
            self.push_status()
        elif mtype == "expand_latest_code":
            with self._blocks_lock:
                n_blocks = len(self.code_blocks)
            if n_blocks:
                self.show_code(n_blocks)
            else:
                self.server.send({"type": "toast", "text": "no python code blocks yet", "tone": "dim", "ms": 2200})
        elif mtype == "copy_latest_answer":
            a = self.agent
            text = ((getattr(a, "last_answer", "") or "") or a._find_last_answer()).strip() if a is not None else ""
            if text:
                self.copy(text, async_=True)
                self.server.send({"type": "toast", "text": f"✓ copied answer ({len(text)} chars)", "tone": "success", "ms": 1800})
            else:
                self.server.send({"type": "toast", "text": "no answer to copy yet", "tone": "warn", "ms": 2000})
        elif mtype == "copy_text":
            text = str(msg.get("text") or "")
            if text:
                from .cli import _copy_to_clipboard

                threading.Thread(target=_copy_to_clipboard, args=(text,), daemon=True).start()
        elif mtype == "clear_queue":
            cleared = self._drain_queued_inputs()
            if cleared:
                noun = "prompt" if cleared == 1 else "prompts"
                self.server.send({"type": "toast", "text": f"cleared {cleared} queued {noun}", "tone": "dim", "ms": 2000})
        elif mtype == "enable_net_and_retry":
            self._inputs.put("/sandbox net on")
            self._inputs.put("/retry")
        elif mtype == "paste_image":
            def _do_paste():
                from .cli import _MAX_ATTACH_IMAGES, _read_clipboard_paste

                kind, val, err = _read_clipboard_paste()
                if kind == "image" and isinstance(val, dict):
                    with self._images_lock:
                        if len(self._staged_images) >= _MAX_ATTACH_IMAGES:
                            self.server.send(
                                {"type": "toast", "text": f"max {_MAX_ATTACH_IMAGES} images per prompt", "tone": "warn", "ms": 2000}
                            )
                            return
                        self._image_seq += 1
                        iid = self._image_seq
                        blk = {**val, "_label": f"Image #{iid}"}
                        self._staged_images.append((iid, blk))
                    kb = max(1, int(blk.get("_bytes") or 0) // 1024)
                    self._push_staged_images()
                    self.server.send({"type": "toast", "text": f"attached Image #{iid} ({kb} KB)", "tone": "success", "ms": 1800})
                elif kind == "text" and isinstance(val, str) and val:
                    norm_clip = val.replace("\r\n", "\n").replace("\r", "\n")
                    self.server.send({"type": "paste_text", "text": norm_clip})
                else:
                    self.server.send({"type": "toast", "text": err or "clipboard is empty", "tone": "dim", "ms": 2000})

            threading.Thread(target=_do_paste, name="waza-paste-image", daemon=True).start()
        elif mtype == "remove_staged_image":
            try:
                target_id = int(msg.get("id") or 0)
            except (TypeError, ValueError):
                target_id = 0
            with self._images_lock:
                self._staged_images = [(iid, blk) for iid, blk in self._staged_images if iid != target_id]
            self._push_staged_images()
        elif mtype == "clear_staged_images":
            with self._images_lock:
                self._staged_images.clear()
            self._push_staged_images()
        elif mtype == "interrupt":
            if self.agent is not None:
                self.agent._goal_abort = True
            # Deliver SIGINT immediately before touching queues or outbound WS sends.
            self._interrupt_turn()
            cleared = self._drain_queued_inputs()
            self.server.send({"type": "queue_cleared"})
            if cleared:
                noun = "prompt" if cleared == 1 else "prompts"
                self.server.send({"type": "toast", "text": f"stopped · cleared {cleared} queued {noun}", "tone": "dim", "ms": 2200})

    def set_busy(self, flag: bool):
        with self._busy_lock:
            if flag:
                self._busy_depth += 1
            else:
                self._busy_depth = max(0, self._busy_depth - 1)
            now_busy = self._busy_depth > 0
            changed = now_busy != self._busy
            self._busy = now_busy
            if not now_busy:
                self._interrupt_at = None
                self._running_block = False
                self._active_run_preview = ""
                # Promote any steers that arrived right as the turn ended under _busy_lock so no submit races past us.
                if self.agent is not None and hasattr(self.agent, "drain_steers"):
                    for s_note in self.agent.drain_steers():
                        self._inputs.put(_QueuedInput(s_note))
        if flag:
            self._net_hint_shown = False
        elif not now_busy:
            self._flush_stream(consumed=True)
        if changed:
            self.server.send({"type": "busy", "busy": now_busy})

    def copy(self, text: str, *, async_: bool = False) -> str | None:
        """Copy text via BOTH the nsh host (OSC 52) and local OS clipboard (pbcopy/wl-copy/xclip)."""
        from .cli import _copy_to_clipboard

        sent = self.server.send({"type": "copy", "text": text})
        if async_:
            threading.Thread(target=_copy_to_clipboard, args=(text,), daemon=True).start()
            return "nsh clipboard" if sent else "clipboard"
        via = _copy_to_clipboard(text)
        return via or ("nsh clipboard" if sent else None)

    def _stream_interval(self) -> float:
        # Multiples of 16ms align cleanly with nsh-tui-host's 60Hz paint clock without beat-frequency jitter.
        n = self._stream_chars
        if n < 4000:
            return 0.016
        if n < 16000:
            return 0.032
        if n < 40000:
            return 0.064
        return 0.096

    def _stream_flush_loop(self):
        while True:
            with self._stream_cv:
                while not self._stream_closed and (not self._stream_pending or self._stream_deadline == 0.0):
                    self._stream_cv.wait()
                if self._stream_closed:
                    return
                rem = self._stream_deadline - time.monotonic()
                if rem > 0:
                    self._stream_cv.wait(timeout=rem)
                    continue
            # Acquire _stream_send_lock outer -> _stream_cv inner so stream chunks stay strictly ordered
            # and never race past _flush_stream() before an answer/action frame.
            chunk = ""
            with self._stream_send_lock:
                with self._stream_cv:
                    if not self._stream_closed and self._stream_pending and time.monotonic() >= self._stream_deadline:
                        chunk = "".join(self._stream_pending)
                        self._stream_pending.clear()
                        self._stream_deadline = 0.0
                        self._stream_last_sent = time.monotonic()
                if chunk:
                    self.server.send({"type": "stream", "text": chunk})

    def _emit_stream_chunk(self, chunk: str):
        if not chunk:
            return
        now = time.monotonic()
        # Coalesced deltas (~90% of calls) take only _stream_cv without blocking on _stream_send_lock / socket I/O.
        with self._stream_cv:
            self._stream_chars += len(chunk)
            interval = self._stream_interval()
            needs_immediate = not self._stream_started or (not self._stream_pending and now - self._stream_last_sent >= interval)
            if not needs_immediate:
                self._stream_pending.append(chunk)
                if self._stream_deadline == 0.0:
                    self._stream_deadline = max(now, self._stream_last_sent + interval)
                    if self._stream_worker is None and not self._stream_closed:
                        t = threading.Thread(target=self._stream_flush_loop, name="waza-stream-flush", daemon=True)
                        self._stream_worker = t
                        t.start()
                    self._stream_cv.notify()
                return
        send_now = ""
        with self._stream_send_lock:
            with self._stream_cv:
                self._stream_started = True
                self._stream_visible = True
                self._stream_last_sent = time.monotonic()
                if self._stream_pending:
                    self._stream_pending.append(chunk)
                    send_now = "".join(self._stream_pending)
                    self._stream_pending.clear()
                    self._stream_deadline = 0.0
                else:
                    send_now = chunk
            if send_now:
                self.server.send({"type": "stream", "text": send_now})

    def _flush_stream(self, clear: bool = False, consumed: bool = False):
        pending = ""
        send_clear = False
        with self._stream_send_lock:
            with self._stream_cv:
                self._stream_deadline = 0.0
                pending = "".join(self._stream_pending) if not clear else ""
                self._stream_pending.clear()
                was_visible = self._stream_visible
                self._stream_started = False
                if clear or consumed:
                    self._stream_visible = False
                    self._stream_chars = 0
                    self._stream_last_sent = 0.0
                send_clear = bool(clear and was_visible)
            if pending:
                self.server.send({"type": "stream", "text": pending})
            if send_clear:
                self.server.send({"type": "stream_clear"})

    def refresh_files(self, *, force: bool = True):
        """Asynchronously refresh workspace file list for @file completion (coalesced, only sends if changed).

        Forced by default: callers run after a task, `!cmd` or cd, and the scan cache can't see a file created in an
        existing subdirectory."""
        with self._files_lock:
            self._files_gen += 1
            gen = self._files_gen

        def _send_files():
            try:
                files = _scan_workspace_files(os.getcwd(), limit=2000, force=force)
                with self._files_lock:
                    if gen != self._files_gen or files == self._last_files:
                        return
                    self._last_files = files
                    self.server.send({"type": "files", "files": files})
            except OSError:
                pass

        threading.Thread(target=_send_files, name="waza-files-scan", daemon=True).start()

    def _collect_dynamic_subs(self, agent) -> tuple[dict[str, list[list[str]]], list[dict[str, Any]]]:
        """Collect dynamic slash subcommands (providers, models, skills, sessions, tools, MCP servers, vars, checkpoints)."""
        from . import keys, mcp_client, sessions, skills
        from .toolbox import Toolbox

        disconnect_subs = [[name, keys.info(name)["label"]] for name in keys.load()]
        model_subs = [[lv, "reasoning effort"] for lv in models.LEVELS]
        try:
            for spec in models.cached_listings():
                model_subs.append([spec, ""])
        except Exception:
            pass
        skill_subs = [["list", "list all discovered skills"], ["off", "deactivate active skills"], ["show", "show active skill body"]]
        try:
            for sk in skills.discover():
                skill_subs.append([sk.name, sk.description[:52]])
        except Exception:
            pass
        resume_subs = [["last", "resume the most recent saved session"]]
        session_rows: list[dict[str, Any]] = []
        try:
            if agent is not None:
                session_rows = sessions.list_sessions(agent.session.home, limit=100)
                for r in session_rows[:50]:
                    if r.get("id"):
                        resume_subs.append([str(r["id"]), str(r.get("title") or r["id"])[:56]])
        except Exception:
            pass

        mcp_subs: list[list[str]] = [
            ["list", "list configured external stdio MCP servers"],
            ["tools", "inspect tools exposed by configured MCP servers"],
            ["trust", "approve a project MCP server from .waza/mcp.json"],
            ["add", "register an external stdio MCP server"],
            ["rm", "remove an external MCP server"],
            ["reload", "restart and reload configured MCP servers"],
        ]
        try:
            if agent is not None:
                configs = mcp_client.load_servers(agent.session.home)
                for sname in sorted(configs):
                    c = configs[sname]
                    if not c.get("trusted", True):
                        mcp_subs.append([f"trust {sname}", "approve untrusted project MCP server"])
                    mcp_subs.append([f"tools {sname}", f"inspect tools on {sname}"])
                    mcp_subs.append([f"rm {sname}", f"remove MCP server {sname}"])
        except Exception:
            pass

        tools_subs: list[list[str]] = [
            ["show", "print a saved tool's source and tests"],
            ["test", "run fresh-namespace tests for one or all saved tools"],
            ["history", "show the tool mutation journal (versions & retirements)"],
            ["rollback", "restore a prior verified version of a tool"],
            ["approve", "approve a saved tool to run outside the sandbox"],
            ["rm", "retire a saved tool"],
            ["export", "export a saved tool to a portable .py file"],
            ["import", "verify a .py tool in the sandbox and keep it"],
        ]
        try:
            if agent is not None:
                tb = Toolbox(agent.session.home / "tools")
                unapproved = set(getattr(getattr(agent.session, "toolbox", None), "unapproved", ()))
                active_names = set(tb.names())
                for tname in tb.names()[:40]:
                    if tname in unapproved:
                        tools_subs.append([f"approve {tname}", "approve tool to run outside sandbox"])
                    tools_subs.append([f"show {tname}", f"inspect {tname}"])
                    tools_subs.append([f"test {tname}", f"run tests for {tname}"])
                    tools_subs.append([f"history {tname}", f"show mutation journal for {tname}"])
                    tools_subs.append([f"rollback {tname}", f"restore earlier version of {tname}"])
                    tools_subs.append([f"rm {tname}", f"retire {tname}"])
                    tools_subs.append([f"export {tname}", f"export {tname}.py"])
                seen_hist: set[str] = set()
                for rec in tb.history(limit=200):
                    rn = str(rec.get("name") or "")
                    if rn and rn not in active_names and rn not in seen_hist:
                        seen_hist.add(rn)
                        tools_subs.append([f"history {rn}", f"show journal for retired tool {rn}"])
                        tools_subs.append([f"rollback {rn}", f"restore retired tool {rn}"])
        except Exception:
            pass

        vars_subs: list[list[str]] = []
        try:
            if agent is not None and not self._busy:
                from .cli import _parse_inventory_vars

                sess = agent.session
                # Only peek inventory when local/in-process or already booted (avoid spawning a worker on init).
                can_peek = getattr(sess, "proc", None) is not None or bool(getattr(sess, "_booted", False)) or hasattr(sess, "repl")
                if can_peek:
                    for vname, vdesc in _parse_inventory_vars(sess.inventory())[:60]:
                        vars_subs.append([vname, vdesc[:52]])
        except Exception:
            pass

        rewind_subs: list[list[str]] = [["--files", "also restore tracked git files from checkpoint"]]
        try:
            if agent is not None:
                for i, cp in enumerate(getattr(agent, "checkpoints", ()) or (), 1):
                    label = str(cp.get("name") or f"#{i}")
                    rewind_subs.append([label, f"checkpoint #{i}"])
        except Exception:
            pass

        subs: dict[str, list[list[str]]] = {
            "/disconnect": disconnect_subs,
            "/model": model_subs,
            "/skills": skill_subs,
            "/skill": skill_subs,
            "/resume": resume_subs,
            "/mcp": mcp_subs,
            "/tools": tools_subs,
            "/vars": vars_subs,
            "/var": vars_subs,
            "/rewind": rewind_subs,
        }
        return subs, session_rows

    def refresh_subs(self):
        """Push updated dynamic subcommands (providers, models, skills, sessions, tools, MCP, vars) off the main thread."""
        with self._subs_lock:
            self._subs_gen += 1
            gen = self._subs_gen

        def _send_subs():
            subs, _ = self._collect_dynamic_subs(self.agent)
            with self._subs_lock:
                if gen != self._subs_gen:
                    return
                self.server.send({"type": "dynamic_subs", "dynamicSubs": subs})

        threading.Thread(target=_send_subs, name="waza-subs-refresh", daemon=True).start()

    def _roundtrip(self, payload, close_type: str | None = None, *, is_confirm: bool = False):
        with self._pending_lock:
            if self._disconnected:
                return None
            self._req_counter += 1
            req_id = str(self._req_counter)
            ev = threading.Event()
            box: list[Any] = []
            self._pending[req_id] = (ev, box)
            if is_confirm:
                self._pending_confirm_id = req_id
        payload["reqId"] = req_id
        if not self.server.send(payload):
            with self._pending_lock:
                self._pending.pop(req_id, None)
                if is_confirm and self._pending_confirm_id == req_id:
                    self._pending_confirm_id = None
            return None
        try:
            ev.wait()
        finally:
            with self._pending_lock:
                stale = self._pending.pop(req_id, None) is not None
                if is_confirm and self._pending_confirm_id == req_id:
                    self._pending_confirm_id = None
            if stale and close_type:
                self.server.send({"type": close_type})
        return box[0] if box else None

    # --- Ui interface ---

    def banner(self, agent):
        from . import keys, updater

        self.agent = agent
        upd = updater.cached_update()
        if upd is not None:
            self._update_latest = str(upd.get("latest") or "")
            self._update_command = str(upd.get("command_display") or "")
            self._update_notes = str(upd.get("notes") or "")
        cmds = [{"cmd": c, "help": h} for c, h in COMMANDS.items()]
        theme_subs = [[name, f"{th.label} ({th.mode}) · {th.note}"] for name, th in themes.THEMES.items()]
        provider_subs = [[name, keys.info(name)["label"]] for name in [*keys.PROVIDERS, *keys.PRESETS, *keys.SANDBOX_SERVICES]]
        disconnect_subs = [[name, keys.info(name)["label"]] for name in keys.load()]
        # Send core init immediately (<0.1ms) without waiting on disk/git scans; push history/skills/files async.
        self.server.send(
            {
                "type": "init",
                "status": self._status_payload(),
                "commands": cmds,
                "dynamicSubs": {
                    "/theme": theme_subs,
                    "/connect": provider_subs,
                    "/disconnect": disconnect_subs,
                },
            }
        )

        with self._files_lock:
            init_files_gen = self._files_gen
        with self._subs_lock:
            init_subs_gen = self._subs_gen

        def _send_async_init():
            try:
                history = _load_history(self._history_path)
            except Exception:
                history = []
            try:
                files = _scan_workspace_files(os.getcwd(), limit=2000)
            except OSError:
                files = []
            subs, rows = self._collect_dynamic_subs(agent)
            recent_session = None
            try:
                if agent is not None and rows:
                    cur_id = getattr(agent, "session_id", None)
                    cur_cwd = os.getcwd()
                    cands = [r for r in rows if r.get("id") != cur_id and int(r.get("tasks_count") or 0) > 0]
                    chosen = next((r for r in cands if r.get("cwd") == cur_cwd), cands[0] if cands else None)
                    if chosen is not None:
                        dt = max(0, int(time.time() - float(chosen.get("updated_ts") or 0)))
                        if dt < 90:
                            age = "just now"
                        elif dt < 3600:
                            age = f"{dt // 60}m ago"
                        elif dt < 86400:
                            age = f"{dt // 3600}h ago"
                        else:
                            age = f"{dt // 86400}d ago"
                        recent_session = {
                            "id": str(chosen.get("id") or ""),
                            "title": str(chosen.get("title") or chosen.get("id") or "")[:56],
                            "age": age,
                        }
            except Exception:
                recent_session = None
            extra_msg: dict[str, Any] = {
                "type": "init_extra",
                "history": history,
                "recentSession": recent_session,
            }
            with self._files_lock:
                if self._files_gen == init_files_gen:
                    self._last_files = files
                    extra_msg["files"] = files
            with self._subs_lock:
                if self._subs_gen == init_subs_gen:
                    extra_msg["dynamicSubs"] = subs
            self.server.send(extra_msg)
            # Warm lazy SDK imports (anthropic/openai) only AFTER init_extra lands so startup paints with zero GIL stall.
            warm = getattr(getattr(agent, "model", None), "warm", None)
            if callable(warm):
                try:
                    warm()
                except Exception:
                    pass

        threading.Thread(target=_send_async_init, name="waza-tui-init", daemon=True).start()

    def read(self):
        self.push_status()
        item = self._inputs.get()
        if item is None:
            raise EOFError
        if isinstance(item, _UndoToDraft):
            return str(item)
        if isinstance(item, _QueuedInput):
            item = str(item)
            self.server.send({"type": "queue_pop", "text": item})
        stripped = item.strip()
        if stripped and stripped.lower() not in ("/exit", "/quit"):
            if not getattr(self.agent, "ephemeral", False):
                _append_history(self._history_path, item)
            self.server.send({"type": "user", "text": masked(item)})
        return item

    def set_draft(self, text: str):
        self.server.send({"type": "set_draft", "text": str(text or "")})

    def say(self, text):
        self.server.send({"type": "say", "text": str(text)})
        self.push_status()

    def dim(self, text):
        self.server.send({"type": "dim", "text": str(text)})

    def warn(self, text):
        self.server.send({"type": "warn", "text": str(text)})

    def footer(self, text):
        self.server.send({"type": "footer", "text": str(text)})
        self.push_status()

    def _push_staged_images(self):
        with self._images_lock:
            payload = [
                {"id": iid, "label": str(blk.get("_label") or f"Image #{iid}"), "kb": max(1, int(blk.get("_bytes") or 0) // 1024)}
                for iid, blk in self._staged_images
            ]
        self.server.send({"type": "staged_images", "images": payload})

    def take_staged_images(self) -> list[dict[str, Any]]:
        with self._images_lock:
            if not self._staged_images:
                return []
            out = [blk for _, blk in self._staged_images]
            self._staged_images.clear()
        self.server.send({"type": "staged_images", "images": []})
        return out

    def clear(self, agent):
        with self._blocks_lock:
            self.code_blocks = []
            self._last_code = ""
        with self._images_lock:
            self._staged_images.clear()
        self._drain_queued_inputs()
        self.clear_prediction()
        with self._status_lock:
            payload = self._status_payload()
            self._last_status = payload
            self.server.send({"type": "clear", "status": payload})

    def help(self):
        # Emit compact 10-command chunks so 80-col layouts stay readable and PageUp/PageDown reaches every command.
        items = list(COMMANDS.items())
        items.append(("!<cmd>", "!<cmd>  run a shell command directly in the workspace (0 tokens)"))
        for i in range(0, len(items), 10):
            lines = []
            for cmd, text in items[i : i + 10]:
                form, _, desc = text.partition("  ") if text.startswith(cmd) else (cmd, "", text)
                lines.append(f"{form} — {desc}" if len(form) > 22 else f"{form:22}  {desc}")
            self.say("\n".join(lines))

    def set_theme(self, name):
        self.theme = themes.get(name)
        self.server.send({"type": "say", "text": f"theme: {self.theme.label} ({self.theme.name}, {self.theme.mode})"})
        self.push_status(force=True)

    def show_diff(self, diff_text):
        self.server.send({"type": "diff", "text": str(diff_text or "")})

    def show_code(self, index=None, src=None):
        if src is None:
            with self._blocks_lock:
                blocks = list(self.code_blocks)
            if not blocks:
                return self.dim("no python code blocks yet")
            if index is None:
                index = len(blocks)
            elif index < 0:
                index = len(blocks) + index + 1
            if not (1 <= index <= len(blocks)):
                return self.warn(f"no python block #{index} (1..{len(blocks)})")
            src = blocks[index - 1]
        self.server.send(
            {
                "type": "expand_code",
                "id": index,
                "code": src,
                "preview": code_preview(src, 72),
                "lines": len(src.splitlines()) or 1,
            }
        )

    def sync_code_blocks(self, messages):
        from .compact import text_of

        blocks: list[str] = []
        for m in messages or ():
            if m.get("role") != "assistant":
                continue
            src = extract(text_of(m.get("content", "")))
            if src:
                blocks.append(src)
        with self._blocks_lock:
            self.code_blocks = blocks
            self._last_code = blocks[-1] if blocks else ""
        self.server.send({"type": "sync_state"})

    def replay_messages(self, messages, *, header: str = "", warn: str = ""):
        """Hydrate the full conversation timeline into the nsh TUI in one atomic batch."""
        entries, blocks = timeline_entries_from_messages(messages, fold=self.fold)
        with self._blocks_lock:
            self.code_blocks = blocks
            self._last_code = blocks[-1] if blocks else ""
        with self._images_lock:
            self._staged_images.clear()
        self._drain_queued_inputs()
        if header:
            entries.append({"kind": "dim", "text": header})
        if warn:
            entries.append({"kind": "warn", "text": warn})
        omitted = max(0, len(entries) - _HYDRATE_MAX_ITEMS)
        with self._status_lock:
            payload = self._status_payload()
            self._last_status = payload
            self.server.send({"type": "hydrate", "items": entries[omitted:], "omitted": omitted, "status": payload})

    def clear_prediction(self):
        with self._predict_lock:
            if self._predict_timer is not None:
                self._predict_timer.cancel()
                self._predict_timer = None
            self._predict_seq += 1
        self.server.send({"type": "prediction", "text": ""})

    def start_predict(self, agent, task, answer):
        with self._predict_lock:
            if self._predict_timer is not None:
                self._predict_timer.cancel()
                self._predict_timer = None
            self._predict_seq += 1
            seq = self._predict_seq
        predictor = self.predictor
        if predictor is None or not answer:
            return
        model = agent.model

        def worker():
            with self._predict_lock:
                if seq != self._predict_seq:
                    return
            try:
                suggestion = predictor(model, task, answer) or ""
            except Exception:
                return
            with self._predict_lock:
                if seq == self._predict_seq and bool(suggestion):
                    self.server.send({"type": "prediction", "text": suggestion})

        delay = 0.5 if predictor is models.predict_next else 0.0
        if delay > 0:
            timer = threading.Timer(delay, worker)
            timer.daemon = True
            with self._predict_lock:
                if seq == self._predict_seq:
                    self._predict_timer = timer
                    timer.start()
        else:
            threading.Thread(target=worker, daemon=True).start()

    def event(self, kind, data):
        if kind == "stream":
            self._emit_stream_chunk(str(data or ""))
            return
        if kind == "stream_thinking":
            now = time.monotonic()
            chars = data.get("chars", 0) if isinstance(data, dict) else 0
            if chars and now - self._last_code_status_at >= 0.15:
                self._last_code_status_at = now
                self.server.send({"type": "working", "verb": "Thinking", "detail": f"reasoning · {chars:,} chars"})
            return
        if kind == "stream_reset":
            self._flush_stream(clear=True)
            return
        if kind == "stream_code":
            if self._stream_pending or self._stream_started:
                self._flush_stream(clear=False)
            now = time.monotonic()
            lines = data.get("lines", 1) if isinstance(data, dict) else 1
            if lines <= 1 or now - self._last_code_status_at >= 0.12:
                self._last_code_status_at = now
                with self._blocks_lock:
                    next_idx = len(self.code_blocks) + 1
                self.server.send({"type": "working", "verb": "Writing", "detail": f"python #{next_idx} ({lines}L)"})
            return
        if kind == "stream_end":
            self._flush_stream(clear=False)
            return
        if kind == "wait":
            self._flush_stream(clear=True)
            step = getattr(self.agent, "_current_turn", 0) if self.agent is not None else 0
            verb = f"Thinking · step {step}" if step > 1 else "Thinking"
            self.server.send({"type": "working", "verb": verb, "detail": ""})
        elif kind == "working":
            if isinstance(data, tuple) and len(data) == 2:
                verb, detail = str(data[0] or "Running"), str(data[1] or "")
            else:
                verb, detail = "Running", str(data or "")
            if verb == "Running" and detail.startswith("/py "):
                self._running_block = True
                self._active_run_preview = detail[:36]
            self.server.send({"type": "working", "verb": verb, "detail": detail})
        elif kind == "run":
            step = getattr(self.agent, "_current_turn", 0) if self.agent is not None else 0
            verb = f"Running · step {step}" if step > 1 else "Running"
            self._running_block = True
            self._active_run_preview = code_preview(self._last_code, 36)
            self.server.send({"type": "working", "verb": verb, "detail": code_preview(self._last_code, 60)})
        elif kind == "progress":
            line = str(data or "").strip()
            with self._busy_lock:
                can_emit = self._busy and self._running_block
            if line and can_emit:
                now = time.monotonic()
                if now - self._last_progress_at >= 0.15:
                    self._last_progress_at = now
                    step = getattr(self.agent, "_current_turn", 0) if self.agent is not None else 0
                    verb = f"Running · step {step}" if step > 1 else "Running"
                    prev = self._active_run_preview
                    detail = f"{prev} · {line}" if prev else line
                    self.server.send({"type": "working", "verb": verb, "detail": detail[:120]})
        elif kind == "steer":
            s_text = str(data or "").strip()
            if s_text:
                if not getattr(self.agent, "ephemeral", False):
                    _append_history(self._history_path, s_text)
                self.server.send({"type": "queue_pop", "text": s_text})
                self.server.send({"type": "user", "text": f"↳ {masked(s_text)}"})
        elif kind == "action":
            self._flush_stream(consumed=True)
            prose = BLOCK.sub("", data).strip()
            src = extract(data)
            with self._blocks_lock:
                self._last_code = src
                self.code_blocks.append(src)
                idx = len(self.code_blocks)
            self.server.send(
                {
                    "type": "action",
                    "id": idx,
                    "prose": prose,
                    "code": src,
                    "preview": code_preview(src, 72),
                    "lines": len(src.splitlines()) or 1,
                    "folded": self.fold,
                }
            )
        elif kind == "output":
            self._running_block = False
            self._active_run_preview = ""
            text = str(data)
            self.server.send({"type": "output", "text": text})
            pol = getattr(self.agent, "policy", None)
            if pol is not None and not getattr(pol, "network", False) and not self._net_hint_shown and looks_like_sandbox_net_block(text):
                self._net_hint_shown = True
                self.server.send({"type": "sandbox_net_hint", "text": "network blocked by sandbox"})
        elif kind == "answer":
            self._flush_stream(consumed=True)
            self.server.send({"type": "answer", "text": data if isinstance(data, str) else repr(data)})
            self.push_status()
        elif kind == "note":
            self._flush_stream(consumed=True)
            self.server.send({"type": "note", "text": str(data)})
        elif kind == "made":
            self.server.send({"type": "made", "text": f"+ made tool {data}"})
            self.push_status()
        elif kind == "learn":
            self.server.send({"type": "dim", "text": "looking for something worth keeping as a tool"})
        elif kind == "learn_hint":
            self.server.send(
                {"type": "dim", "text": "tip: recurring work detected — run /learn to turn it into a tested tool (/learn auto on)"}
            )
        elif kind == "goal":
            line, _ = goal_line(data)
            self.server.send({"type": "say", "text": line})
            self.push_status()
        elif kind == "compacting":
            self.server.send({"type": "working", "verb": "Compacting", "detail": "conversation"})
        elif kind == "compact":
            self.server.send({"type": "dim", "text": compacted(data)})
            self.push_status()

    def confirm(self, code):
        while True:
            if self.always:
                return True
            with self._blocks_lock:
                idx = len(self.code_blocks) or 1
            res = self._roundtrip(
                {"type": "confirm_req", "index": idx, "code": code, "folded": self.fold, "risk": classify_code_risk(code)},
                close_type="confirm_close",
                is_confirm=True,
            )
            if not res:
                return False
            if res.get("cycled") and self.agent is not None:
                from .cli import sync_permission

                if not sync_permission(self.agent, self):
                    with self._perm_lock:
                        self.permission = str(res.get("prev") or "ask")
                    self.push_status()
                    continue
                self.push_status()
            dec = str(res.get("decision") or "n").lower()
            if dec == "cancel":
                if self.agent is not None:
                    self.agent._goal_abort = True
                self._drain_queued_inputs()
                self.server.send({"type": "queue_cleared"})
                raise KeyboardInterrupt
            if dec == "feedback":
                fb = str(res.get("feedback") or "").strip()
                return fb if fb else False
            if dec == "a":
                self.always = True
                self.push_status()
                return True
            return dec in ("y", "yes", "")

    def pick(self, label, options, current=None, hint=None, keys=None, style_for=None):
        safe_opts = []
        for o in options:
            opt_hint = hint(o) if callable(hint) else (hint or "enter pick · esc back")
            pal = None
            if label == "theme" and o.get("value") in themes.THEMES:
                pal = themes.get(o["value"]).hex_palette()
            safe_opts.append(
                {
                    "title": str(o.get("title") or ""),
                    "value": o.get("value"),
                    "group": o.get("group") or "",
                    "mark": o.get("mark") or " ",
                    "note": str(o.get("note") or ""),
                    "hint": str(opt_hint),
                    "palette": pal,
                    "levels": list(o["levels"]) if o.get("levels") else None,
                    "level": o.get("level"),
                }
            )
        res = self._roundtrip(
            {
                "type": "pick_req",
                "label": label,
                "options": safe_opts,
                "current": current,
                "hint": safe_opts[0]["hint"] if safe_opts else "enter pick · esc back",
                "keys": keys or {},
            },
            close_type="pick_close",
        )
        if not res or not res.get("result"):
            return None
        action, idx = res["result"]
        if isinstance(idx, int) and 0 <= idx < len(options):
            picked = dict(options[idx])
            if res.get("level") is not None:
                picked["level"] = res["level"]
            return action, picked
        return None

    def line(self, prompt, *, default: str = ""):
        res = self._roundtrip(
            {"type": "line_req", "prompt": prompt, "secret": False, "default": default},
            close_type="line_close",
        )
        if res is None or res.get("cancelled"):
            return None
        return str(res.get("text") or "")

    def secret(self, prompt):
        res = self._roundtrip({"type": "line_req", "prompt": prompt, "secret": True}, close_type="line_close")
        if res is None or res.get("cancelled"):
            return None
        return str(res.get("text") or "")
