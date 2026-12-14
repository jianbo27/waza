"""Tests for extreme harness features: batch BUILTINs, clean_output, Anthropic early cut,
speculative pipelined execution, async session save / dirty-ns cache, fast-model routing, and /perf."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, cli, models, sandbox, sessions
from waza.agent import Result, clean_output, edit_many, find_files, grep, read_many, sh
from waza.models import Anthropic, OpenAI, Reply, _PythonFenceWatcher, fast_model_for
from waza.repl import Repl
from waza.worker import WorkerSession


class _FakeAnthropicStream:
    def __init__(self, events, final_msg=None):
        self._events = list(events)
        self._final_msg = final_msg
        self.consumed = 0
        self.closed = False
        self.response = SimpleNamespace(headers={})

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True
        return False

    def __iter__(self):
        for ev in self._events:
            self.consumed += 1
            yield ev

    def get_final_message(self):
        return self._final_msg


class HarnessFeaturesTest(unittest.TestCase):
    def test_clean_output_strips_ansi_folds_cr_and_compresses_repeats(self):
        raw = "\x1b[32mPASS\x1b[0m\n10%\r50%\r100% done\nwarn\nwarn\nwarn\nwarn\nwarn\nok\nok\n"
        cleaned = clean_output(raw)
        self.assertEqual(cleaned, "PASS\n100% done\nwarn\n… (repeated 4 more times)\nok\nok\n")

        # sh() applies clean_output by default and supports raw=True opt-out
        out_clean = sh("printf '\\033[31mhi\\033[0m\\n'")
        self.assertEqual(str(out_clean), "hi")
        out_raw = sh("printf '\\033[31mhi\\033[0m\\n'", raw=True)
        self.assertIn("\x1b[31m", str(out_raw))

    def test_batch_builtins_read_many_find_files_grep_edit_many(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.py").write_text("alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "b.py").write_text("def greet():\n    return 'Hello Beta'\n", encoding="utf-8")
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("beta hidden\n", encoding="utf-8")
            (root / "bin.dat").write_bytes(b"\x00\x01beta\x02")

            # read_many (including tuple slice and graceful missing-file reporting)
            rm = str(read_many([(root / "a.py", 2, 2), root / "sub" / "b.py", root / "missing.py"]))
            self.assertIn("2  beta = 2", rm)
            self.assertIn("return 'Hello Beta'", rm)
            self.assertIn("[error: FileNotFoundError", rm)

            # find_files skips .git
            ff = str(find_files("*.py", path=root))
            self.assertIn("a.py", ff)
            self.assertIn("sub/b.py", ff)
            self.assertNotIn(".git", ff)

            # grep works with both ripgrep (if installed) and pure-Python fallback
            g1 = str(grep("beta", path=root, ignore_case=True))
            self.assertIn("a.py", g1)
            self.assertIn("b.py", g1)
            self.assertNotIn(".git", g1)
            with mock.patch("shutil.which", return_value=None):
                g2 = str(grep("beta", path=root, ignore_case=True, context=1))
                self.assertIn("a.py:2:beta = 2", g2)
                self.assertIn("sub/b.py:2:", g2)
                self.assertNotIn("bin.dat", g2)

            # edit_many is atomic: a failing edit #2 leaves file #1 completely untouched!
            with self.assertRaises(ValueError):
                edit_many([(root / "a.py", "alpha = 1", "alpha = 99"), (root / "sub" / "b.py", "NOT_FOUND", "x")])
            self.assertIn("alpha = 1", (root / "a.py").read_text(encoding="utf-8"))

            # edit_many succeeds across multiple files + multiple sequential edits on the same file
            res = str(
                edit_many(
                    [
                        (root / "a.py", "alpha = 1", "alpha = 10"),
                        (root / "a.py", "beta = 2", "beta = 20"),
                        {"path": str(root / "sub" / "b.py"), "old": "Hello Beta", "new": "Hello World"},
                    ]
                )
            )
            self.assertIn("replaced 1 occurrence", res)
            self.assertEqual((root / "a.py").read_text(encoding="utf-8"), "alpha = 10\nbeta = 20\ngamma = 3\n")
            self.assertIn("Hello World", (root / "sub" / "b.py").read_text(encoding="utf-8"))

    def test_batch_builtins_available_inside_sandboxed_worker(self):
        with tempfile.TemporaryDirectory() as d:
            ws = WorkerSession(home=Path(d), timeout=10)
            try:
                out, _, _ = ws.run("sorted(k for k in ('read_many', 'grep', 'find_files', 'edit_many') if k in globals())")
                self.assertEqual(out, "['edit_many', 'find_files', 'grep', 'read_many']")
            finally:
                ws.close()

    def test_python_fence_watcher_distinguishes_python_vs_other_fences(self):
        # Non-python fences (json, bash) must never trigger closed/abort!
        w_other = _PythonFenceWatcher()
        for ch in ["Result:\n", "```json\n", '{"x": 1}\n', "```\n", "More explanation text that exceeds twenty four chars easily!\n"]:
            self.assertIsNone(w_other.feed(ch))
        self.assertIsNone(w_other.code)

        # Python fence triggers 'closed' on closing fence and 'abort' after >24 non-ws trailing chars
        w_py = _PythonFenceWatcher(abort_after=24)
        self.assertIsNone(w_py.feed("Checking:\n```python\n"))
        self.assertIsNone(w_py.feed("x = 1 + 1\nprint(x)\n"))
        self.assertEqual(w_py.feed("```\n"), "closed")
        self.assertEqual(w_py.code, "x = 1 + 1\nprint(x)")
        self.assertIsNone(w_py.feed("   \n"))
        self.assertEqual(w_py.feed("Now let me also hallucinate a second python block right here!"), "abort")

    def test_anthropic_early_fence_cut_preserves_thinking_signature_and_usage(self):
        # Construct Anthropic adapter with mocked SDK client
        events = [
            SimpleNamespace(
                type="message_start",
                message=SimpleNamespace(
                    usage=SimpleNamespace(input_tokens=100, cache_read_input_tokens=900, cache_creation_input_tokens=0)
                ),
            ),
            SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="thinking", thinking="", signature="")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="thinking_delta", thinking="plan step")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="signature_delta", signature="sig_abc123")),
            SimpleNamespace(type="content_block_stop"),
            SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="text", text="")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="Running:\n```python\nprint(42)\n```\n")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="And here is a huge wasted second block that should be cut!")),
            SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="NEVER_REACHED_TRAILING_CHUNK")),
        ]
        fake_stream = _FakeAnthropicStream(events)
        fake_client = SimpleNamespace(
            beta=SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: fake_stream))
        )
        m = Anthropic.__new__(Anthropic)
        m.model = "claude-sonnet-4-6"
        m.spec = "anthropic/claude-sonnet-4-6"
        m.name = m.spec
        m.auth = {}
        m.source = "given"
        m.effort = "high"
        m.thinking = True
        m.max_out = None
        m.headers = {}
        m.served = None
        m._cache_ttl_ok = True
        m._block_cache_ok = True
        m._top_cache_ok = True
        m._client = fake_client
        m._anthropic = SimpleNamespace(BadRequestError=RuntimeError)

        ready_codes: list[str] = []
        reply = m("sys", [{"role": "user", "content": "hi"}], on_delta=lambda _: None, on_code_ready=ready_codes.append)
        self.assertTrue(reply.early_cut)
        self.assertTrue(fake_stream.closed)
        # Never consumed the 9th trailing event!
        self.assertEqual(fake_stream.consumed, 8)
        self.assertEqual(ready_codes, ["print(42)"])
        self.assertEqual(reply.text, "Running:\n```python\nprint(42)\n```")
        self.assertIsInstance(reply.content, list)
        assert isinstance(reply.content, list)
        self.assertEqual(reply.content[0]["type"], "thinking")
        self.assertEqual(reply.content[0]["thinking"], "plan step")
        self.assertEqual(reply.content[0]["signature"], "sig_abc123")
        self.assertEqual(reply.content[1], {"type": "text", "text": reply.text})
        self.assertEqual(reply.usage["in"], 1000)
        self.assertEqual(reply.usage["cached"], 900)
        self.assertGreater(reply.usage["out"], 0)

    @unittest.skipIf(sandbox.backend() is None, "requires OS sandbox")
    def test_speculative_pipelined_execution_overlaps_stream_tail_and_respects_confirm(self):
        class _SpecModel(models.Mock):
            supports_stream = True

            def __init__(self):
                super().__init__([])
                self.name = "mock/spec"
                self.spec = "mock/spec"
                self.turn = 0
                self.seen_output = ""

            def __call__(self, system, messages, on_delta=None, on_thinking=None, on_code_ready=None):
                self.turn += 1
                if self.turn == 1:
                    code = "import time\ntime.sleep(0.22)\nprint('SPEC_OK')"
                    text = f"```python\n{code}\n```"
                    if on_delta:
                        on_delta(text)
                    if on_code_ready:
                        on_code_ready(code)
                    # Simulate 220ms of trailing SSE network latency AFTER fence closed!
                    time.sleep(0.22)
                    return Reply(text, text, {"in": 50, "out": 20}, ttft=0.01, gen_s=0.22)
                last_msg = str(messages[-1]["content"])
                self.seen_output = last_msg
                return Reply("all done", "all done", {"in": 80, "out": 10}, ttft=0.01, gen_s=0.02)

        with tempfile.TemporaryDirectory() as d:
            # 1. With sandboxed WorkerSession + confirm=None: speculative exec runs in parallel!
            m1 = _SpecModel()
            a1 = Agent(model=m1, home=Path(d), sandbox=True, learn=False)
            try:
                # Ensure worker is booted before timing overlap
                a1.session._ensure_ready()
                t0 = time.monotonic()
                r = a1.run("test spec")
                dt = time.monotonic() - t0
                self.assertTrue(r.completed)
                self.assertEqual(r.answer, "all done")
                self.assertIn("SPEC_OK", m1.seen_output)
                self.assertEqual(a1.perf["spec_runs"], 1)
                self.assertGreater(r.spec_saved_s, 0.05)
                # Overlapped total should stay well under sequential 0.44s + overhead
                self.assertLess(dt, 0.42)
            finally:
                a1.close()

            # 2. With confirm callback (ask mode): speculative exec MUST NEVER trigger!
            m2 = _SpecModel()
            asked = []
            a2 = Agent(model=m2, home=Path(d), sandbox=True, learn=False, confirm=lambda c: (asked.append(c), False)[1])
            try:
                a2.session._ensure_ready()
                a2.run("test confirm")
                self.assertEqual(a2.perf["spec_runs"], 0)
                self.assertEqual(len(asked), 1)
            finally:
                a2.close()

    def test_dirty_ns_cache_skips_snapshot_on_prose_turns_and_async_save_flushes(self):
        with tempfile.TemporaryDirectory() as d:
            hp = Path(d)
            a = Agent(model=models.Mock(["hello prose", "```python\nx = 7\n```", "done", "second prose"]), home=hp, sandbox=False, learn=False)
            a.async_save = True
            try:
                with mock.patch.object(a.session, "snapshot", wraps=a.session.snapshot) as snap_mock:
                    # Turn 1: prose-only -> 0 snapshot calls!
                    r1 = a.run("hi")
                    self.assertTrue(r1.completed)
                    self.assertEqual(snap_mock.call_count, 0)

                    # Turn 2: runs code -> 1 snapshot call, cached in _cached_ns
                    r2 = a.run("set x")
                    self.assertTrue(r2.completed)
                    self.assertEqual(snap_mock.call_count, 1)
                    self.assertIsNotNone(a._cached_ns[0])

                    # Turn 3: prose-only -> reuses _cached_ns with 0 snapshot AND 0 sessions.load!
                    with mock.patch.object(sessions, "load", wraps=sessions.load) as load_mock:
                        r3 = a.run("thanks")
                        self.assertTrue(r3.completed)
                        self.assertEqual(snap_mock.call_count, 1)
                        self.assertEqual(load_mock.call_count, 0)

                # Closing flushes pending async writes cleanly to disk
                sid = a.session_id
                a.close()
                assert sid is not None
                saved = sessions.load(hp, sid)
                self.assertIsNotNone(saved)
                assert saved is not None
                self.assertEqual(len(saved["tasks"]), 3)
                self.assertIsNotNone(saved["namespace"])
            finally:
                a.close()

    def test_fast_model_routing_and_perf_command_and_footer_telemetry(self):
        ant = Anthropic.__new__(Anthropic)
        ant.model = "claude-opus-5-5"
        ant.spec = "anthropic/claude-opus-5-5"
        ant.auth = {}
        self.assertEqual(fast_model_for(ant), "claude-haiku-4-5")

        oa = OpenAI.__new__(OpenAI)
        oa.model = "gpt-5"
        oa.spec = "openai/gpt-5"
        oa.auth = {}
        self.assertEqual(fast_model_for(oa), "gpt-4o-mini")

        with mock.patch.dict(os.environ, {"WAZA_FAST_MODEL": "anthropic/custom-fast"}):
            self.assertEqual(fast_model_for(ant), "custom-fast")

        r = Result("ok", True, 2, 1, usage={"in": 1000, "cached": 800, "out": 200}, ttft=0.35, tok_s=84.2, early_cuts=1)
        f = cli.footer(r, seconds=1.5)
        self.assertIn("350ms ttft", f)
        self.assertIn("84 tok/s", f)
        self.assertIn("early cut", f)

        with tempfile.TemporaryDirectory() as d:
            a = Agent(model=models.Mock(["ok"]), home=Path(d), sandbox=False, learn=False)
            try:
                txt = cli.perf_text(a)
                self.assertIn("ttft", txt)
                self.assertIn("throughput", txt)
                self.assertIn("prompt cache", txt)
                self.assertIn("early cut", txt)
                self.assertIn("speculative", txt)
            finally:
                a.close()

    def test_repl_fast_path_preserves_defs_and_top_level_await(self):
        r = Repl()
        try:
            self.assertEqual(r.run("1 + 2"), "3")
            self.assertEqual(r.run("def add(a, b):\n    return a + b\nadd(3, 4)"), "7")
            self.assertIn("add", r.sources)
            self.assertEqual(r.run("import asyncio\nawait asyncio.sleep(0)\n'async-ok'"), "'async-ok'")
        finally:
            r.close()


if __name__ == "__main__":
    unittest.main()
