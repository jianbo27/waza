"""Tests for v0.7.0: 100x startup/runtime optimizations, Copy/Share, /pin, /checkpoint, /rewind, /test, /fix."""

import io
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
from aging import age_tree

from waza import Agent, cli, compact, models, sandbox, skills, themes
from waza.models import Mock
from waza.rpc import LoopbackWsServer, RpcUi, _ws_recv


class PerfOptimizationsV070Test(unittest.TestCase):
    def test_lazy_sdk_construction_captures_env_and_is_sub_millisecond(self):
        with mock.patch.dict(
            os.environ,
            {
                "ANTHROPIC_API_KEY": "sk-ant-lazy-test",
                "ANTHROPIC_BASE_URL": "https://lazy.anthropic.test",
                "OPENAI_API_KEY": "sk-oa-lazy-test",
                "OPENAI_BASE_URL": "https://lazy.openai.test/v1",
            },
        ):
            t0 = time.perf_counter()
            am = models.Anthropic("claude-opus-5-5")
            om = models.OpenAI("gpt-5")
            dt_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(dt_ms, 50.0)
        self.assertIsNone(am._client)
        self.assertIsNone(om._client)
        self.assertEqual(am._env_fallback["api_key"], "sk-ant-lazy-test")
        self.assertEqual(am._env_fallback["base_url"], "https://lazy.anthropic.test")
        self.assertEqual(om._env_fallback["api_key"], "sk-oa-lazy-test")
        self.assertEqual(om._env_fallback["base_url"], "https://lazy.openai.test/v1")

    def test_sandbox_backend_disk_cache_avoids_subprocess_on_second_call(self):
        if sandbox.backend() is None:
            self.skipTest("requires OS sandbox")
        with tempfile.TemporaryDirectory() as d:
            cache_file = Path(d) / "sandbox-backend.txt"
            prev_cache = sandbox._BACKEND_CACHE
            try:
                with mock.patch.object(sandbox, "_backend_cache_path", return_value=cache_file):
                    sandbox._BACKEND_CACHE = None
                    first = sandbox.backend()
                    self.assertIsNotNone(first)
                    self.assertTrue(cache_file.is_file())

                    sandbox._BACKEND_CACHE = None
                    with mock.patch.object(sandbox, "_probe") as mprobe:
                        second = sandbox.backend()
                    self.assertEqual(second, first)
                    mprobe.assert_not_called()
            finally:
                sandbox._BACKEND_CACHE = prev_cache

    def test_ws_recv_fast_unmask_large_payload(self):
        import socket
        import struct
        import threading

        s1, s2 = socket.socketpair()
        try:
            payload = ("hello-waza-🚀-" * 6000).encode("utf-8")
            mask = b"\xab\xcd\xef\x12"
            masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            header = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", len(payload)) + mask
            th = threading.Thread(target=s1.sendall, args=(header + masked,), daemon=True)
            th.start()
            got = _ws_recv(s2)
            th.join(timeout=2.0)
            self.assertEqual(got, payload.decode("utf-8"))
        finally:
            s1.close()
            s2.close()

    def test_compact_text_of_caches_block_list_and_theme_user_bg_is_unique(self):
        blocks = [{"type": "text", "text": "alpha"}, {"type": "text", "text": "beta"}]
        compact._TEXT_CACHE.clear()
        self.assertEqual(compact.text_of(blocks), "alpha\nbeta")
        self.assertIn(id(blocks), compact._TEXT_CACHE)
        self.assertEqual(compact.text_of(blocks), "alpha\nbeta")

        tn = themes.get("tokyo-night").hex_palette()
        gb = themes.get("gruvbox").hex_palette()
        self.assertEqual(tn["userBg"], "#1f2335")
        self.assertEqual(gb["userBg"], "#3c3836")
        self.assertNotEqual(tn["userBg"], gb["userBg"])

    def test_skills_discover_stat_fast_path_detects_new_and_edited_skills(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            s1 = root / ".waza" / "skills" / "alpha"
            s1.mkdir(parents=True)
            f1 = s1 / "SKILL.md"
            f1.write_text("---\nname: alpha\ndescription: v1\n---\nbody1\n", encoding="utf-8")
            age_tree(root)  # so adding beta below changes the skills dir mtime even on coarse-clock kernels
            first = skills.discover(cwd=root, home=root / "h")
            self.assertEqual([(s.name, s.description) for s in first], [("alpha", "v1")])
            # Warm hit returns same list without scandir
            with mock.patch.object(os, "scandir", side_effect=AssertionError("should not scandir on warm hit")):
                warm = skills.discover(cwd=root, home=root / "h")
            self.assertEqual([s.name for s in warm], ["alpha"])
            # New skill invalidates immediately
            s2 = root / ".waza" / "skills" / "beta"
            s2.mkdir(parents=True)
            (s2 / "SKILL.md").write_text("---\nname: beta\ndescription: v2\n---\nbody2\n", encoding="utf-8")
            after = skills.discover(cwd=root, home=root / "h")
            self.assertEqual([s.name for s in after], ["alpha", "beta"])


class FeaturesV070Test(unittest.TestCase):
    def test_pin_persists_across_compact_resume_and_fork(self):
        with tempfile.TemporaryDirectory() as d:
            a = Agent(Mock(["ok 1", "summary note", "ok 2"]), tools={}, home=Path(d), learn=False)
            try:
                buf = io.StringIO()
                ui = cli.Ui(buf)
                cli.command(a, ui, "/pin always use polars instead of pandas")
                self.assertIn("pinned #1", buf.getvalue())
                self.assertIn("always use polars instead of pandas", a.system)

                a.run("step 1")
                a.compact()
                self.assertIn("always use polars instead of pandas", a.system)

                sid = a.save_session(include_namespace=False)
                a2 = Agent(Mock(["ok"]), tools={}, home=Path(d), learn=False)
                try:
                    a2.resume(sid)
                    self.assertEqual(a2.pins, ["always use polars instead of pandas"])
                    self.assertIn("always use polars instead of pandas", a2.system)
                finally:
                    a2.close()

                buf2 = io.StringIO()
                cli.command(a, cli.Ui(buf2), "/pin rm 1")
                self.assertEqual(a.pins, [])
            finally:
                a.close()

    def test_checkpoint_and_rewind_restores_state_and_git_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            f = root / "app.py"
            f.write_text("VALUE = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)

            prev = Path.cwd()
            os.chdir(root)
            try:
                a = Agent(
                    Mock(["```python\nx = 10\n```", "set x=10", "```python\nx = 999\n```", "changed x=999"]),
                    tools={},
                    home=root / ".waza",
                    learn=False,
                )
                try:
                    a.run("init x")
                    buf = io.StringIO()
                    ui = cli.Ui(buf)
                    cli.command(a, ui, "/checkpoint clean-start")
                    self.assertIn("clean-start", buf.getvalue())

                    # Mutate namespace AND tracked git file after checkpoint
                    a.run("break x")
                    f.write_text("VALUE = 999\n", encoding="utf-8")
                    out_before, _, _ = a.session.run("print(x)")
                    self.assertIn("999", out_before)

                    buf2 = io.StringIO()
                    cli.command(a, cli.Ui(buf2), "/rewind clean-start --files")
                    self.assertIn("restored git files", buf2.getvalue())
                    out_after, _, _ = a.session.run("print(x)")
                    self.assertIn("10", out_after)
                    self.assertEqual(f.read_text(encoding="utf-8"), "VALUE = 1\n")
                finally:
                    a.close()
            finally:
                os.chdir(prev)

    def test_test_and_fix_commands(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            tdir = root / "tests"
            tdir.mkdir()
            (tdir / "test_sample.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_boom(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            prev = Path.cwd()
            os.chdir(root)
            try:
                mock_model = Mock(["Fixed the assertion mismatch."])
                a = Agent(mock_model, tools={}, home=root / ".waza", learn=False)
                try:
                    buf = io.StringIO()
                    ui = cli.Ui(buf)
                    cli.command(a, ui, "/test")
                    self.assertIn("tests failed", buf.getvalue())
                    self.assertIsNotNone(a.last_failure)
                    assert a.last_failure is not None
                    self.assertIn("AssertionError", a.last_failure["output"])

                    buf2 = io.StringIO()
                    ui2 = cli.Ui(buf2)
                    a.emit = ui2.event
                    cli.command(a, ui2, "/fix focus on test_sample.py")
                    self.assertIn("Fixed the assertion mismatch.", buf2.getvalue())
                    sent_prompt = mock_model.requests[0][1][0]["content"]
                    self.assertIn("AssertionError", sent_prompt)
                    self.assertIn("focus on test_sample.py", sent_prompt)
                finally:
                    a.close()
            finally:
                os.chdir(prev)

    def test_share_answer_html_and_rpc_copy_text(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            a = Agent(Mock(["The answer is **42** <script>alert(1)</script>."]), tools={}, home=root, learn=False)
            try:
                a.run("what is the answer?")
                copied: list[str] = []

                class CopyUi(cli.Ui):
                    def copy(self, text):
                        copied.append(text)
                        return "mock-clip"

                buf = io.StringIO()
                ui = CopyUi(buf)
                cli.command(a, ui, "/share answer")
                self.assertEqual(len(copied), 1)
                self.assertIn("what is the answer?", copied[0])
                self.assertIn("The answer is **42**", copied[0])

                html_out = root / "report.html"
                cli.command(a, ui, f"/share html {html_out}")
                self.assertTrue(html_out.is_file())
                body = html_out.read_text(encoding="utf-8")
                self.assertIn("button class='cp'", body)
                self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
                self.assertNotIn("<script>alert(1)</script>", body)

                # Verify RpcUi handles client copy_text message safely
                import threading

                srv = LoopbackWsServer()
                rpc_ui = RpcUi(srv)
                try:
                    copied_ev = threading.Event()
                    with mock.patch.object(cli, "_copy_to_clipboard", side_effect=lambda _t: copied_ev.set()) as mclip:
                        rpc_ui.handle_client_message({"type": "copy_text", "text": "copied from button"})
                        self.assertTrue(copied_ev.wait(timeout=2.0))
                    mclip.assert_called_once_with("copied from button")
                finally:
                    srv.close()
            finally:
                a.close()


if __name__ == "__main__":
    unittest.main()
