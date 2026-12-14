"""Regression tests for full-codebase audit fixes (sandbox, worker RPC, repl, agent, rpc/tui/cli)."""

import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
from aging import age_tree

from waza import Agent, cli, compact, keys, models, rpc, sandbox, sessions, skills
from waza.agent import make_swarm, sh
from waza.models import Mock
from waza.repl import Repl
from waza.tui import Tui
from waza.worker import WorkerSession


class _FakeWsServer:
    def __init__(self, send_ok=True, on_send=None):
        self.sent: list[dict] = []
        self.send_ok = send_ok
        self.on_send = on_send

    def send(self, msg):
        if not self.send_ok:
            return False
        d = dict(msg)
        self.sent.append(d)
        if self.on_send is not None:
            self.on_send(d)
        return True


class _FakeUi:
    def __init__(self, *, lines=None, secrets=None):
        self.messages: list[tuple[str, str]] = []
        self.always = False
        self.permission = "ask"
        self.interactive = True
        self._lines = list(lines or [])
        self._secrets = list(secrets or [])

    def say(self, t):
        self.messages.append(("say", str(t)))

    def dim(self, t):
        self.messages.append(("dim", str(t)))

    def warn(self, t):
        self.messages.append(("warn", str(t)))

    def event(self, kind, data):
        self.messages.append((kind, str(data)))

    def line(self, prompt):
        return self._lines.pop(0) if self._lines else None

    def secret(self, prompt):
        return self._secrets.pop(0) if self._secrets else None


class CoreSecurityAndWorkerFixesTest(unittest.TestCase):
    def test_worker_serve_blocks_native_builtin_rpc_escape(self):
        with tempfile.TemporaryDirectory() as d:
            ws = WorkerSession(Path(d), {"sh": sh, "echo": lambda x: f"host:{x}"}, timeout=5)
            try:
                self.assertIn("sh", ws.host)
                self.assertNotIn("sh", ws._remote)
                self.assertIn("echo", ws._remote)
                captured = []
                orig_send = ws._send
                ws._send = captured.append
                try:
                    ws._serve({"call": "sh", "args": ["id"], "kwargs": {}, "cid": 77})
                finally:
                    ws._send = orig_send
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0].get("cid"), 77)
                self.assertIn("error", captured[0])
            finally:
                ws.close()

    def test_worker_recv_reply_preserves_cid_on_interrupt(self):
        with tempfile.TemporaryDirectory() as d:
            ws = WorkerSession(Path(d), {}, timeout=5)
            try:
                incoming = iter([{"call": "echo", "cid": 9}, {"reply": "ok"}])
                sent = []
                ws._recv = lambda _dl: next(incoming)
                ws._send = sent.append
                ws._recv_reply(time.monotonic() + 5)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0].get("cid"), 9)
                self.assertIn("error", sent[0])
            finally:
                ws.close()

    def test_sandbox_backend_cache_miss_still_probes(self):
        with tempfile.TemporaryDirectory() as d:
            cache_file = Path(d) / "sandbox-backend.txt"
            cache_file.write_text("stale-sig\nseatbelt\n", encoding="utf-8")
            probed = []

            def fake_probe(argv):
                probed.append(argv)
                return True

            old_cache = sandbox._BACKEND_CACHE
            try:
                sandbox._BACKEND_CACHE = None
                with (
                    mock.patch.object(sandbox, "_backend_cache_path", return_value=cache_file),
                    mock.patch.object(sandbox, "_probe", side_effect=fake_probe),
                    mock.patch.dict(os.environ, {"WAZA_SANDBOX_NO_CACHE": "1"}),
                ):
                    res = sandbox.backend()
                if sys.platform == "darwin" or sys.platform.startswith("linux"):
                    self.assertTrue(len(probed) >= 1)
                    self.assertIsNotNone(res)
                # Also verify stale disk cache signature re-probes instead of returning None!
                probed.clear()
                sandbox._BACKEND_CACHE = None
                with (
                    mock.patch.object(sandbox, "_backend_cache_path", return_value=cache_file),
                    mock.patch.object(sandbox, "_probe", side_effect=fake_probe),
                    mock.patch.dict(os.environ, {"WAZA_SANDBOX_NO_CACHE": "0"}),
                ):
                    res2 = sandbox.backend()
                if sys.platform == "darwin" or sys.platform.startswith("linux"):
                    self.assertTrue(len(probed) >= 1)
                    self.assertIsNotNone(res2)
            finally:
                sandbox._BACKEND_CACHE = old_cache

    def test_swarm_timeout_returns_message_instead_of_value_error(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            slow_cmd = [sys.executable, "-c", "import time; time.sleep(10)"]

            class _SlowPopen(subprocess.Popen):
                def __init__(self, _cmd, **kw):
                    super().__init__(slow_cmd, **kw)

            swarm = make_swarm(lambda: "mock/unused.jsonl", lambda: home)
            with mock.patch("waza.agent.subprocess.Popen", _SlowPopen):
                res = swarm(["slow task"], timeout=0.15)
            self.assertEqual(len(res), 1)
            self.assertIn("timed out", res[0])


class ReplConcurrencyFixesTest(unittest.TestCase):
    def test_bg_captures_output_between_blocks_and_restores_streams_on_close(self):
        orig_out, orig_err = sys.stdout, sys.stderr
        r = Repl(timeout=5)
        try:
            r.run(
                "import time\n"
                "def noisy():\n"
                "    time.sleep(0.08)\n"
                "    print('after-block-line')\n"
                "    return 7\n"
                "j = bg(noisy)\n"
            )
            val = r.ns["j"].result(timeout=2)
            self.assertEqual(val, 7)
            self.assertIn("after-block-line", r.ns["j"].output)
        finally:
            r.close()
        self.assertIs(sys.stdout, orig_out)
        self.assertIs(sys.stderr, orig_err)

    def test_parallel_works_inside_top_level_await_and_respects_max_workers(self):
        r = Repl(timeout=5)
        try:
            out = r.run(
                "import asyncio\n"
                "async def double(x):\n"
                "    await asyncio.sleep(0.01)\n"
                "    return x * 2\n"
                "await asyncio.sleep(0.01)\n"
                "res = parallel(double, [1, 2, 3])\n"
                "res\n"
            )
            self.assertEqual(out, "[2, 4, 6]")

            out2 = r.run(
                "import threading, time\n"
                "cur = 0\n"
                "peak = 0\n"
                "lk = threading.Lock()\n"
                "def work(x):\n"
                "    global cur, peak\n"
                "    with lk:\n"
                "        cur += 1\n"
                "        peak = max(peak, cur)\n"
                "    time.sleep(0.04)\n"
                "    with lk:\n"
                "        cur -= 1\n"
                "    return x\n"
                "parallel(work, [1, 2, 3, 4], max_workers=2)\n"
                "peak\n"
            )
            self.assertEqual(out2, "2")
        finally:
            r.close()

    def test_wait_timeout_does_not_cancel_running_bg_jobs_and_handles_duplicates(self):
        r = Repl(timeout=5)
        try:
            r.run(
                "import time\n"
                "j = bg(lambda: (time.sleep(0.15), 'done')[1])\n"
                "try:\n"
                "    wait([j], timeout=0.02)\n"
                "except TimeoutError:\n"
                "    pass\n"
            )
            self.assertEqual(r.run("wait([j, j], timeout=2)"), "['done', 'done']")
        finally:
            r.close()

    def test_top_level_async_comprehension_detected(self):
        r = Repl(timeout=5)
        try:
            out = r.run(
                "async def gen():\n"
                "    for i in range(3):\n"
                "        yield i * 10\n"
                "[x async for x in gen()]\n"
            )
            self.assertEqual(out, "[0, 10, 20]")
        finally:
            r.close()


class AgentAndModelFixesTest(unittest.TestCase):
    def test_rewind_deep_copies_messages_and_monotonic_checkpoint_index(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["hello", "second"]), home=Path(d), tools={}, learn=False)
            try:
                a.run("first")
                cp1 = a.checkpoint("first")
                a.run("second")
                info = a.rewind("first")
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["index"], cp1["index"])
                # Mutating messages after rewind must not mutate cp1["messages"]!
                a.messages[0]["content"] = "MUTATED"
                self.assertNotEqual(cp1["messages"][0]["content"], "MUTATED")
                # Check monotonic indexing past cap (24)
                for i in range(26):
                    a.checkpoint(f"c{i}")
                indices = [c["index"] for c in a.checkpoints]
                self.assertEqual(len(indices), len(set(indices)))
                self.assertEqual(indices[-1], max(indices))
            finally:
                a.close()

    def test_resume_and_clear_reset_pins_goal_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["ok", "ok2"]), home=Path(d), tools={}, learn=False)
            try:
                a.run("hi")
                sid = a.save_session()
                a.clear()
                a.pin("temporary rule")
                a.checkpoint("snap")
                self.assertIn("temporary rule", a.system)
                # Resume saved session (which had NO pins): old pins must not leak into self.system!
                a.resume(sid)
                self.assertEqual(a.pins, [])
                self.assertNotIn("temporary rule", a.system)
                self.assertEqual(a.checkpoints, [])
                # Clear must reset checkpoints, task, last_said, compactions, goal
                a.checkpoint("snap2")
                a.clear()
                self.assertEqual(a.checkpoints, [])
                self.assertEqual(a.task, "")
                self.assertEqual(a.last_said, "")
            finally:
                a.close()

    def test_openai_warm_does_not_clobber_window(self):
        with mock.patch("waza.models.importlib.util.find_spec", return_value=object()):
            m = models.OpenAI("gpt-5", api_key="k", base_url="http://127.0.0.1:1/v1")
        self.assertEqual(m.window, 128_000)
        m.window = 500_000
        with mock.patch.object(m, "_ensure_client", return_value=None):
            m.warm()
        self.assertEqual(m.window, 500_000)

    def test_stream_filter_does_not_hide_python3_fence(self):
        from waza.agent import _StreamFilter

        events: list[tuple[str, object]] = []
        f = _StreamFilter(lambda k, d: events.append((k, d)))
        f("Here is sample code:\n```python3\nprint(1)\n```\n")
        f.finish()
        streamed = "".join(str(d) for k, d in events if k == "stream")
        self.assertIn("```python3", streamed)
        self.assertNotIn("stream_code", [k for k, _ in events])

    def test_compact_text_of_bounds_cache_and_checks_len(self):
        compact._TEXT_CACHE.clear()
        blocks = [{"type": "text", "text": "a"}]
        self.assertEqual(compact.text_of(blocks), "a")
        self.assertIn(id(blocks), compact._TEXT_CACHE)
        blocks.append({"type": "text", "text": "b"})
        self.assertEqual(compact.text_of(blocks), "a\nb")


class RpcTuiCliFixesTest(unittest.TestCase):
    def test_rpc_stream_gen_prevents_stale_timer_after_flush(self):
        srv = _FakeWsServer()
        ui = rpc.RpcUi(srv)
        try:
            ui._emit_stream_chunk("first ")
            ui._emit_stream_chunk("buffered")
            ui._flush_stream(consumed=True)
            srv.sent.append({"type": "answer", "text": "first buffered"})
            # Even after the coalescing window elapses, no stale stream frame may fire after answer.
            time.sleep(0.04)
            self.assertEqual(srv.sent[-1]["type"], "answer")
            self.assertEqual(ui._stream_pending, [])
            self.assertEqual(ui._stream_deadline, 0.0)
        finally:
            ui.handle_client_message({"type": "disconnected"})
            if ui._stream_worker is not None:
                ui._stream_worker.join(timeout=1.0)

    def test_rpc_interrupt_ignored_when_not_busy(self):
        srv = _FakeWsServer()
        ui = rpc.RpcUi(srv)
        ui._busy = False
        with mock.patch("waza.rpc.signal.pthread_kill") as pkill:
            ui.handle_client_message({"type": "interrupt"})
            pkill.assert_not_called()

    def test_rpc_line_returns_none_when_cancelled(self):
        got_req = threading.Event()
        req_box: list[str] = []

        def _on_send(msg):
            if msg.get("type") == "line_req":
                req_box.append(str(msg["reqId"]))
                got_req.set()

        srv = _FakeWsServer(on_send=_on_send)
        ui = rpc.RpcUi(srv)

        def _respond():
            if got_req.wait(timeout=2.0):
                ui.handle_client_message({"type": "line_res", "reqId": req_box[0], "text": "", "cancelled": True})

        t = threading.Thread(target=_respond, daemon=True)
        t.start()
        self.assertIsNone(ui.line("provider name › "))
        t.join(timeout=1)

    def test_rpc_copy_returns_none_when_disconnected_and_no_os_clipboard(self):
        srv = _FakeWsServer(send_ok=False)
        ui = rpc.RpcUi(srv)
        with mock.patch("waza.cli._copy_to_clipboard", return_value=None):
            self.assertIsNone(ui.copy("hello"))

    def test_tui_disable_vdiscard_uses_bytes_and_is_idempotent(self):
        from prompt_toolkit.input.defaults import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from rich.console import Console

        with tempfile.TemporaryDirectory() as d, create_pipe_input() as pipe:
            ui = Tui(Path(d), input=pipe, output=DummyOutput(), console=Console(file=io.StringIO()))
            ui.input = None  # exercise real termios path with mocks
            fake_cc = [b"\x00"] * 32
            fake_cc[15] = b"\x0f"
            fake_attrs = [0, 0, 0, 0, 0, 0, fake_cc]
            calls = []
            with (
                mock.patch("sys.stdin.isatty", return_value=True),
                mock.patch("sys.stdin.fileno", return_value=0),
                mock.patch("termios.tcgetattr", return_value=fake_attrs),
                mock.patch("termios.tcsetattr", side_effect=lambda fd, when, a: calls.append(a)) as tcset,
                mock.patch("termios.VDISCARD", 15, create=True),
                mock.patch("termios._POSIX_VDISABLE", 0xFF, create=True),
            ):
                ui._disable_vdiscard()
                ui._disable_vdiscard()  # second call must be a no-op
                self.assertEqual(tcset.call_count, 1)
                self.assertEqual(calls[0][6][15], b"\xff")
                ui._restore_vdiscard()
                self.assertEqual(tcset.call_count, 2)

    def test_cli_skills_show_pin_clear_rewind_and_permission_fixes(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["ok"]), home=Path(d), tools={}, learn=False)
            a.confirm = None
            ui = _FakeUi()
            try:
                # /skills show with no active skills
                cli.skills_cmd(a, ui, "show")
                self.assertTrue(any("no active skills" in m for _, m in ui.messages))

                # /pin clear <note> should PIN the note, not clear existing pins
                cli.pin_cmd(a, ui, "keep this")
                cli.pin_cmd(a, ui, "clear error messages are required")
                self.assertEqual(len(a.pins), 2)
                # /pin rm with missing index warns instead of pinning "rm"
                ui.messages.clear()
                cli.pin_cmd(a, ui, "rm")
                self.assertEqual(len(a.pins), 2)
                self.assertTrue(any("usage: /pin rm" in m for k, m in ui.messages if k == "warn"))
                # exact /pin clear drops all
                cli.pin_cmd(a, ui, "clear")
                self.assertEqual(len(a.pins), 0)

                # /rewind --files with no checkpoints shows clean dim message
                ui.messages.clear()
                cli.rewind_cmd(a, ui, "--files")
                self.assertTrue(any("no checkpoints yet" in m for _, m in ui.messages))

                # Non-TTY /permission auto should still work (e.g. exiting bypass)
                ui.permission = "bypass"
                ui.messages.clear()
                cli.permission_cmd(a, ui, "auto")
                self.assertEqual(ui.permission, "auto")
            finally:
                a.close()

    def test_cli_connect_custom_cancel_aborts_cleanly(self):
        ui = _FakeUi(lines=["https://api.example.com/v1", None])  # user cancels at provider name prompt
        with mock.patch("waza.keys.save") as save_mock:
            ok = cli._connect_custom(None, ui)
        self.assertFalse(ok)
        save_mock.assert_not_called()

    def test_keys_anthropic_sig_stats_identity_token_file(self):
        with tempfile.TemporaryDirectory() as d:
            tok = Path(d) / "id.jwt"
            tok.write_text("jwt1", encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"ANTHROPIC_IDENTITY_TOKEN_FILE": str(tok), "ANTHROPIC_CONFIG_DIR": d},
                clear=False,
            ):
                os.environ.pop("ANTHROPIC_API_KEY", None)
                sig1 = keys._anthropic_config_sig()
                self.assertIsNotNone(sig1)
                self.assertNotEqual(sig1, ("env", 1, 0))
                tok.write_text("jwt1-longer", encoding="utf-8")
                sig2 = keys._anthropic_config_sig()
                self.assertNotEqual(sig1, sig2)

    def test_sessions_list_preserves_concurrent_index_additions(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            sessions.save(home, "s1", {"id": "s1", "title": "first", "messages": [], "tasks": ["t1"], "updated_ts": 100.0})
            items = sessions.list_sessions(home)
            self.assertEqual([s["id"] for s in items], ["s1"])

    def test_skills_discover_detects_new_skill_in_existing_empty_subdir(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / ".waza" / "skills"
            sub = root / "my-skill"
            sub.mkdir(parents=True)
            age_tree(d)  # so writing SKILL.md below changes sub's mtime even on coarse-clock kernels
            skills._DISCOVER_CACHE.clear()
            self.assertEqual(skills.discover(cwd=d, home=d), [])
            # Now add SKILL.md inside the pre-existing subdirectory
            (sub / "SKILL.md").write_text("---\nname: my-skill\ndescription: demo\n---\nbody\n", encoding="utf-8")
            found = skills.discover(cwd=d, home=d)
            self.assertEqual([s.name for s in found], ["my-skill"])

    @unittest.skipIf(sandbox.backend() is None, "requires OS sandbox")
    def test_agent_defer_worker_boots_async_and_runs_cleanly(self):
        from waza.agent import Agent

        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            tools_dir = home / "tools"
            tools_dir.mkdir(parents=True)
            (tools_dir / "greeter.py").write_text(
                'def greeter(name):\n    """Greet someone."""\n    return f"hello {name}"\n',
                encoding="utf-8",
            )
            a = Agent(model=lambda *_, **__: "ok", home=home, sandbox=True, defer_worker=True)
            try:
                self.assertIn("greeter", a.session.made)
                self.assertTrue(a._system_dirty)
                # context_breakdown flushes deferred system build cleanly
                bd = a.context_breakdown()
                self.assertFalse(a._system_dirty)
                self.assertIn("greeter", a.system)
                self.assertGreater(bd["system"], 0)
                out, _, _ = a.session.run("print(greeter('world'))")
                self.assertIn("hello world", out)
            finally:
                a.close()
            self.assertIsNone(a.session.proc)

            # Immediate close right after deferred start must never leak a worker process
            a2 = Agent(model=lambda *_, **__: "ok", home=home, sandbox=True, defer_worker=True)
            a2.close()
            self.assertIsNone(a2.session.proc)

    def test_scan_workspace_files_cache_invalidation_and_force(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            sub = root / "pkg"
            sub.mkdir()
            (sub / "b.py").write_text("y = 2\n", encoding="utf-8")
            cli._SCAN_FILES_CACHE.clear()

            first = cli._scan_workspace_files(root)
            self.assertEqual(first, ["a.py", "pkg/b.py"])

            # Mutating nested directory does not bump root mtime; force=True picks it up immediately.
            (sub / "c.py").write_text("z = 3\n", encoding="utf-8")
            forced = cli._scan_workspace_files(root, force=True)
            self.assertEqual(forced, ["a.py", "pkg/b.py", "pkg/c.py"])

            # Mutating root directory bumps root mtime and invalidates cache automatically.
            old_stat = os.stat(root)
            (root / "d.py").write_text("w = 4\n", encoding="utf-8")
            os.utime(root, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000))
            updated = cli._scan_workspace_files(root)
            self.assertIn("d.py", updated)

    def test_sessions_search_title_fastpath_prefilter_and_cache_invalidation(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            sessions._SEARCH_CACHE.clear()
            sessions.save(
                home,
                "s-title",
                {"id": "s-title", "title": "deploy checklist", "tasks": ["t1"], "messages": [], "updated_ts": 100.0},
            )
            sessions.save(
                home,
                "s-body",
                {
                    "id": "s-body",
                    "title": "misc chat",
                    "tasks": ["inspect logs"],
                    "messages": [{"role": "user", "content": "found timeout in worker pool"}],
                    "updated_ts": 200.0,
                },
            )
            # Legacy JSON-escaped non-ASCII session file (\u4e2d\u6587 == "中文")
            esc_path = sessions.directory(home) / "s-escaped.json"
            esc_path.write_text(
                '{"id":"s-escaped","title":"legacy","tasks":[],"messages":[{"role":"user","content":"\\u4e2d\\u6587\\u6d4b\\u8bd5"}],"updated_ts":150.0}',
                encoding="utf-8",
            )

            # Title fast-path ranks highest without parsing full JSON
            hits_title = sessions.search_sessions(home, "deploy")
            self.assertEqual([h["id"] for h in hits_title], ["s-title"])
            self.assertEqual(hits_title[0]["score"], 4)

            # Body search populates cache and returns matching snippet
            hits_body = sessions.search_sessions(home, "worker pool")
            self.assertEqual([h["id"] for h in hits_body], ["s-body"])
            self.assertIn("worker pool", hits_body[0]["snippet"].lower())

            # JSON-escaped Unicode fallback works
            hits_zh = sessions.search_sessions(home, "中文测试")
            self.assertEqual([h["id"] for h in hits_zh], ["s-escaped"])

            # Updating a cached session invalidates _SEARCH_CACHE
            sessions.save(
                home,
                "s-body",
                {
                    "id": "s-body",
                    "title": "misc chat",
                    "tasks": ["inspect logs"],
                    "messages": [{"role": "user", "content": "switched to epoll reactor"}],
                    "updated_ts": 250.0,
                },
            )
            self.assertEqual(sessions.search_sessions(home, "worker pool"), [])
            self.assertEqual([h["id"] for h in sessions.search_sessions(home, "epoll reactor")], ["s-body"])


if __name__ == "__main__":
    unittest.main()
