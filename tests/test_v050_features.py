import io
import os
import tempfile
import unittest
from pathlib import Path

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, sessions
from waza.cli import Ui, chat, command, cost_text, doctor_text, estimate_cost, expand_at_mentions, run_task, shell_cmd
from waza.models import Mock


class V050FeaturesTest(unittest.TestCase):
    def test_shell_escape_runs_directly_in_chat(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock([]), tools={}, home=Path(d), learn=False)
            # Direct shell_cmd + via chat() '!' prefix
            shell_cmd(ui, "echo hello-from-bang")
            text = out.getvalue()
            self.assertIn("hello-from-bang", text)
            self.assertIn("exit 0", text)
            self.assertIn("0 tokens", text)

            # Empty '!' prints usage, non-zero exit warns
            out2 = io.StringIO()
            ui2 = Ui(out2)
            shell_cmd(ui2, "")
            self.assertIn("usage: !<shell command>", out2.getvalue())

            out3 = io.StringIO()
            ui3 = Ui(out3)
            shell_cmd(ui3, "exit 3")
            self.assertIn("exit 3", out3.getvalue())
            a.close()

    def test_py_and_vars_inspect_live_namespace_with_zero_tokens(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock([]), tools={}, home=Path(d), learn=False)
            self.assertTrue(command(a, ui, "/vars"))
            self.assertIn("namespace is empty", out.getvalue())

            out.truncate(0)
            out.seek(0)
            self.assertTrue(command(a, ui, "/py nums = [10, 20, 30]; sum(nums)"))
            py_out = out.getvalue()
            self.assertIn("60", py_out)
            self.assertIn("0 tokens", py_out)
            self.assertEqual(a.total.get("in", 0), 0)

            out.truncate(0)
            out.seek(0)
            self.assertTrue(command(a, ui, "/vars"))
            self.assertIn("nums", out.getvalue())

            out.truncate(0)
            out.seek(0)
            self.assertTrue(command(a, ui, "/vars nums"))
            detail = out.getvalue()
            self.assertIn("type: builtins.list", detail)
            self.assertIn("len: 3", detail)
            self.assertIn("[10, 20, 30]", detail)
            # Temp inspection variables must not pollute user namespace
            self.assertNotIn("_v:", a.session.inventory())

            # Invalid identifier rejected cleanly
            out.truncate(0)
            out.seek(0)
            self.assertTrue(command(a, ui, "/vars __import__('os')"))
            self.assertIn("usage: /vars", out.getvalue())
            a.close()

    def test_expand_at_mentions_attaches_files_ranges_and_guards_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "notes.txt").write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
            (root / ".env").write_text("API_KEY=supersecret\n", encoding="utf-8")
            (root / ".env.example").write_text("API_KEY=changeme\n", encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")

            # Line range + punctuation trimming + ignores email addresses
            expanded, attached, warns = expand_at_mentions(
                "review @notes.txt:2-3, and email bob@example.com about @.env.example",
                cwd=root,
            )
            self.assertEqual(warns, [])
            self.assertEqual(attached, ["notes.txt (lines 2-3)", ".env.example"])
            self.assertIn("<attached_files>", expanded)
            self.assertIn("line2\nline3", expanded)
            self.assertNotIn("line1", expanded)
            self.assertIn("API_KEY=changeme", expanded)

            # Blocks .env and binary files, ignores traversal outside cwd
            expanded2, attached2, warns2 = expand_at_mentions(
                "check @.env @blob.bin @../outside.txt",
                cwd=root,
            )
            self.assertEqual(attached2, [])
            self.assertNotIn("supersecret", expanded2)
            self.assertTrue(any("sensitive file" in w for w in warns2))
            self.assertTrue(any("binary file" in w for w in warns2))

            # End-to-end through run_task: model receives <attached_files>
            prev = os.getcwd()
            try:
                os.chdir(root)
                out = io.StringIO()
                ui = Ui(out)
                m = Mock(["Looks good."])
                a = Agent(m, tools={}, home=root / "home", learn=False)
                run_task(a, ui, "summarize @notes.txt:1-2")
                sent_user = m.requests[0][1][0]["content"]
                self.assertIn("<attached_files>", sent_user)
                self.assertIn("line1\nline2", sent_user)
                self.assertIn("attached 1 file", out.getvalue())
                a.close()
            finally:
                os.chdir(prev)

    def test_fork_rename_and_search_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock(["alpha reply", "beta reply"]), tools={}, home=home, learn=False)
            a.run("investigate quantum cache miss")
            a.session.run("shared_var = 777")
            parent_id = a.session_id
            self.assertIsNotNone(parent_id)

            # /rename persists custom title
            self.assertTrue(command(a, ui, "/rename Cache Audit"))
            self.assertEqual(a.session_title, "Cache Audit")
            saved = sessions.load(home, parent_id)
            self.assertEqual(saved["title"], "Cache Audit")

            # /fork branches into a brand-new session while preserving live namespace & keeping parent untouched
            self.assertTrue(command(a, ui, "/fork Cache Experiment B"))
            fork_id = a.session_id
            self.assertNotEqual(fork_id, parent_id)
            self.assertEqual(a.session_title, "Cache Experiment B")
            self.assertEqual(a.session.run("shared_var")[0].strip(), "777")
            a.run("try experimental heuristic")
            self.assertEqual(len(a.tasks), 2)

            # Parent still has only the 1 original task
            parent_data = sessions.load(home, parent_id)
            self.assertEqual(len(parent_data["tasks"]), 1)

            # /search finds matches across titles and message contents
            hits = sessions.search_sessions(home, "experimental heuristic")
            self.assertEqual([h["id"] for h in hits], [fork_id])
            hits_title = sessions.search_sessions(home, "Cache Audit")
            self.assertEqual(hits_title[0]["id"], parent_id)

            out.truncate(0)
            out.seek(0)
            self.assertTrue(command(a, ui, "/search quantum"))
            self.assertIn("Cache Audit", out.getvalue())
            a.close()

    def test_cost_and_doctor_commands(self):
        c, saved, rates = estimate_cost("anthropic/claude-opus-5-5", 1_000_000, 800_000, 100_000)
        self.assertIsNotNone(rates)
        # 200k uncached * $5 + 800k cached * $0.50 + 100k out * $25 = $1.00 + $0.40 + $2.50 = $3.90
        self.assertAlmostEqual(c, 3.90, places=4)
        # 800k * ($5.00 - $0.50) = $3.60 saved
        self.assertAlmostEqual(saved, 3.60, places=4)

        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock(["ok"]), tools={}, home=Path(d), learn=False)
            a.model.name = "anthropic/claude-sonnet-4-5"
            a.total.update({"in": 50_000, "cached": 40_000, "out": 2_000, "tasks": 1})
            ct = cost_text(a)
            self.assertIn("claude-sonnet-4-5", ct)
            self.assertIn("saved $", ct)

            dt = doctor_text(a, ui)
            self.assertIn("waza", dt)
            self.assertIn("sandbox", dt)
            self.assertIn("skills", dt)

            self.assertTrue(command(a, ui, "/cost"))
            self.assertTrue(command(a, ui, "/doctor"))
            a.close()

    def test_chat_dispatches_bang_shell_escape(self):
        class _ScriptedUi(Ui):
            def __init__(self, lines, stream):
                super().__init__(stream)
                self._lines = iter(lines)

            def banner(self, agent):
                pass

            def read(self):
                try:
                    return next(self._lines)
                except StopIteration:
                    raise EOFError from None

        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            ui = _ScriptedUi(["!echo bang-chat-ok", "/exit"], out)
            a = Agent(Mock([]), tools={}, home=Path(d), learn=False)
            rc = chat(a, ui)
            self.assertEqual(rc, 0)
            self.assertIn("bang-chat-ok", out.getvalue())
            a.close()


if __name__ == "__main__":
    unittest.main()
