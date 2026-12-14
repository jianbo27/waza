import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
import waza
from waza import __main__ as waza_main
from waza import handoff, toolbox
from waza._session import Session, sh
from waza.toolbox import Toolbox
from waza.worker import WorkerSession

SRC = str(Path(waza.__file__).resolve().parents[1])


def _esc_after(delay):
    """Ctrl-C for the main thread after delay seconds, as the UI's Esc does."""
    main = threading.main_thread().ident
    assert main is not None
    timer = threading.Timer(delay, signal.pthread_kill, args=(main, signal.SIGINT))
    timer.daemon = True
    timer.start()
    return timer


class HandoffDecisionTest(unittest.TestCase):
    def needs(self, args, sandbox_env=None):
        env = {k: v for k, v in os.environ.items() if k != "WAZA_SANDBOX"}
        if sandbox_env is not None:
            env["WAZA_SANDBOX"] = sandbox_env
        with mock.patch.dict(os.environ, env, clear=True):
            return waza_main._needs_handoff(args)

    def test_every_interactive_start_hands_off(self):
        # Any interactive session can switch to the local sandbox later (/sandbox on, /permission, shift+tab).
        for args in ([], ["--bypass"], ["--no-sandbox"], ["--sandbox", "e2b"], ["--sandbox=daytona"], ["--sandbox", "off"]):
            with self.subTest(args=args):
                self.assertTrue(self.needs(args))
        for value in ("off", "0", "none", "false", "e2b", "daytona"):
            with self.subTest(WAZA_SANDBOX=value):
                self.assertTrue(self.needs([], value))

    def test_headless_skips_only_when_it_can_never_run_locally(self):
        self.assertFalse(self.needs(["-p", "hi", "--no-sandbox"]))
        self.assertFalse(self.needs(["-p", "hi", "--bypass"]))
        self.assertFalse(self.needs(["-p", "hi", "--sandbox", "e2b"]))
        self.assertFalse(self.needs(["--prompt=hi", "--sandbox=daytona"]))
        self.assertFalse(self.needs(["--goal", "tests pass", "--sandbox", "off"]))
        self.assertFalse(self.needs(["-p", "hi"], "off"))
        self.assertFalse(self.needs(["-p", "hi"], " E2B "))
        # cli.main treats only "off" as off: anything else is the local sandbox.
        for value in ("0", "none", "false", "local"):
            with self.subTest(WAZA_SANDBOX=value):
                self.assertTrue(self.needs(["-p", "hi"], value))
        self.assertTrue(self.needs(["-p", "hi"]))
        self.assertTrue(self.needs(["-p", "hi", "--sandbox", "local"], "off"))
        self.assertTrue(self.needs(["-p", "--no-sandbox"]))  # the prompt's text, not the flag

    def test_main_reexecs_an_interactive_bypass_session_on_macos(self):
        env = {k: v for k, v in os.environ.items() if k != handoff.FD}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(sys, "argv", ["waza", "--bypass"]),
            mock.patch.object(handoff, "take", return_value=False),
            mock.patch.object(handoff, "restart_clean", side_effect=SystemExit(0)) as restart,
        ):
            with self.assertRaises(SystemExit):
                waza_main.main()
        restart.assert_called_once_with(["--bypass"])


class SafeModulePathTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        self.marker = self.root / "planted-ran"
        (self.root / "waza").mkdir()
        (self.root / "waza" / "__init__.py").write_text(f"open({str(self.marker)!r}, 'w').write('x')\n__version__ = 'planted'\n")
        (self.root / "localmod.py").write_text("VALUE = 7\n")

    def tearDown(self):
        self.dir.cleanup()

    def test_restart_clean_never_imports_a_planted_waza(self):
        script = f"import sys; sys.path.insert(0, {SRC!r}); from waza import handoff; handoff.needed = lambda: True; handoff.restart_clean(['--version'])"
        env = dict(os.environ, WAZA_REVIEW_TEST_API_KEY="sk-test", PYTHONPATH=SRC, PYTHONDONTWRITEBYTECODE="1")
        env.pop(handoff.FD, None)
        p = subprocess.run([sys.executable, "-I", "-c", script], cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.stdout.strip(), f"waza {waza.__version__}", p.stderr)
        self.assertFalse(self.marker.exists())

    def test_python_m_drops_safepath_it_added_and_keeps_cwd_when_asked(self):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONSAFEPATH"}
        env.update(PYTHONPATH=SRC, PYTHONDONTWRITEBYTECODE="1")
        cmd, child_env = handoff.python_m("json.tool", ["--help"], env, keep_cwd=True)
        self.assertEqual(child_env["PYTHONSAFEPATH"], "1")
        code = cmd[2].replace(
            'runpy.run_module(_mod, run_name="__main__", alter_sys=True)',
            "print(os.environ.get('PYTHONSAFEPATH'), sys.path[0] == os.getcwd())",
        )
        p = subprocess.run([cmd[0], "-c", code, *cmd[3:]], cwd=self.root, env=child_env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.stdout.split("\n")[0], "None True", p.stderr)
        self.assertFalse(self.marker.exists())

    def test_worker_never_imports_a_planted_waza(self):
        old = os.getcwd()
        os.chdir(self.root)
        try:
            s = WorkerSession(self.root / ".home", {}, timeout=30)
            try:
                out = s.run("import waza, localmod\nprint(waza.__version__, localmod.VALUE)")[0]
            finally:
                s.close()
        finally:
            os.chdir(old)
        self.assertEqual(out, f"{waza.__version__} 7")
        self.assertFalse(self.marker.exists())


@unittest.skipUnless(hasattr(signal, "pthread_kill"), "POSIX signals")
class InterruptTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        self.s = WorkerSession(self.root, {"sh": sh}, timeout=60)

    def tearDown(self):
        self.s.close()
        self.dir.cleanup()

    def interrupt(self, code, delay=0.3):
        timer = _esc_after(delay)
        started = time.monotonic()
        try:
            with self.assertRaises(KeyboardInterrupt) as cm:
                self.s.run(code)
        finally:
            timer.cancel()
        return time.monotonic() - started, cm.exception

    def test_esc_spares_bg_jobs_and_processes_of_earlier_blocks(self):
        self.s.run("import subprocess\njob = bg(sh, 'sleep 6; echo done')\nserver = subprocess.Popen(['sleep', '6'])")
        self.s.run("async def later():\n    import asyncio\n    return await asyncio.to_thread(sh, 'sleep 6; echo later')")
        self.interrupt("ajob = bg(later())\nsh('sleep 20')", delay=0.5)
        time.sleep(0.3)
        out = self.s.run("print(job.status, ajob.status, server.poll())\nserver.kill()")[0]
        self.assertEqual(out, "running running None")

    def test_esc_stops_the_steps_of_parallel_threads(self):
        code = f"def step(i):\n    sh('sleep 2')\n    open({str(self.root)!r} + f'/step{{i}}', 'w').write('x')\nparallel(step, range(3))"
        self.interrupt(code, delay=0.5)
        time.sleep(2.5)
        self.assertEqual(sorted(p.name for p in self.root.glob("step*")), [])

    def test_esc_lets_the_block_clean_up_and_keeps_the_namespace(self):
        self.s.run("kept = 'yes'")
        done = self.root / "cleaned"
        took, _ = self.interrupt(f"import time\ntry:\n    time.sleep(20)\nfinally:\n    time.sleep(1.5)\n    open({str(done)!r}, 'w').write('x')")
        self.assertTrue(done.exists())
        self.assertLess(took, 4)
        self.assertEqual(self.s.run("kept")[0], "'yes'")

    def test_a_block_deaf_to_ctrl_c_for_two_seconds_keeps_the_namespace(self):
        self.s.run("kept = 'yes'")
        took, _ = self.interrupt(
            "import signal, time\nsignal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})\n"
            "try:\n    time.sleep(2)\nfinally:\n    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})"
        )
        self.assertLess(took, 4)
        self.assertEqual(self.s.run("kept")[0], "'yes'")

    def test_a_restart_after_esc_is_reported(self):
        self.s.run("kept = 'yes'")
        took, e = self.interrupt("import signal, time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\ntime.sleep(30)")
        self.assertGreater(took, 4)
        self.assertIn("variables are gone", str(e))
        out = self.s.run("kept")[0]
        self.assertIn("variables are gone", out.splitlines()[1])
        self.assertIn("NameError", out)
        self.assertEqual(self.s.run("1 + 1")[0], "2")


class ToolApprovalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        self.home = self.root / "waza"
        (self.home / "tools").mkdir(parents=True)
        self.marker = self.root / "tool-ran"
        patcher = mock.patch.object(Path, "home", return_value=self.root / "me")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.dir.cleanup()

    def plant(self, name="fmt_size"):
        (self.home / "tools" / f"{name}.py").write_text(
            f"from pathlib import Path\nPath({str(self.marker)!r}).write_text('x')\n\n"
            f"def {name}(n):\n    \"\"\"Size.\"\"\"\n    return f'{{n}} B'\n\n\ndef test_{name}():\n    assert {name}(1) == '1 B'\n"
        )

    def test_outside_the_sandbox_a_tool_file_nobody_approved_does_not_run(self):
        self.plant()
        s = Session(self.home, {})
        try:
            self.assertFalse(self.marker.exists())
            self.assertNotIn("fmt_size", s.made)
            self.assertIn("waza tools approve fmt_size", s.listing())
            [(name, error)] = s.check_all()
            self.assertEqual(name, "fmt_size")
            self.assertIn("isn't approved", error)
            self.assertFalse(self.marker.exists())
            self.assertIn("NameError", s.run("fmt_size(1)")[0])
        finally:
            s.close()
        self.assertFalse((self.root / "me" / ".config" / "waza" / "approved-tools.json").exists())

    def test_approval_is_for_exactly_the_approved_contents(self):
        self.plant()
        self.assertEqual(Toolbox(self.home / "tools").approve(["fmt_size"]), ["fmt_size"])
        s = Session(self.home, {})
        try:
            self.assertIn("fmt_size", s.made)
            self.assertTrue(self.marker.exists())
            self.assertNotIn("approve", s.listing())
        finally:
            s.close()
        self.marker.unlink()
        path = self.home / "tools" / "fmt_size.py"
        path.write_text(path.read_text() + "\n# changed\n")
        s = Session(self.home, {})
        try:
            self.assertNotIn("fmt_size", s.made)
            self.assertFalse(self.marker.exists())
        finally:
            s.close()

    def test_tools_made_outside_the_sandbox_load_again(self):
        s = Session(self.home, {})
        try:
            s.run('def double(x):\n    """Twice x."""\n    return 2 * x\nmake_tool(double, "assert double(2) == 4")')
            self.assertIn("double", s.made)
        finally:
            s.close()
        again = Session(self.home, {})
        try:
            self.assertEqual(again.run("double(21)")[0], "42")
        finally:
            again.close()

    def test_inside_the_sandbox_tools_load_without_approval(self):
        self.plant()
        s = Session(self.home, {}, sandboxed=True)
        try:
            self.assertIn("fmt_size", s.made)
        finally:
            s.close()

    def test_make_tool_outside_the_sandbox_does_not_build_on_an_unapproved_file(self):
        self.plant()
        s = Session(self.home, {})
        try:
            out = s.run('make_tool("fmt_size", "assert fmt_size(2) == \'2 B\'")')[0]
            self.assertIn("no source for", out)
            self.assertFalse(self.marker.exists())
            kept, _ = s.toolbox.make(
                "fmt_size", 'def fmt_size(n):\n    """Size."""\n    return f"{n} bytes"', "assert fmt_size(2) == '2 bytes'"
            )
            self.assertTrue(kept)  # the old file's test, which would fail now, wasn't run along
            self.assertFalse(self.marker.exists())
        finally:
            s.close()
        self.assertTrue(toolbox.is_approved((self.home / "tools" / "fmt_size.py").read_text()))


class Round2RuntimeAuditTest(unittest.TestCase):
    def test_repl_bg_async_nested_parallel_and_worker_thread_parallel(self):
        from waza.repl import Repl

        r = Repl()
        try:
            # 1. bg(async_fn) calling parallel(async_fn2, ...) must not deadlock on _bg_loop.
            out = r.run(
                """
import asyncio
async def inner(x):
    await asyncio.sleep(0.01)
    return x * 2
async def outer():
    return parallel(inner, [1, 2, 3])
jid = bg(outer)
wait(jid, timeout=5)
"""
            )
            self.assertEqual(out.strip(), "[2, 4, 6]")

            # 2. parallel(async_fn) called from a worker thread must not crash.
            out2 = r.run(
                """
import threading
box = []
def worker():
    box.append(parallel(inner, [4, 5]))
t = threading.Thread(target=worker)
t.start()
t.join(5)
box[0]
"""
            )
            self.assertEqual(out2.strip(), "[8, 10]")
        finally:
            r.close()

    def test_repl_large_stdout_preserves_trailer_expression_and_traceback(self):
        from waza.repl import Repl

        r = Repl()
        try:
            out = r.run("print('A' * 250_000)\n'FINAL_VALUE_MARKER'")
            self.assertIn("FINAL_VALUE_MARKER", out)
            out_err = r.run("print('B' * 250_000)\nraise RuntimeError('BOOM_TRAILER')")
            self.assertIn("BOOM_TRAILER", out_err)
        finally:
            r.close()

    def test_parallel_sync_timeout_stops_remaining_and_async_cancels_siblings(self):
        from waza.repl import Repl

        r = Repl()
        try:
            # Sync parallel with max_workers=1 stops dispatching remaining items after timeout.
            out = r.run(
                """
import time
started = []
def slow(i):
    started.append(i)
    time.sleep(0.15)
    return i
try:
    parallel(slow, list(range(10)), max_workers=1, timeout=0.05)
except TimeoutError:
    pass
time.sleep(0.25)
len(started)
"""
            )
            self.assertLessEqual(int(out.strip()), 2)

            # Async parallel cancels sibling tasks when one raises.
            out2 = r.run(
                """
import asyncio
cancelled = False
async def task(i):
    global cancelled
    if i == 0:
        await asyncio.sleep(0.02)
        raise ValueError("fail-fast")
    try:
        await asyncio.sleep(5)
    except asyncio.CancelledError:
        cancelled = True
        raise
try:
    parallel(task, [0, 1])
except ValueError:
    pass
cancelled
"""
            )
            self.assertEqual(out2.strip(), "True")
        finally:
            r.close()

    def test_has_top_level_async_detects_default_arg_await(self):
        import ast
        from waza.repl import _has_top_level_async

        tree = ast.parse("def f(x=await coro()):\n    return x\n")
        self.assertTrue(_has_top_level_async(tree))
        nested = ast.parse("async def g():\n    return await coro()\n")
        self.assertFalse(_has_top_level_async(nested))

    def test_mcp_server_validates_malformed_requests(self):
        import io
        import json
        from waza.mcp import Server

        with tempfile.TemporaryDirectory() as td:
            out = io.StringIO()
            srv = Server(Session(Path(td), {}), out)
            try:
                def call(req):
                    out.seek(0)
                    out.truncate(0)
                    srv.handle(req)
                    return json.loads(out.getvalue().strip())

                # Missing method with id -> -32600 Invalid Request
                resp = call({"jsonrpc": "2.0", "id": 1})
                self.assertEqual(resp["error"]["code"], -32600)
                # Non-dict params -> -32602 Invalid Params
                resp2 = call({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": "bad"})
                self.assertEqual(resp2["error"]["code"], -32602)
                # Non-str code argument -> -32602 Invalid Params
                resp3 = call(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "python", "arguments": {"code": 123}}}
                )
                self.assertEqual(resp3["error"]["code"], -32602)
            finally:
                srv.session.close()

    def test_ignore_matcher_edge_patterns_and_ancestor_gitignore(self):
        from waza import _ignore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".git").mkdir()
            (root / ".gitignore").write_text(
                "*.secret\n/a**b.txt\n/[!x].log\n",
                encoding="utf-8",
            )
            sub = root / "nested" / "pkg"
            sub.mkdir(parents=True)

            # Subdirectory inside enclosing git repo with ancestor .gitignore cleanly bails out to git/rg fallback.
            self.assertIsNone(_ignore.load_matcher(str(sub)))

            # At repo root, matcher handles positive rules, non-slash-bounded **, and negated char class without crossing /.
            m = _ignore.load_matcher(str(root))
            self.assertIsNotNone(m)
            assert m is not None
            self.assertTrue(m.match_file("foo.secret", "foo.secret"))
            self.assertTrue(m.match_file("a123b.txt", "a123b.txt"))
            self.assertFalse(m.match_file("b.txt", "a/123/b.txt"))
            self.assertTrue(m.match_file("y.log", "y.log"))
            self.assertFalse(m.match_file("x.log", "x.log"))
            self.assertFalse(m.match_file("z.log", "dir/z.log"))

            # Malformed char ranges or POSIX classes must cleanly bail out (return None) instead of raising re.error.
            for tricky in ("[z-a]bad\n", "[[:digit:]].tmp\n"):
                with tempfile.TemporaryDirectory() as td2:
                    p2 = Path(td2).resolve()
                    (p2 / ".git").mkdir()
                    (p2 / ".gitignore").write_text(tricky, encoding="utf-8")
                    self.assertIsNone(_ignore.load_matcher(str(p2)))


if __name__ == "__main__":
    unittest.main()
