import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import __main__ as waza_main
from waza import cli
from waza.agent import Agent, project_instructions


class _RecUI:
    interactive = True

    def __init__(self, *, pick_value=None, line_value=""):
        self.said: list[str] = []
        self.warned: list[str] = []
        self.dimmed: list[str] = []
        self.events: list[tuple[str, object]] = []
        self.pick_value = pick_value
        self.line_value = line_value
        self.picked_calls: list[tuple[str, list]] = []

    def say(self, msg):
        self.said.append(str(msg))

    def warn(self, msg):
        self.warned.append(str(msg))

    def dim(self, msg):
        self.dimmed.append(str(msg))

    def event(self, kind, data):
        self.events.append((kind, data))

    def pick(self, label, options, current=None, hint=None, keys=None, style_for=None):
        self.picked_calls.append((label, options))
        if self.pick_value is None:
            return None
        for opt in options:
            if opt["value"] == self.pick_value:
                return ("enter", opt)
        return None

    def line(self, prompt):
        return self.line_value


def _init_git_repo(root: Path):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
    (root / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=root, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, env=env, check=True)
    return env


class NewFeaturesTests(unittest.TestCase):
    def test_waza_md_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".git").mkdir()
            (root / "AGENTS.md").write_text("from agents", encoding="utf-8")
            (root / "CLAUDE.md").write_text("from claude", encoding="utf-8")
            self.assertIn("from agents", project_instructions(root))
            (root / "WAZA.md").write_text("from waza", encoding="utf-8")
            txt = project_instructions(root)
            self.assertIn("from waza", txt)
            self.assertNotIn("from agents", txt)

    def test_plan_mode_lifecycle(self):
        prompts: list[str] = []

        def fake_model(messages):
            last = messages[-1]["content"]
            prompts.append(last)
            if "PLAN MODE" in last:
                return "1. Edit foo.py\n2. Run pytest"
            return "Executed plan successfully."

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=fake_model, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                ui = _RecUI()
                cli.command(agent, ui, "/plan")
                self.assertTrue(any("no active plan" in d for d in ui.dimmed))

                cli.command(agent, ui, "/plan add caching to parser")
                self.assertIsNotNone(agent.active_plan)
                assert agent.active_plan is not None
                self.assertEqual(agent.active_plan["task"], "add caching to parser")
                self.assertIn("Edit foo.py", agent.active_plan["plan"])
                self.assertIn("PLAN MODE (READ-ONLY", prompts[0])

                ui.said.clear()
                cli.command(agent, ui, "/plan")
                self.assertTrue(any("Edit foo.py" in s for s in ui.said))

                cli.command(agent, ui, "/plan go keep diff minimal")
                self.assertIsNone(agent.active_plan)
                self.assertIn("Approved plan:", prompts[-1])
                self.assertIn("keep diff minimal", prompts[-1])

                agent.active_plan = {"task": "x", "plan": "y"}
                cli.command(agent, ui, "/plan clear")
                self.assertIsNone(agent.active_plan)
            finally:
                agent.close()

    def test_review_clean_and_sensitive_filtering(self):
        seen_prompts: list[str] = []

        def fake_model(messages):
            seen_prompts.append(messages[-1]["content"])
            return "P1: app.py:2 handle empty input"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _init_git_repo(root)
            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                ui = _RecUI()
                # Clean tree costs 0 tokens (no model call).
                cli.command(agent, ui, "/review")
                self.assertEqual(len(seen_prompts), 0)
                self.assertTrue(any("nothing to review" in d for d in ui.dimmed))

                # Stage both a normal file and a sensitive .env file.
                (root / "app.py").write_text("def greet(name=''):\n    return f'hi {name}'\n", encoding="utf-8")
                (root / ".env").write_text("API_KEY=super-secret-value\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py", ".env"], cwd=root, env=env, check=True)

                cli.command(agent, ui, "/review --staged")
                self.assertEqual(len(seen_prompts), 1)
                self.assertIn("def greet(name='')", seen_prompts[0])
                self.assertNotIn("super-secret-value", seen_prompts[0])
                self.assertTrue(any(".env" in d for d in ui.dimmed))
            finally:
                os.chdir(old_cwd)
                agent.close()

    def test_commit_requires_confirmation_and_commits_on_approval(self):
        calls = 0

        def fake_model(messages):
            nonlocal calls
            calls += 1
            return "```\nfeat(app): accept name in greet\n```"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env = _init_git_repo(root)
            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                ui = _RecUI(pick_value="cancel")
                # Nothing staged -> 0 tokens.
                cli.command(agent, ui, "/commit")
                self.assertEqual(calls, 0)
                self.assertTrue(any("nothing staged" in w for w in ui.warned))

                # Stage a change, then cancel -> must NOT create a commit.
                (root / "app.py").write_text("def greet(name='world'):\n    return f'hi {name}'\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=root, env=env, check=True)
                cli.command(agent, ui, "/commit")
                self.assertEqual(calls, 1)
                log_before = subprocess.check_output(["git", "log", "--oneline"], cwd=root, text=True).splitlines()
                self.assertEqual(len(log_before), 1)

                # Approve -> commits with stripped conventional message (even with no global git config).
                ui_ok = _RecUI(pick_value="commit")
                with mock.patch.dict(
                    os.environ,
                    {
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_AUTHOR_NAME": "Test",
                        "GIT_AUTHOR_EMAIL": "t@e.com",
                        "GIT_COMMITTER_NAME": "Test",
                        "GIT_COMMITTER_EMAIL": "t@e.com",
                    },
                ):
                    cli.command(agent, ui_ok, "/commit")
                self.assertEqual(ui_ok.warned, [], ui_ok.warned)
                log_after = subprocess.check_output(["git", "log", "--format=%s"], cwd=root, text=True).splitlines()
                self.assertEqual(len(log_after), 2)
                self.assertEqual(log_after[0], "feat(app): accept name in greet")
            finally:
                os.chdir(old_cwd)
                agent.close()

    def test_tools_slash_show_test_export_import_rm_and_handoff(self):
        self.assertTrue(waza_main._needs_handoff(["tools", "import", "foo.py"]))
        self.assertTrue(waza_main._needs_handoff(["tools", "test"]))
        self.assertFalse(waza_main._needs_handoff(["tools", "export", "foo"]))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home1 = root / "home1"
            home2 = root / "home2"
            agent1 = Agent(model=lambda m: "ok", home=home1, learn=False, sandbox=None)
            agent2 = Agent(model=lambda m: "ok", home=home2, learn=False, sandbox=None)
            try:
                # Create a verified tool in agent1.
                out, failed, _ = agent1.session.run(
                    'def double_it(x):\n    """Double a number."""\n    return x * 2\n'
                    'print(make_tool(double_it, "assert double_it(3) == 6"))\n'
                )
                self.assertFalse(failed)
                self.assertIn("kept double_it", out)

                ui = _RecUI()
                cli.command(agent1, ui, "/tools")
                self.assertTrue(any("double_it" in s for s in ui.said))

                ui.said.clear()
                cli.command(agent1, ui, "/tools show double_it")
                self.assertTrue(any("def double_it(x):" in s and "def test_double_it():" in s for s in ui.said))

                ui.said.clear()
                cli.command(agent1, ui, "/tools test double_it")
                self.assertTrue(any("ok   double_it" in s and "1/1 tool tests passed" in s for s in ui.said))

                exported = root / "exported" / "double_it.py"
                cli.command(agent1, ui, f"/tools export double_it {exported}")
                self.assertTrue(exported.is_file())

                # Import into clean agent2 via sandboxed make_tool gate.
                ui2 = _RecUI()
                cli.command(agent2, ui2, f"/tools import {exported}")
                self.assertTrue(any("imported `double_it`" in s for s in ui2.said), ui2.warned)
                out2, failed2, _ = agent2.session.run("print(double_it(21))")
                self.assertFalse(failed2)
                self.assertEqual(out2.strip(), "42")

                # Broken tool file must be rejected.
                bad = root / "bad_tool.py"
                bad.write_text(
                    'def bad_tool(x):\n    """Broken."""\n    return x\n\n\ndef test_bad_tool():\n    assert bad_tool(1) == 999\n',
                    encoding="utf-8",
                )
                ui2.warned.clear()
                cli.command(agent2, ui2, f"/tools import {bad}")
                self.assertTrue(any("rejected" in w for w in ui2.warned))
                self.assertNotIn("bad_tool", agent2.session.made)

                # Retire tool in agent1.
                cli.command(agent1, ui, "/tools rm double_it")
                self.assertTrue(any("retired tool `double_it`" in s for s in ui.said))
            finally:
                agent1.close()
                agent2.close()

    def test_init_guards_existing_and_path_traversal(self):
        called = 0

        def fake_model(messages):
            nonlocal called
            called += 1
            return "done"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                ui = _RecUI()
                cli.command(agent, ui, "/init ../escape.md")
                self.assertEqual(called, 0)
                self.assertTrue(any("must be WAZA.md" in w for w in ui.warned))

                (root / "WAZA.md").write_text("# existing\n", encoding="utf-8")
                ui.warned.clear()
                cli.command(agent, ui, "/init")
                self.assertEqual(called, 0)
                self.assertTrue(any("already exists" in w for w in ui.warned))

                cli.command(agent, ui, "/init --force")
                self.assertEqual(called, 1)
                self.assertIn("# existing", agent._instructions)
            finally:
                os.chdir(old_cwd)
                agent.close()


if __name__ == "__main__":
    unittest.main()
