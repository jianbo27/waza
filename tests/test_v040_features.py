import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output.defaults import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.console import Console

import test_review_isolation  # noqa: F401 - private HOME for the test run
from aging import age_tree

from waza import Agent, skills
from waza.cli import Ui, command
from waza.models import Mock
from waza.tui import Tui


def code(src):
    return f"```python\n{src}\n```"


class V040FeaturesAndPerfTest(unittest.TestCase):
    def test_make_tool_accepts_callable_test_function(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            block = (
                "def yahoo_quote(sym):\n"
                '    """Return mock quote."""\n'
                "    return {'sym': sym.upper(), 'price': 200}\n\n"
                "def test_yahoo_quote():\n"
                "    q = yahoo_quote('aapl')\n"
                "    assert q['sym'] == 'AAPL'\n"
                "    assert q['price'] == 200\n\n"
                "make_tool(yahoo_quote, test_yahoo_quote)\n"
            )
            a = Agent(Mock([code(block), "Made tool."]), tools={}, home=home, learn=False)
            r = a.run("build quote tool")
            self.assertEqual(r.answer, "Made tool.")
            self.assertIn("yahoo_quote", a.session.made)
            # Persisted file must pass check_all() in a fresh namespace
            checks = dict(a.session.check_all())
            self.assertIsNone(checks["yahoo_quote"])
            a.close()

    def test_make_tool_rejects_invalid_test_gracefully(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            block = "def helper(x):\n    return x + 1\nmake_tool(helper, 12345)\n"
            a = Agent(Mock([code(block), "Handled."]), tools={}, home=home, learn=False)
            r = a.run("bad test")
            self.assertEqual(r.answer, "Handled.")
            self.assertNotIn("helper", a.session.made)
            a.close()

    def test_defer_learn_does_not_hijack_input_and_learn_cmd_runs_on_demand(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            events = []
            # Make two tasks with recurring marks so _recurs triggers on task 2
            b1 = "import math, json\nx = math.sqrt(9)\nprint(json.dumps({'x': x}))"
            b2 = "import math, json\ny = math.sqrt(16)\nprint(json.dumps({'y': y}))"
            a = Agent(
                Mock([code(b1), code("print(1)"), "First.", code(b2), code("print(2)"), "Second.", "Nothing to keep."]),
                tools={},
                home=home,
                learn=True,
                on_event=lambda k, v: events.append((k, v)),
            )
            a.defer_learn = True
            r1 = a.run("task one")
            self.assertEqual(r1.answer, "First.")
            events.clear()
            r2 = a.run("task two")
            self.assertEqual(r2.answer, "Second.")
            # Must NOT have run foreground learn reflection; instead emitted learn_hint!
            kinds = [k for k, _ in events]
            self.assertIn("learn_hint", kinds)
            self.assertNotIn("learn", kinds)
            # Explicit /learn runs reflection on demand
            out = io.StringIO()
            ui = Ui(out)
            command(a, ui, "/learn")
            self.assertIn("learn", [k for k, _ in events])
            a.close()

    def test_undo_context_export_copy_and_diff_commands(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home = root / "home"
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(
                Mock([code("print(42)"), "Answer is 42.", "Second reply."]),
                tools={},
                home=home,
                learn=False,
            )
            a.run("compute 42")
            a.run("say second")

            # /context breakdown
            command(a, ui, "/context")
            self.assertIn("system prompt", out.getvalue())
            self.assertIn("prompt cache", out.getvalue())

            # /export markdown
            exp = root / "report.md"
            command(a, ui, f"/export {exp}")
            self.assertTrue(exp.is_file())
            md = exp.read_text(encoding="utf-8")
            self.assertIn("Answer is 42.", md)
            self.assertIn("Second reply.", md)

            # /copy answer & /copy code via mocked clipboard
            copied = []
            with mock.patch("waza.cli._copy_to_clipboard", side_effect=lambda txt: copied.append(txt) or "OSC 52"):
                command(a, ui, "/copy")
                command(a, ui, "/copy code")
            self.assertEqual(copied, ["Second reply.", "print(42)"])

            # /undo rewinds last turn only
            command(a, ui, "/undo")
            self.assertEqual(a.last_answer, "Answer is 42.")
            self.assertEqual(len(a.tasks), 1)

            # /diff inside a temporary git repo
            repo = root / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
            (repo / "a.txt").write_text("hello\n")
            subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
            (repo / "a.txt").write_text("hello world\n")
            prev = Path.cwd()
            os.chdir(repo)
            try:
                out_diff = io.StringIO()
                command(a, Ui(out_diff), "/diff")
                self.assertIn("+hello world", out_diff.getvalue())
            finally:
                os.chdir(prev)
            a.close()

    def test_classic_tui_toolbar_fits_single_line_and_at_file_completes(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as pipe:
            root = Path(d)
            (root / "alpha_target.py").write_text("pass\n")
            ui = Tui(
                root,
                input=pipe,
                output=DummyOutput(),
                console=Console(file=io.StringIO(), width=70, color_system=None),
            )
            a = Agent(Mock(["ok"]), tools={}, home=root, learn=False)
            ui.attach(a)
            # Narrow 70-col toolbar MUST fit on 1 line (<= 69 display cols) and keep trailing mode!
            bar_items = ui.toolbar()
            bar_text = "".join(t for _, t in bar_items)
            self.assertLessEqual(get_cwidth(bar_text), 69)
            self.assertEqual(bar_items[-1][1], "ask")
            # Zero artificial redraw throttle + fast Escape (15ms VT100 + 40ms chord)
            self.assertEqual(ui.prompt.app.min_redraw_interval, 0.0)
            self.assertEqual(ui.prompt.app.max_render_postpone_time, 0.0)
            self.assertLessEqual(ui.prompt.app.ttimeoutlen, 0.025)
            self.assertLessEqual(ui.prompt.app.timeoutlen, 0.06)
            # @file completion finds workspace files, and ignores emails like bob@example.com
            prev = Path.cwd()
            os.chdir(root)
            try:
                comps = [c.text for c in ui.prompt.completer.get_completions(Document("check @alpha"), CompleteEvent())]
                self.assertIn("alpha_target.py", comps)
                no_email = [c.text for c in ui.prompt.completer.get_completions(Document("mail bob@example.com hi"), CompleteEvent())]
                self.assertEqual(no_email, [])
            finally:
                os.chdir(prev)
            a.close()

    def test_skills_discover_mtime_cache_invalidates_on_new_skill(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sdir = root / ".waza" / "skills" / "one"
            sdir.mkdir(parents=True)
            (sdir / "SKILL.md").write_text("---\nname: one\ndescription: first\n---\nbody\n")
            age_tree(root)  # so adding "two" below changes the skills dir mtime even on coarse-clock kernels
            first = skills.discover(cwd=root, home=root)
            self.assertEqual([s.name for s in first], ["one"])
            # Cached hit
            second = skills.discover(cwd=root, home=root)
            self.assertEqual([s.name for s in second], ["one"])
            # Add new skill -> parent dir mtime updates -> cache invalidates cleanly
            sdir2 = root / ".waza" / "skills" / "two"
            sdir2.mkdir(parents=True)
            (sdir2 / "SKILL.md").write_text("---\nname: two\ndescription: second\n---\nbody\n")
            third = skills.discover(cwd=root, home=root)
            self.assertEqual([s.name for s in third], ["one", "two"])


if __name__ == "__main__":
    unittest.main()
