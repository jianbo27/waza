"""Tests for v0.6.0: async/concurrent REPL, multiplexed sandbox RPC, custom /connect, GLIBC fallback, interrupts, and audit fixes."""

import io
import os
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, Session, cli, config, keys, models, nsh_host, repl, sandbox
from waza.models import Mock
from waza.rpc import LoopbackWsServer, RpcUi
from waza.worker import WorkerSession


class AsyncConcurrentReplTest(unittest.TestCase):
    def test_top_level_await_async_for_with_and_persistent_loop(self):
        with tempfile.TemporaryDirectory() as d:
            s = Session(home=Path(d), tools={})
            try:
                out1, sub1, _ = s.run(
                    "import asyncio\n"
                    "q = asyncio.Queue()\n"
                    "await q.put(41)\n"
                    "class Ctx:\n"
                    "    async def __aenter__(self): return 1\n"
                    "    async def __aexit__(self, *a): pass\n"
                    "async def gen():\n"
                    "    for x in [10, 20]:\n"
                    "        await asyncio.sleep(0.001)\n"
                    "        yield x\n"
                    "tot = 0\n"
                    "async with Ctx() as c:\n"
                    "    async for v in gen():\n"
                    "        tot += v + c\n"
                    "tot"
                )
                self.assertFalse(s.error, out1)
                self.assertFalse(sub1)
                self.assertIn("32", out1)

                # Same event loop persists across blocks: queue created in block 1 works in block 2.
                out2, sub2, val2 = s.run("submit(await q.get() + 1)")
                self.assertFalse(s.error, out2)
                self.assertTrue(sub2)
                self.assertEqual(val2, 42)
            finally:
                s.close()

    def test_parallel_sync_and_async_order_and_speed(self):
        r = repl.Repl()
        try:
            t0 = time.monotonic()
            out = r.run(
                "import time, asyncio\n"
                "def slow(x):\n"
                "    time.sleep(0.15)\n"
                "    return x * 10\n"
                "res_sync = parallel(slow, [1, 2, 3, 4])\n"
                "async def aslow(x):\n"
                "    await asyncio.sleep(0.15)\n"
                "    return x + 100\n"
                "res_async = parallel(aslow, [1, 2, 3, 4])\n"
                "res_mixed = parallel([aslow(5), lambda: slow(6)])\n"
                "print(res_sync, res_async, res_mixed)"
            )
            dt = time.monotonic() - t0
            self.assertFalse(r.error, out)
            self.assertIn("[10, 20, 30, 40] [101, 102, 103, 104] [105, 60]", out)
            # 4 sync sleeps (0.15s) + 4 async sleeps (0.15s) + mixed (0.15s) would be 1.5s sequential;
            # concurrently it runs in ~0.45s.
            self.assertLess(dt, 0.95)
        finally:
            r.close()

    def test_bg_jobs_isolation_wait_cancel_and_slash_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["ok"]), tools={}, home=Path(d), learn=False)
            try:
                out1, _, _ = a.session.run(
                    "import time\n"
                    "def worker(msg):\n"
                    "    print('bg-line:' + msg)\n"
                    "    time.sleep(0.08)\n"
                    "    return msg.upper()\n"
                    "j1 = bg(worker, 'hello', name='greet')\n"
                    "print('foreground-only')\n"
                )
                self.assertIn("foreground-only", out1)
                self.assertNotIn("bg-line:hello", out1)

                buf = io.StringIO()
                ui = cli.Ui(buf)
                cli.command(a, ui, "/jobs")
                self.assertIn("greet", buf.getvalue())

                out2, _, _ = a.session.run("res = wait(j1); print(res, j1.output.strip())")
                self.assertIn("HELLO bg-line:hello", out2)

                # Start an async background job and cancel via /jobs cancel all
                a.session.run("import asyncio\nj2 = bg(asyncio.sleep(30), name='long')")
                buf2 = io.StringIO()
                ui2 = cli.Ui(buf2)
                cli.command(a, ui2, "/jobs cancel all")
                self.assertIn("cancelled", buf2.getvalue())
            finally:
                a.close()

    @unittest.skipIf(sandbox.backend() is None, "requires OS sandbox")
    def test_sandbox_worker_multiplexes_concurrent_host_tools(self):
        with tempfile.TemporaryDirectory() as d:
            def slow_double(x):
                """Double x after a short delay."""
                time.sleep(0.15)
                return x * 2

            pol = sandbox.Policy.default(Path(d), network=False)
            ws = WorkerSession(Path(d), {"slow_double": slow_double}, timeout=30, policy=pol)
            try:
                t0 = time.monotonic()
                out, sub, val = ws.run("submit(parallel(slow_double, [1, 2, 3, 4]))")
                dt = time.monotonic() - t0
                self.assertFalse(ws.error, out)
                self.assertTrue(sub)
                self.assertEqual(val, [2, 4, 6, 8])
                # Sequential 4 x 0.15s = 0.60s+; multiplexed RPC finishes in ~0.20s.
                self.assertLess(dt, 0.45)
            finally:
                ws.close()


class CustomConnectTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        p = mock.patch.object(Path, "home", return_value=self.home)
        p.start()
        self.addCleanup(p.stop)
        keys._LOAD_CACHE = None

    def test_custom_option_is_first_in_add_group(self):
        opts = cli.provider_options()
        add_opts = [o for o in opts if o.get("group") == "add"]
        self.assertGreater(len(add_opts), 0)
        self.assertEqual(add_opts[0]["value"], cli.OTHER)
        self.assertIn("Custom API endpoint", add_opts[0]["title"])

    def test_connect_url_anthropic_protocol_and_routing(self):
        class FakeUi:
            interactive = False

            def __init__(self, lines, secrets):
                self._lines = iter(lines)
                self._secrets = iter(secrets)
                self.msgs = []

            def line(self, prompt):
                return next(self._lines, "")

            def secret(self, prompt):
                return next(self._secrets, "")

            def say(self, text):
                self.msgs.append(("say", text))

            def dim(self, text):
                self.msgs.append(("dim", text))

            def warn(self, text):
                self.msgs.append(("warn", text))

        ui = FakeUi(lines=[""], secrets=["sk-ant-custom-0123456789abcdef"])
        with mock.patch.object(models, "listing", return_value=[]):
            rc = cli.connect_cmd(ui, ["https://api.my-relay.example/v1", "anthropic"])
        self.assertEqual(rc, 0, ui.msgs)
        saved = keys.saved("my-relay")
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved["base_url"], "https://api.my-relay.example/v1")
        self.assertEqual(saved["api"], "anthropic")
        self.assertEqual(keys.info("my-relay")["api"], "anthropic")
        self.assertIn("(anthropic)", keys.status("my-relay"))
        self.assertIn("api.my-relay.example", keys.summary("my-relay"))
        self.assertEqual(models.levels_for("my-relay/claude-sonnet-5-5"), list(models.ANTHROPIC_LEVELS))

        m = models.provider_model("my-relay", "claude-sonnet-5-5")
        self.assertIsInstance(m, models.Anthropic)
        self.assertEqual(m.auth.get("base_url"), "https://api.my-relay.example/v1")
        self.assertEqual(m.auth.get("api_key"), "sk-ant-custom-0123456789abcdef")

    def test_connect_picker_custom_endpoint_and_ctrl_k_edit(self):
        class PickerUi:
            interactive = True

            def __init__(self, picks, lines, secrets):
                self._picks = iter(picks)
                self._lines = iter(lines)
                self._secrets = iter(secrets)
                self.msgs = []

            def pick(self, label, options, current=None, hint=None, keys=None, style_for=None):
                return next(self._picks, None)

            def line(self, prompt):
                return next(self._lines, "")

            def secret(self, prompt):
                return next(self._secrets, "")

            def say(self, text):
                self.msgs.append(("say", text))

            def dim(self, text):
                self.msgs.append(("dim", text))

            def warn(self, text):
                self.msgs.append(("warn", text))

        with tempfile.TemporaryDirectory() as ud:
            a = Agent(Mock(["ok"]), tools={}, home=Path(ud), learn=False)
            try:
                # 1. Pick "+ Custom API endpoint", enter URL, custom name, openai proto, key, and model ID
                ui1 = PickerUi(
                    picks=[("take", {"value": cli.OTHER, "mark": "+"})],
                    lines=["https://gateway.local.test/v1", "mygw", "openai", "gpt-4.1-mini"],
                    secrets=["sk-gw-1234567890abcdef"],
                )
                with mock.patch.object(models, "listing", return_value=[]):
                    cli.connect_picker(a, ui1)
                saved = keys.saved("mygw")
                self.assertEqual(
                    saved,
                    {"key": "sk-gw-1234567890abcdef", "base_url": "https://gateway.local.test/v1", "api": "openai"},
                )
                self.assertEqual(a.model.spec, "mygw/gpt-4.1-mini")
                self.assertIsInstance(a.model, models.OpenAI)

                # 2. Ctrl-K on connected "mygw": change URL, keep protocol & existing key via blank Enter
                ui2 = PickerUi(
                    picks=[("key", {"value": "mygw", "mark": "●"})],
                    lines=["https://gateway2.local.test/v1", "", ""],
                    secrets=[""],
                )
                with mock.patch.object(models, "listing", return_value=[]):
                    cli.connect_picker(a, ui2)
                saved2 = keys.saved("mygw")
                assert saved2 is not None
                self.assertEqual(saved2["base_url"], "https://gateway2.local.test/v1")
                self.assertEqual(saved2["key"], "sk-gw-1234567890abcdef")
            finally:
                a.close()


class CompatInterruptAndAuditTest(unittest.TestCase):
    def test_nsh_glibc_incompatibility_cached_silently_after_first_warning(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"HOME": d}):
            fake = Path(d) / "nsh-tui-host"
            fake.write_text(
                "#!/bin/sh\n"
                "echo \"$0: /lib/x86_64-linux-gnu/libc.so.6: weak version 'GLIBC_2.39' not found\" >&2\n"
                "exit 127\n"
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

            err1 = io.StringIO()
            with mock.patch.object(sys, "stderr", err1):
                ok1 = nsh_host._check_compatible(fake, force=False)
            self.assertFalse(ok1)
            self.assertIn("glibc", err1.getvalue().lower())
            self.assertTrue(nsh_host._compat_marker(fake, "incompatible").is_file())

            # Second call with force=False hits cache silently without re-running binary.
            err2 = io.StringIO()
            with mock.patch.object(sys, "stderr", err2), mock.patch.object(subprocess, "run") as mrun:
                ok2 = nsh_host._check_compatible(fake, force=False)
            self.assertFalse(ok2)
            self.assertEqual(err2.getvalue(), "")
            mrun.assert_not_called()

            # Explicit force=True re-probes and prints the message again.
            err3 = io.StringIO()
            with mock.patch.object(sys, "stderr", err3):
                ok3 = nsh_host._check_compatible(fake, force=True)
            self.assertFalse(ok3)
            self.assertIn("glibc", err3.getvalue().lower())

    @unittest.skipIf(not hasattr(signal, "pthread_kill"), "POSIX pthread_kill required")
    def test_rpc_interrupt_breaks_blocking_main_thread_syscall(self):
        srv = LoopbackWsServer()
        ui = RpcUi(srv)
        ui.set_busy(True)
        s1, s2 = socket.socketpair()
        s1.settimeout(5.0)
        try:
            def trigger():
                time.sleep(0.05)
                ui.handle_client_message({"type": "interrupt"})

            th = threading.Thread(target=trigger, daemon=True)
            t0 = time.monotonic()
            with self.assertRaises(KeyboardInterrupt):
                th.start()
                s1.recv(1)
            dt = time.monotonic() - t0
            self.assertLess(dt, 2.0)
            th.join(timeout=1.0)
        finally:
            ui.set_busy(False)
            s1.close()
            s2.close()
            srv.close()

    def test_config_auto_learn_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(Path, "home", return_value=Path(d)):
                config._CACHE = None
                config.update(auto_learn=True)
                self.assertIs(config.get("auto_learn"), True)
                config.update(auto_learn=False)
                self.assertIs(config.get("auto_learn"), False)

    def test_one_line_test_function_is_rejected_when_assertion_fails(self):
        with tempfile.TemporaryDirectory() as d:
            s = Session(home=Path(d), tools={})
            try:
                out, _, _ = s.run(
                    "def bad(x): return x + 1\n"
                    "def test_bad(): assert bad(1) == 999\n"
                    "make_tool(bad, test_bad)\n"
                )
                self.assertNotIn("kept bad", out)
                self.assertNotIn("bad", s.made)
            finally:
                s.close()

    def test_agent_undo_ignores_internal_nudges_and_rewinds_last_user_turn(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["answer 1", "answer 2"]), tools={}, home=Path(d), learn=False)
            try:
                a.run("first question")
                a.run("second question")
                # Append a fake internal check message at the end to verify undo skips it
                a.messages.append({"role": "user", "content": "Is the task finished and its result checked? If so, reply `done`."})
                info = a.undo()
                self.assertIsNotNone(info)
                assert info is not None
                self.assertEqual(info["prompt"], "second question")
                self.assertEqual(len(a.messages), 2)
                self.assertEqual(a.messages[0]["content"], "first question")
            finally:
                a.close()

    @unittest.skipIf(sandbox.backend() != "seatbelt", "macOS Seatbelt test")
    def test_seatbelt_blocks_git_directory_rename(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("[core]\n")
            prev = Path.cwd()
            os.chdir(root)
            try:
                pol = sandbox.Policy.default(root / ".waza", network=False)
                ws = WorkerSession(root / ".waza", {}, timeout=15, policy=pol)
                try:
                    out, _, _ = ws.run(
                        "import os\n"
                        "try:\n"
                        "    os.rename('.git', '.git.bak')\n"
                        "    print('ESCAPED')\n"
                        "except PermissionError:\n"
                        "    print('BLOCKED')\n"
                    )
                    self.assertIn("BLOCKED", out)
                    self.assertNotIn("ESCAPED", out)
                    self.assertTrue((root / ".git").is_dir())
                finally:
                    ws.close()
            finally:
                os.chdir(prev)

    @unittest.skipIf(sandbox.backend() is None, "requires OS sandbox")
    def test_sandbox_snapshot_not_unpickled_into_unsandboxed_host(self):
        with tempfile.TemporaryDirectory() as d:
            pol = sandbox.Policy.default(Path(d), network=False)
            a = Agent(Mock(["```python\nsecret_var = 123\n```", "done"]), tools={}, home=Path(d), learn=False, sandbox=pol)
            try:
                a.run("set var")
                # Transitioning from sandbox to unsandboxed host refuses to execute/unpickle worker snapshot!
                lost = a.set_sandbox(None)
                self.assertTrue(any("sandbox" in x for x in lost), lost)
                out, _, _ = a.session.run("print('secret_var' in globals())")
                self.assertIn("False", out)
            finally:
                a.close()


if __name__ == "__main__":
    unittest.main()
