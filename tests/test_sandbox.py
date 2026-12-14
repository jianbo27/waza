import os
import pwd
import signal
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, Session
from waza import worker as worker_module
from waza.agent import sh
from waza.models import Mock
from waza.sandbox import Policy, backend
from waza.worker import WorkerSession


def code(src):
    return f"```python\n{src}\n```"


def lookup(key):
    """A host tool: raises KeyError for unknown keys, returns a set otherwise."""
    if key == "missing":
        raise KeyError(key)
    return {key, key.upper()}


def slow(seconds):
    """A host tool that takes its time."""
    time.sleep(seconds)
    return "done"


class WorkerTest(unittest.TestCase):
    """The worker protocol, without an OS sandbox, so it runs everywhere."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        self.made = []
        self.s = WorkerSession(self.home, {"sh": sh, "lookup": lookup, "slow": slow}, timeout=5)
        self.s.on_make = self.made.append

    def tearDown(self):
        self.s.close()
        self.dir.cleanup()

    def test_waza_s_own_tools_run_inside_the_worker(self):
        s = WorkerSession(self.home, timeout=5)
        try:
            self.assertEqual(s.run("import os\nread.__module__, edit.__module__, sh('echo $PPID') == str(os.getpid())")[0], "('waza.agent', 'waza.agent', True)")
        finally:
            s.close()

    def test_blocks_share_a_namespace_in_another_process(self):
        self.assertEqual(self.s.run("x = 41\nimport os\nos.getpid() != " + str(os.getpid())), ("True", False, None))
        self.assertEqual(self.s.run("x + 1")[0], "42")
        out, _, _ = self.s.run("1 / 0")
        self.assertIn("ZeroDivisionError", out)
        self.assertTrue(self.s.error)

    def test_host_tools_run_in_waza_s_process(self):
        self.assertEqual(self.s.run("sorted(lookup('a'))")[0], "['A', 'a']")
        self.assertIn("KeyError: 'missing'", self.s.run("lookup('missing')")[0])
        self.assertIn("its arguments must be JSON values", self.s.run("lookup(object())")[0])

    def test_time_in_host_tools_does_not_count(self):
        s = WorkerSession(self.home, {"slow": slow}, timeout=1)
        try:
            self.assertEqual(s.run("slow(1.5)")[0], "'done'")
        finally:
            s.close()

    def test_submitted_values_come_back_as_json(self):
        self.assertEqual(self.s.run("submit({'a': [1, 2]})")[1:], (True, {"a": [1, 2]}))
        self.assertEqual(self.s.run("submit({1, 2})")[2], "{1, 2}")

    def test_output_written_to_the_file_descriptors_is_captured(self):
        out = self.s.run("import os\nos.system('echo from the shell')\nprint('from python')")[0]
        self.assertIn("from the shell", out)
        self.assertIn("from python", out)

    def test_made_tools_and_use_counts(self):
        self.s.run('def inc(x):\n    """x plus one."""\n    return x + 1\nmake_tool(inc, "assert inc(1) == 2")')
        self.assertEqual(self.made, ["inc"])
        self.assertIn("inc", self.s.made)
        self.assertIn("inc(x): x plus one.", self.s.tools_text())
        self.s.run("inc(2)")
        self.assertEqual(self.s.end_task(), (["inc"], []))
        self.assertEqual(self.s.tool_schemas()[0]["name"], "inc")
        self.assertEqual(self.s.call_tool("inc", {"x": 4}), ("5", False))
        self.assertEqual(self.s.check_all(), [["inc", None]])

    def test_a_worker_that_dies_is_replaced(self):
        self.s.run("y = 1")
        out = self.s.run("import os\nos._exit(3)")[0]
        self.assertIn("exited (code 3)", out)
        self.assertIn("variables are gone", out)
        self.assertIn("NameError", self.s.run("y")[0])
        self.assertEqual(self.s.run("1 + 1")[0], "2")

    def test_a_block_that_ignores_its_time_limit_is_killed(self):
        old, worker_module.GRACE = worker_module.GRACE, 1
        s = WorkerSession(self.home, {}, timeout=1)
        try:
            started = time.monotonic()
            out = s.run("import signal, time\nsignal.signal(signal.SIGALRM, signal.SIG_IGN)\ntime.sleep(60)")[0]
            self.assertLess(time.monotonic() - started, 10)
            self.assertIn("didn't stop at the 1s time limit", out)
            self.assertEqual(s.run("2 + 2")[0], "4")
        finally:
            worker_module.GRACE = old
            s.close()

    def test_ctrl_c_stops_the_block_and_keeps_the_namespace(self):
        self.s.run("kept = 'yes'")

        def ctrl_c(*_):
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGALRM, ctrl_c)
        signal.setitimer(signal.ITIMER_REAL, 0.5)
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.s.run("import time\ntime.sleep(30)")
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        self.assertEqual(self.s.run("kept")[0], "'yes'")

    def test_transcript_and_inventory_live_in_the_worker(self):
        self.s.run("rows = [1, 2, 3]")
        self.s.archive([{"role": "user", "text": "hello"}])
        self.assertEqual(self.s.run("transcript[0]['text']")[0], "'hello'")
        inv = self.s.inventory()
        self.assertIn("- rows: list, 3 items = [1, 2, 3]", inv)
        self.assertNotIn("lookup", inv)

    def test_code_can_run_under_another_python(self):
        import subprocess
        import sys

        venv = self.home / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
        s = WorkerSession(self.home, timeout=5, python=str(venv / "bin" / "python"))
        try:
            prefix = s.run("import sys\nsys.prefix")[0]
            self.assertEqual(Path(eval(prefix)).resolve(), venv.resolve())
            self.assertEqual(s.run("import anthropic")[0].splitlines()[-1], "ModuleNotFoundError: No module named 'anthropic'")
            self.assertEqual(s.run("sh('echo ok')")[0], "ok")
        finally:
            s.close()

    def test_the_project_python_is_found(self):
        import subprocess
        import sys

        from waza.agent import project_python

        project = self.home / "proj"
        project.mkdir()
        self.assertIsNone(project_python(project))
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(project / ".venv")], check=True)
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": ""}):
            self.assertEqual(Path(project_python(project)).parent.parent, (project / ".venv").resolve())
            # Nothing found is run: code in the sandbox can write .venv, and this runs outside it.
            planted = self.home / "planted"
            (planted / ".venv" / "bin").mkdir(parents=True)
            marker = self.home / "ran"
            (planted / ".venv" / "bin" / "python").write_text(f"#!/bin/sh\ntouch {marker}\n")
            (planted / ".venv" / "bin" / "python").chmod(0o755)
            (planted / ".venv" / "pyvenv.cfg").write_text("version = 3.12.4\n")
            self.assertIsNotNone(project_python(planted))
            self.assertFalse(marker.exists())
            (planted / ".venv" / "pyvenv.cfg").write_text("version = 3.9.6\n")
            self.assertIsNone(project_python(planted))
            with mock.patch.dict(os.environ, {"VIRTUAL_ENV": str(project / ".venv")}), mock.patch("sys.prefix", str(project / ".venv")):
                self.assertIsNone(project_python(self.home / "nowhere"))  # waza's own environment doesn't count

    def test_the_namespace_moves_between_processes(self):
        local = Session(self.home, {})
        local.run("import json\ndef double(x):\n    return 2 * x\nclass Box:\n    pass\nn = 21\nf = lambda: 1")
        blob, lost = local.snapshot()
        self.assertEqual(lost, ["f"])
        self.assertEqual(self.s.restore(blob), [])
        self.assertEqual(self.s.run("double(n), json.dumps(1), Box.__name__")[0], "(42, '1', 'Box')")
        back = Session(self.home, {})
        blob, lost = self.s.snapshot()
        self.assertEqual(back.restore(blob), [])
        self.assertEqual(back.run("double(n)")[0], "42")


@unittest.skipUnless(backend(), "no OS sandbox on this system")
class SandboxTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(self.dir.name))
        self.project, self.home, self.fakehome = root / "project", root / "waza", root / "me"
        (self.project / ".git" / "hooks").mkdir(parents=True)
        (self.fakehome / ".ssh").mkdir(parents=True)
        (self.fakehome / ".ssh" / "id_test").write_text("secret")
        self.saved = os.getcwd(), os.environ.get("HOME")
        os.chdir(self.project)
        os.environ["HOME"] = str(self.fakehome)
        os.environ["WAZA_TEST_API_KEY"] = "sk-test"
        self.sessions = []

    def tearDown(self):
        for s in self.sessions:
            s.close()
        os.chdir(self.saved[0])
        os.environ["HOME"] = self.saved[1]
        os.environ.pop("WAZA_TEST_API_KEY", None)
        self.dir.cleanup()

    def session(self, network=False):
        s = WorkerSession(self.home, {"sh": sh}, timeout=30, policy=Policy.default(self.home, network=network))
        self.sessions.append(s)
        return s

    def test_writes_only_where_allowed(self):
        s = self.session()
        self.assertEqual(s.run("open('notes.txt', 'w').write('ok')")[0], "2")
        self.assertEqual(s.run("import tempfile\nopen(tempfile.mktemp(), 'w').write('ok')")[0], "2")
        # The account's real home directory: $HOME is a temporary directory during the tests, and the sandbox may write
        # to /tmp (macOS) or give the worker a private one (Linux).
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        if any(real_home.is_relative_to(Path(t).resolve()) for t in ("/tmp", "/private/tmp", tempfile.gettempdir())):
            self.skipTest(f"home directory {real_home} is under a temporary directory")
        if not os.access(real_home, os.W_OK):
            self.skipTest(f"home directory {real_home} is not writable")
        outside = real_home / f"waza-sandbox-test-{os.getpid()}.txt"
        try:
            out = s.run(f"open({str(outside)!r}, 'w').write('x')")[0]
            self.assertFalse(outside.exists())
        finally:
            outside.unlink(missing_ok=True)
        self.assertRegex(out, "Operation not permitted|Read-only file system")
        self.assertIn("[waza: the sandbox may have blocked this.", out)
        self.assertIn(str(self.project), out)
        s.run(f"open({str(self.fakehome / 'y.txt')!r}, 'w').write('x')")  # Linux gives the sandbox a private /tmp
        self.assertFalse((self.fakehome / "y.txt").exists())
        self.assertRegex(s.run("open('.git/hooks/pre-commit', 'w')")[0], "Operation not permitted|Read-only file system")

    def test_secrets_stay_out(self):
        s = self.session()
        self.assertIn("Error", s.run("open(__import__('os').path.expanduser('~/.ssh/id_test')).read()")[0])
        # A key saved with /key while the worker runs, after the sandbox was set up.
        from waza import keys

        keys.save("openai", "sk-saved-in-session")
        self.assertIn("Error", s.run("open(__import__('os').path.expanduser('~/.config/waza/keys.json')).read()")[0])
        self.assertEqual(s.run("import os\nos.environ.get('WAZA_TEST_API_KEY')")[0], "(no output)")
        self.assertIn("sk-test", os.environ["WAZA_TEST_API_KEY"])
        (self.fakehome / ".config" / "magpie").mkdir(parents=True)
        (self.fakehome / ".config" / "magpie" / "logins.json").write_text("secret")
        self.assertIn("Error", s.run("open(__import__('os').path.expanduser('~/.config/magpie/logins.json')).read()")[0])

    def test_credential_stores_stay_shut_in_a_writable_directory(self):
        # waza run in ~/.config: the directory is writable, the stores in it are not, even to move or replace.
        config = self.fakehome / ".config"
        (config / "waza").mkdir(parents=True)
        (config / "waza" / "keys.json").write_text('{"x": {"key": "sk-secret"}}')
        os.chdir(config)
        s = WorkerSession(self.home, {"sh": sh}, timeout=30, policy=Policy.default(self.home))
        self.sessions.append(s)
        out = s.run("import os\nos.rename('waza', 'taken')")[0]
        self.assertRegex(out, "Error|Operation not permitted|Device or resource busy")
        self.assertTrue((config / "waza" / "keys.json").exists())
        self.assertIn("Error", s.run("open('waza/.keys.planted', 'w').write('x')")[0])
        self.assertEqual(s.run("open('notes.txt', 'w').write('ok')")[0], "2")  # the rest of the directory is writable

    def test_network_only_when_allowed(self):
        server = socket.create_server(("127.0.0.1", 0))
        port = server.getsockname()[1]
        try:
            probe = f"import socket\nsocket.create_connection(('127.0.0.1', {port}), timeout=3).close()\n'connected'"
            self.assertNotIn("'connected'", self.session().run(probe)[0])
            self.assertEqual(self.session(network=True).run(probe)[0], "'connected'")
        finally:
            server.close()

    def test_an_agent_in_the_sandbox(self):
        a = Agent(
            Mock([code("open('a.txt', 'w').write('hi')"), "wrote it", code("sh('cat a.txt')"), "read it"]),
            home=self.home,
            learn=False,
            sandbox=True,
        )
        try:
            self.assertIn("Your code runs in a sandbox.", a.system)
            self.assertIn("It has no network access.", a.system)
            a.run("write")
            self.assertEqual((self.project / "a.txt").read_text(), "hi")
            a.session.run("kept = 7")
            lost = a.set_sandbox(Policy.default(self.home, network=True))
            self.assertEqual(lost, [])
            self.assertEqual(a.session.run("kept")[0], "7")
            a.run("read")
            _, asked = a.model.requests[-2]
            self.assertIn("[waza: the sandbox changed.", asked[-1]["content"])
            self.assertIn("It can use the network.", asked[-1]["content"])
            self.assertEqual(asked[-1]["content"].count("Output:\nhi"), 0)
            self.assertIn("Output:\nhi", a.model.requests[-1][1][-1]["content"])
        finally:
            a.close()

    def test_bwrap_args_remounts_credential_dirs_read_only(self):
        args = Policy.default(self.home).bwrap_args()
        ssh = str(self.fakehome / ".ssh")
        idx = args.index(ssh)
        self.assertEqual(args[idx - 1 : idx + 3], ["--tmpfs", ssh, "--remount-ro", ssh])


if __name__ == "__main__":
    unittest.main()
