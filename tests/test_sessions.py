import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

import test_review_isolation  # noqa: F401 - private HOME for the test run
from aging import age

from waza import Agent, sessions
from waza.cli import chat
from waza.models import Mock, Reply
from waza.tui import Tui


def code(src):
    return f"```python\n{src}\n```"


class _FakeBlock:
    """Mimics an Anthropic SDK Pydantic content block."""

    def __init__(self, payload):
        self._payload = payload

    def model_dump(self, exclude_none=False):
        return dict(self._payload)


class SessionsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def test_save_and_resume_restores_conversation_namespace_and_goal(self):
        a1 = Agent(
            Mock([code("import math\nval = 41\ndef add1(n):\n    return n + 1\nprint(add1(val))"), "Answer is 42."]),
            tools={},
            home=self.home,
            learn=False,
        )
        r1 = a1.run("compute 42")
        self.assertEqual(r1.answer, "Answer is 42.")
        sid = a1.session_id
        self.assertIsNotNone(sid)
        saved_file = sessions.directory(self.home) / f"{sid}.json"
        self.assertTrue(saved_file.exists())
        self.assertEqual(stat.S_IMODE(saved_file.stat().st_mode), 0o600)
        a1.close()

        # Start a brand-new Agent and resume the saved session
        a2 = Agent(
            Mock([code("print(add1(val), int(math.sqrt(16)))"), "Still 42 and 4."]),
            tools={},
            home=self.home,
            learn=False,
        )
        info = a2.resume("last")
        self.assertIsNotNone(info)
        self.assertEqual(info["id"], sid)
        self.assertEqual(info["tasks"], 1)
        self.assertEqual(info["lost"], [])
        r2 = a2.run("use previous variables")
        self.assertEqual(r2.answer, "Still 42 and 4.")
        # Model saw earlier turns AND the restored namespace computed 42 4
        sent = a2.model.requests[0][1]
        self.assertEqual(sent[0]["content"], "compute 42")
        self.assertIn("42 4", a2.model.requests[1][1][-1]["content"])
        a2.close()

    def test_clear_preserves_previous_session_for_resume(self):
        a = Agent(Mock(["first reply", "second reply"]), tools={}, home=self.home, learn=False)
        a.run("first task")
        first_id = a.session_id
        a.clear()
        self.assertIsNone(a.session_id)
        self.assertEqual(a.messages, [])

        a.run("second task")
        self.assertNotEqual(a.session_id, first_id)

        # Resume the first session by its unique hex suffix
        info = a.resume(first_id[-6:])
        self.assertIsNotNone(info)
        self.assertEqual(info["id"], first_id)
        self.assertEqual(a.tasks, ["first task"])
        # All-digit suffixes (e.g. hex token with no a-f, or YYYYMMDD date prefix) fall through instead of returning None
        sessions.save(self.home, "20261209-112233-483921", {"id": "20261209-112233-483921", "tasks": ["numeric"], "messages": []})
        self.assertEqual(sessions.resolve(self.home, "483921")["id"], "20261209-112233-483921")
        self.assertEqual(sessions.resolve(self.home, "20261209-112233")["id"], "20261209-112233-483921")
        a.close()

    def test_serializes_sdk_content_blocks_and_blocks_path_traversal(self):
        def model(messages):
            return Reply("ok", content=[_FakeBlock({"type": "thinking", "thinking": "..."}), _FakeBlock({"type": "text", "text": "ok"})])

        a = Agent(model, tools={}, home=self.home, learn=False)
        a.run("hello")
        loaded = sessions.load(self.home, a.session_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["messages"][1]["content"][0]["type"], "thinking")
        self.assertIsNone(sessions.load(self.home, "../escape"))
        self.assertFalse(sessions.delete(self.home, "../escape"))
        a.close()

    def test_project_gitignore_excludes_sessions(self):
        project = self.home / "proj" / ".waza"
        project.mkdir(parents=True)
        Agent(Mock([]), tools={}, home=project).close()
        self.assertIn("sessions/", (project / ".gitignore").read_text())

    def test_cli_resume_flag_and_slash_command(self):
        env = dict(os.environ, WAZA_HOME=str(self.home))
        s1 = self.home / "s1.jsonl"
        s1.write_text(json.dumps(code("saved_x = 99")) + "\n" + json.dumps("stored 99") + "\n")
        p1 = subprocess.run(
            [sys.executable, "-m", "waza", "-m", f"mock/{s1}", "--no-sandbox", "--no-learn", "-p", "store x"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)

        # Resume via CLI --resume and check restored variable + history
        s2 = self.home / "s2.jsonl"
        s2.write_text(json.dumps(code("print(saved_x + 1)")) + "\n" + json.dumps("100") + "\n" + json.dumps("done") + "\n")
        p2 = subprocess.run(
            [sys.executable, "-m", "waza", "-m", f"mock/{s2}", "--no-sandbox", "--no-learn", "--resume", "-p", "check x"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertEqual(p2.stdout.strip(), "100")
        self.assertIn("100", p2.stderr)

        # Plain-mode /resume lists saved sessions and /resume 1 restores
        p3 = subprocess.run(
            [sys.executable, "-m", "waza", "-m", f"mock/{s2}", "--no-sandbox", "--plain"],
            input="/resume\n/resume 1\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(p3.returncode, 0, p3.stderr)
        self.assertIn("store x", p3.stdout)
        self.assertIn("resumed ", p3.stdout)

    def test_tui_resume_picker_restores_and_deletes(self):
        # Create two saved sessions first
        a1 = Agent(Mock(["ans 1"]), tools={}, home=self.home, learn=False)
        a1.run("first saved task")
        sid1 = a1.session_id
        a1.close()

        a2 = Agent(Mock(["ans 2"]), tools={}, home=self.home, learn=False)
        a2.run("second saved task")
        sid2 = a2.session_id
        a2.close()

        with create_pipe_input() as pipe:
            screen = io.StringIO()
            ui = Tui(self.home, input=pipe, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            agent = Agent(Mock(["ok"]), tools={}, home=self.home, learn=False, on_event=ui.event)
            ui.attach(agent)
            # Open /resume picker, filter for 'first', Enter to resume; then open /resume, filter 'second', Ctrl-X to delete
            pipe.send_text("/resume\rfirst\r/resume\rsecond\x18\x04")
            self.assertEqual(chat(agent, ui), 0)
            out = screen.getvalue()
            self.assertIn(f"resumed {sid1}", out)
            self.assertIn(f"deleted session {sid2}", out)
            self.assertEqual(agent.session_id, sid1)
            self.assertIsNone(sessions.load(self.home, sid2))
            agent.close()

    def test_session_index_reconciles_external_add_edit_and_delete(self):
        a = Agent(Mock(["one"]), tools={}, home=self.home, learn=False)
        a.run("saved normally")
        sid1 = a.session_id
        a.close()
        folder = sessions.directory(self.home)
        self.assertEqual([s["id"] for s in sessions.list_sessions(self.home)], [sid1])

        def settle():
            # Age the folder and index (not the session files, which would rewrite the index) and let the listing
            # cache that state, so the next external change gets a newer folder mtime even on coarse-clock kernels.
            age(folder / sessions._INDEX_FILE, folder)
            sessions.list_sessions(self.home)

        # Externally dropped file (bypassing save()) is discovered and indexed cleanly
        settle()
        ext = folder / "ext-session.json"
        ext.write_text(json.dumps({"id": "ext-session", "title": "external", "tasks": ["external"], "messages": []}))
        ids = [s["id"] for s in sessions.list_sessions(self.home)]
        self.assertIn("ext-session", ids)

        # External deletion is reconciled cleanly
        settle()
        ext.unlink()
        self.assertEqual([s["id"] for s in sessions.list_sessions(self.home)], [sid1])


if __name__ == "__main__":
    unittest.main()
