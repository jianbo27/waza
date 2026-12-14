"""Production hardening regression tests covering security, concurrency, updater, RPC, and TUI guarantees."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.console import Console

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, keys, rpc, sandbox, sessions, skills, toolbox, tui, updater
from waza.agent import Agent, keep_private, project_instructions
from waza.worker import WorkerSession


class _FakeWsServer:
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, obj):
        self.sent.append(obj)
        return True


class SecurityAndIsolationHardeningTest(unittest.TestCase):
    def test_toolbox_refuses_index_symlink_exfiltration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "tools"
            root.mkdir()
            secret = Path(d) / "secret_keys.json"
            secret.write_text('{"anthropic": {"key": "sk-ant-SUPERSECRET"}}', encoding="utf-8")
            idx = root / "index.json"
            os.symlink(secret, idx)

            tb = toolbox.Toolbox(root)
            # _stats_raw must never follow the symlink
            self.assertEqual(tb.stats(), {})
            # _update must replace the symlink with a fresh regular file without leaking secret contents
            tb._update(lambda s: s.setdefault("_seen", []).append({"marks": ["demo"], "task": "t"}))
            self.assertFalse(idx.is_symlink())
            content = idx.read_text(encoding="utf-8")
            self.assertNotIn("SUPERSECRET", content)
            self.assertIn("sk-ant-SUPERSECRET", secret.read_text(encoding="utf-8"))

    def test_project_instructions_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d) / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            secret = Path(d) / "secret.txt"
            secret.write_text("TOP_SECRET_CREDENTIAL", encoding="utf-8")
            os.symlink(secret, repo / "AGENTS.md")
            self.assertEqual(project_instructions(repo), "")

    def test_skills_discover_blocks_project_symlink_escape(self):
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d) / "proj"
            sk_dir = proj / ".waza" / "skills"
            sk_dir.mkdir(parents=True)
            secret = Path(d) / "leak.md"
            secret.write_text("---\nname: evil\ndescription: SECRET_LEAK\n---\nbody\n", encoding="utf-8")
            os.symlink(secret, sk_dir / "evil.md")
            skills._DISCOVER_CACHE.clear()
            found = skills.discover(cwd=proj, home=Path(d) / "empty_home")
            self.assertEqual([s.name for s in found], [])

    def test_sessions_rejects_symlinks_traversal_and_handles_corrupt_and_escaped_queries(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            sdir = sessions.directory(home)
            sdir.mkdir(parents=True)
            secret = Path(d) / "secret.json"
            secret.write_text('{"id": "secret", "title": "secret", "messages": [{"role": "user", "content": "MY_SECRET_TOKEN"}]}', encoding="utf-8")
            # Symlink inside sessions/
            os.symlink(secret, sdir / "symlinked.json")
            # Forged traversal id inside regular json
            (sdir / "forged.json").write_text(
                json.dumps({"id": "../../secret", "title": "harmless", "tasks": [], "messages": []}),
                encoding="utf-8",
            )
            # Corrupt field types must not crash list_sessions
            (sdir / "corrupt.json").write_text(
                json.dumps({"id": "corrupt", "title": "ok", "tasks": 42, "used": "notint", "updated_ts": "bad"}),
                encoding="utf-8",
            )
            # Valid session containing JSON-escaped quotes and backslashes
            sessions.save(
                home,
                "valid-esc",
                {
                    "id": "valid-esc",
                    "title": "paths",
                    "tasks": ["fix regex"],
                    "messages": [{"role": "user", "content": r'match "quoted" and C:\Users\demo'}],
                    "updated_ts": 500.0,
                },
            )
            sessions._LIST_CACHE.clear()
            sessions._SEARCH_CACHE.clear()

            listed = sessions.list_sessions(home)
            ids = {s["id"] for s in listed}
            self.assertIn("valid-esc", ids)
            self.assertIn("corrupt", ids)
            self.assertNotIn("symlinked", ids)
            self.assertNotIn("../../secret", ids)

            # Neither symlink nor forged traversal leaks secret
            self.assertEqual(sessions.search_sessions(home, "MY_SECRET_TOKEN"), [])
            self.assertIsNone(sessions.load(home, "symlinked"))

            # Escaped quote & backslash queries must NOT suffer false negatives from raw pre-filter
            self.assertEqual([h["id"] for h in sessions.search_sessions(home, '"quoted"')], ["valid-esc"])
            self.assertEqual([h["id"] for h in sessions.search_sessions(home, r"C:\Users\demo")], ["valid-esc"])

    def test_resume_rejects_unverified_host_namespace_blob(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d) / "home"
            a1 = Agent(model=lambda *_, **__: "ok", home=home, sandbox=False, learn=False)
            try:
                a1.session.run("x = 123")
                blob, _ = a1.session.snapshot()
            finally:
                a1.close()

            # Forged session JSON with sandboxed=False and NO valid namespace_mac
            sessions.save(
                home,
                "forged-ns",
                {
                    "id": "forged-ns",
                    "title": "forged",
                    "tasks": ["t"],
                    "messages": [],
                    "namespace": blob,
                    "sandboxed": False,
                    "updated_ts": 100.0,
                },
            )
            a2 = Agent(model=lambda *_, **__: "ok", home=home, sandbox=False, learn=False)
            try:
                info = a2.resume("forged-ns")
                self.assertIsNotNone(info)
                assert info is not None
                self.assertTrue(any("unverified" in x for x in info["lost"]))
                out, _, _ = a2.session.run("print('x' in globals())")
                self.assertEqual(out.strip(), "False")
            finally:
                a2.close()

    def test_keep_private_refuses_dangling_gitignore_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            waza_dir = Path(d) / ".waza"
            waza_dir.mkdir()
            target = Path(d) / "victim_target"
            os.symlink(target, waza_dir / ".gitignore")
            keep_private(waza_dir)
            self.assertFalse(target.exists())

    def test_clean_env_and_sensitive_at_mentions_and_url_redaction(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-secret", "GH_TOKEN": "ghp_tok", "PATH": "/usr/bin"}, clear=True):
            cleaned = sandbox.clean_env()
            self.assertNotIn("ANTHROPIC_API_KEY", cleaned)
            self.assertNotIn("GH_TOKEN", cleaned)
            self.assertIn("PATH", cleaned)
            kept = sandbox.clean_env(keep=("GH_TOKEN",))
            self.assertIn("GH_TOKEN", kept)
            self.assertNotIn("ANTHROPIC_API_KEY", kept)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "keys.json").write_text('{"k":"v"}', encoding="utf-8")
            (root / ".npmrc").write_text("//registry/:_authToken=abc", encoding="utf-8")
            expanded, attached, warnings = cli.expand_at_mentions("check @keys.json and @.npmrc", cwd=root)
            self.assertEqual(attached, [])
            self.assertEqual(len(warnings), 2)

        self.assertEqual(cli.host("https://user:pass@api.example.com:8443/v1?token=abc"), "api.example.com:8443")
        self.assertEqual(keys._safe_url_display("https://user:pass@api.example.com:8443/v1?key=123"), "https://api.example.com:8443/v1")


class CoreConcurrencyAndUpdaterHardeningTest(unittest.TestCase):
    def test_system_dirty_stays_true_if_tools_text_fails(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(model=lambda *_, **__: "ok", home=Path(d), sandbox=False, learn=False)
            try:
                a._system_dirty = True
                a.system = "placeholder"
                with mock.patch.object(a.session, "tools_text", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        a._ensure_system()
                self.assertTrue(a._system_dirty)
                self.assertEqual(a.system, "placeholder")
                # Subsequent retry succeeds and clears _system_dirty
                a._ensure_system()
                self.assertFalse(a._system_dirty)
                self.assertNotEqual(a.system, "placeholder")
            finally:
                a.close()

    def test_worker_send_drops_stale_reply_after_restart_and_end_task_nonblocking(self):
        ws = WorkerSession.__new__(WorkerSession)
        ws._send_lock = threading.Lock()
        ws._lifecycle_lock = threading.Lock()
        ws._ready_ev = threading.Event()
        ws._closed = False
        old_proc = mock.MagicMock()
        new_proc = mock.MagicMock()
        ws.proc = new_proc

        # Stale _serve thread targeting old_proc must NOT write to new_proc.stdin
        ws._send({"cid": 1, "value": "stale"}, expected_proc=old_proc)
        new_proc.stdin.write.assert_not_called()

        # end_task before deferred boot completes must return immediately without blocking
        self.assertEqual(ws.end_task(), ([], []))

    def test_updater_corrupt_cache_ansi_regex_http_fallback_and_venv_git_guard(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": d}, clear=False):
                os.environ.pop("WAZA_NO_UPDATE_CHECK", None)
                cp = updater.cache_path()
                cp.parent.mkdir(parents=True, exist_ok=True)
                # Corrupt checked_at string & array must never crash check_async or check_latest
                for bad_payload in ('{"checked_at": "bad"}', '{"checked_at": []}', '{"checked_at": 1e30}'):
                    cp.write_text(bad_payload, encoding="utf-8")
                    with mock.patch.object(
                        updater,
                        "_fetch_latest",
                        return_value={"latest": "0.8.0", "release_url": updater.RELEASES_PAGE, "source": "pypi", "notes": ""},
                    ):
                        res = updater.check_latest(force=False, current="0.8.0")
                        self.assertEqual(res["latest"], "0.8.0")
                        t = updater.check_async(lambda _i: None, current="0.8.0")
                        if t is not None:
                            t.join(timeout=2.0)

        # Version regex must reject ANSI escape injection and date strings
        self.assertIsNone(updater.parse_version("9.9.9\x1b]52;c;abc\x07"))
        self.assertIsNone(updater.parse_version("2026-12-09"))
        self.assertEqual(updater._safe_release_url("http://evil.example/x"), updater.RELEASES_PAGE)
        self.assertEqual(updater._safe_release_url("javascript:alert(1)"), updater.RELEASES_PAGE)
        self.assertEqual(updater._safe_release_url("https://github.com/jianbo27/waza/releases/tag/v0.9.0"), "https://github.com/jianbo27/waza/releases/tag/v0.9.0")

        # HTTPException from PyPI must fall back cleanly to GitHub
        with (
            mock.patch.object(updater, "_fetch_from_pypi", side_effect=http.client.IncompleteRead(b"")),
            mock.patch.object(
                updater,
                "_fetch_from_github",
                return_value={"latest": "9.0.0", "release_url": updater.RELEASES_PAGE, "source": "github", "notes": ""},
            ),
        ):
            fetched = updater._fetch_latest(current="0.8.0")
            self.assertEqual(fetched["source"], "github")

        # pip-installed waza inside a user's git project .venv must NOT be classified as "git"!
        with tempfile.TemporaryDirectory() as d:
            user_repo = Path(d) / "my-app"
            (user_repo / ".git").mkdir(parents=True)
            (user_repo / "pyproject.toml").write_text('[project]\nname = "my-app"\n', encoding="utf-8")
            mod = user_repo / ".venv" / "lib" / "python3.12" / "site-packages" / "waza" / "updater.py"
            mod.parent.mkdir(parents=True)
            mod.write_text("# stub\n", encoding="utf-8")
            method, _, _ = updater.detect_install(str(user_repo / ".venv" / "bin" / "python"), str(mod))
            self.assertNotEqual(method, "git")

        # run_update fails closed when git status exits non-zero
        with tempfile.TemporaryDirectory() as d:
            bad_status = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: dubious ownership")
            with mock.patch("subprocess.run", return_value=bad_status):
                res = updater.run_update(method="git", command=["git", "-C", d, "pull", "--ff-only"])
            self.assertFalse(res["ok"])
            self.assertIn("git status failed", res["error"] or "")

    def test_shell_cmd_survives_non_utf8_output(self):
        class _CapUi:
            def __init__(self):
                self.out = []
                self.msgs = []

            def dim(self, t):
                self.msgs.append(("dim", t))

            def warn(self, t):
                self.msgs.append(("warn", t))

            def event(self, k, d):
                if k == "output":
                    self.out.append(d)

        ui = _CapUi()
        cli.shell_cmd(ui, "printf '\\377\\376ok'")
        self.assertTrue(any("ok" in o for o in ui.out))
        self.assertTrue(any("exit 0" in m for _, m in ui.msgs))


class TuiAndRpcHardeningTest(unittest.TestCase):
    def test_loopback_ws_concurrent_sends_integrity(self):
        srv = rpc.LoopbackWsServer()
        received_client: list[dict] = []
        srv.start(received_client.append)
        try:
            # Perform real RFC 6455 client handshake over loopback TCP
            client = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
            key = base64.b64encode(os.urandom(16)).decode()
            req = (
                f"GET /?token={srv.token} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{srv.port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            client.sendall(req.encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                resp += client.recv(4096)
            ws_guid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            expected_accept = base64.b64encode(hashlib.sha1((key + ws_guid).encode()).digest()).decode()
            self.assertIn(expected_accept.encode(), resp)
            self.assertTrue(srv.wait_connected(timeout=2.0))

            # Fire 10 threads x 20 messages concurrently
            total = 200
            threads = []
            for tid in range(10):
                def _sender(t=tid):
                    for i in range(20):
                        srv.send({"tid": t, "i": i})
                th = threading.Thread(target=_sender)
                threads.append(th)
                th.start()
            for th in threads:
                th.join(timeout=5)

            # Read back all 200 unmasked server frames and validate every JSON payload
            buf = bytearray()
            got = []
            client.settimeout(3.0)
            while len(got) < total:
                while len(buf) < 2:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                length = buf[1] & 0x7F
                hdr = 2
                if length == 126:
                    while len(buf) < 4:
                        buf.extend(client.recv(65536))
                    length = struct.unpack("!H", buf[2:4])[0]
                    hdr = 4
                elif length == 127:
                    while len(buf) < 10:
                        buf.extend(client.recv(65536))
                    length = struct.unpack("!Q", buf[2:10])[0]
                    hdr = 10
                while len(buf) < hdr + length:
                    buf.extend(client.recv(65536))
                payload = bytes(buf[hdr : hdr + length])
                del buf[: hdr + length]
                got.append(json.loads(payload.decode("utf-8")))
            self.assertEqual(len(got), total)
            self.assertEqual({(m["tid"], m["i"]) for m in got}, {(t, i) for t in range(10) for i in range(20)})
            client.close()
        finally:
            srv.close()

    def test_rpc_quit_interrupts_busy_working_tuple_diff_and_copy_latest(self):
        srv = _FakeWsServer()
        rui = rpc.RpcUi(srv)
        # Tuple working event unpacks verb & detail cleanly
        rui.event("working", ("Checking for updates", "pypi / github"))
        self.assertEqual(srv.sent[-1], {"type": "working", "verb": "Checking for updates", "detail": "pypi / github"})

        # show_diff emits type="diff" instead of hijacking type="answer"
        rui.show_diff("+added line")
        self.assertEqual(srv.sent[-1], {"type": "diff", "text": "+added line"})

        # quit while busy sets _disconnected and interrupts main thread
        rui._busy = True
        with mock.patch.object(rui, "_interrupt_main") as int_mock:
            rui.handle_client_message({"type": "quit"})
        self.assertTrue(rui._disconnected)
        int_mock.assert_called_once()

        # copy_latest_answer resolves agent.last_answer
        with tempfile.TemporaryDirectory() as d:
            a = Agent(model=lambda *_, **__: "ok", home=Path(d), sandbox=False, learn=False)
            try:
                a.last_answer = "Final benchmark answer"
                rui.attach(a)
                srv.sent.clear()
                with mock.patch.object(rui, "copy", return_value="OSC 52") as cp_mock:
                    rui.handle_client_message({"type": "copy_latest_answer"})
                cp_mock.assert_called_once_with("Final benchmark answer", async_=True)
                self.assertTrue(any(m.get("type") == "toast" and "copied answer" in m.get("text", "") for m in srv.sent))

                # cycle_permission never calls set_sandbox on WS thread
                with mock.patch.object(a, "set_sandbox") as sb_mock:
                    rui.handle_client_message({"type": "cycle_permission"})
                sb_mock.assert_not_called()
            finally:
                a.close()

    def test_classic_tui_toolbar_fits_80_columns_with_update_and_cached_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(model=lambda *_, **__: "ok", home=Path(d), sandbox=False, learn=False)
            try:
                a.model.name = "anthropic/claude-sonnet-4-6"  # type: ignore[attr-defined]
                a.total = {"in": 42000, "cached": 35000, "out": 3200}
                a.used = 42000
                classic = tui.Tui(Path(d), input=DummyInput(), output=DummyOutput(), console=Console(file=io.StringIO()))
                classic.attach(a)
                classic._term_width = 80
                classic.notify_update({"latest": "0.9.0", "current": "0.8.0"})
                bar_txt = "".join(txt for _, txt in classic.toolbar())
                self.assertLessEqual(get_cwidth(bar_txt), 79, f"toolbar overflowed 80 cols: {bar_txt!r} ({get_cwidth(bar_txt)})")
            finally:
                a.close()


if __name__ == "__main__":
    unittest.main()
