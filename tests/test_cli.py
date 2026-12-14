import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza.sandbox import backend


class CliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def waza(self, *args, replies=None, stdin=""):
        env = dict(os.environ, WAZA_HOME=str(self.home))
        if replies is not None:
            script = self.home / "script.jsonl"
            script.write_text("".join(json.dumps(r) + "\n" for r in replies))
            args = (*args, "-m", f"mock/{script}")
        return subprocess.run(
            [sys.executable, "-m", "waza", *args], input=stdin, capture_output=True, text=True, env=env, timeout=60
        )

    def test_one_shot_prints_only_the_answer_on_stdout(self):
        p = self.waza("-p", "what is 6 * 7?", replies=["```python\nprint(6 * 7)\n```", "42", "done"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "42\n")
        self.assertIn("print(6 * 7)", p.stderr)

    def test_submitted_values_print_as_json(self):
        p = self.waza("-p", "x", replies=["```python\nsubmit({'a': [1, 2]})\n```"])
        self.assertEqual(json.loads(p.stdout), {"a": [1, 2]})

    def test_tools_commands(self):
        make = '```python\ndef inc(x):\n    """x plus one."""\n    return x + 1\nmake_tool(inc, \'assert inc(1) == 2\')\n```'
        self.waza("-p", "make inc", replies=[make, "made"])

        listing = self.waza("tools").stdout
        self.assertIn("1 tools in", listing)
        self.assertIn("inc(x)", listing)
        self.assertIn("x plus one.", listing)

        self.assertIn("def test_inc():", self.waza("tools", "show", "inc").stdout)
        test = self.waza("tools", "test")
        self.assertEqual(test.returncode, 0)
        self.assertIn("ok   inc", test.stdout)

        (self.home / "tools" / "inc.py").write_text("def inc(x):\n    return x\n\n\ndef test_inc():\n    assert inc(1) == 2\n")
        test = self.waza("tools", "test")
        self.assertEqual(test.returncode, 1)
        self.assertIn("FAIL inc", test.stdout)

        self.assertEqual(self.waza("tools", "rm", "inc").returncode, 0)
        self.assertIn("0 tools in", self.waza("tools").stdout)

    def test_chat_reads_tasks_until_eof(self):
        p = self.waza(replies=["first answer", "second answer"], stdin="hello\n/tools\nagain\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("first answer", p.stdout)
        self.assertIn("no tools made yet", p.stdout)
        self.assertIn("second answer", p.stdout)

    def test_slash_commands_in_line_mode(self):
        stdin = "hello\n/compact\n/usage\n/permission auto\n/help\n/clear\n/nope\n"
        p = self.waza(replies=["hi", "NOTE: said hello."], stdin=stdin)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("compacted the conversation", p.stdout)
        self.assertIn("compacted 1× this session", p.stdout)
        self.assertIn("code runs without asking: input is not a terminal", p.stdout)
        self.assertIn("/permission [ask|auto|bypass]  ask before code", p.stdout)
        self.assertIn("earlier turns are in `transcript`", p.stdout)
        self.assertIn("unknown command /nope", p.stdout)

    def test_json_mode_prints_events_and_a_result(self):
        p = self.waza("-p", "x", "--json", replies=["```python\nprint(6 * 7)\n```", "42", "done"])
        self.assertEqual(p.returncode, 0, p.stderr)
        records = [json.loads(line) for line in p.stdout.splitlines()]
        kinds = [r["event"] for r in records]
        self.assertIn("action", kinds)
        self.assertEqual(records[kinds.index("output")]["data"], "42")
        self.assertEqual(records[-1]["event"], "result")
        self.assertEqual((records[-1]["answer"], records[-1]["completed"], records[-1]["actions"]), ("42", True, 1))

    def own_home(self):
        """A home directory of its own for the key and config files, with no provider variables in waza's environment."""
        me = self.home / "me"
        me.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "OPENAI_", "WAZA_", "XDG_", "MAGPIE_"))}
        env = dict(env, HOME=str(me), WAZA_HOME=str(self.home))

        def waza(*args, stdin=""):
            return subprocess.run(
                [sys.executable, "-m", "waza", *args], input=stdin, capture_output=True, text=True, env=env, timeout=60
            )

        return me, waza

    def test_connect_and_disconnect(self):
        me, waza = self.own_home()
        listed = waza("connect").stderr
        self.assertIn("no provider connected yet", listed)
        self.assertIn("can connect: anthropic, openai, deepseek, openrouter", listed)
        self.assertNotIn("magpie", listed)  # nothing about magpie for those without it

        saved = waza("connect", "deepseek", stdin="sk-own-0123456789abcdef\n")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertNotIn("sk-own-0123456789abcdef", saved.stderr)
        self.assertIn("connected deepseek: key sk-…ef, endpoint https://api.deepseek.com", saved.stderr)
        stored = json.loads((me / ".config" / "waza" / "keys.json").read_text())
        self.assertEqual(stored["deepseek"], {"key": "sk-own-0123456789abcdef", "base_url": None})

        own = waza("connect", "myllm", "http://127.0.0.1:9/v1", stdin="\n")  # a server of your own may take no key
        self.assertEqual(own.returncode, 0, own.stderr)
        self.assertIn("myllm: no key, endpoint http://127.0.0.1:9/v1", waza("connect").stderr)

        # The key itself is never an argument, where it would stay in shell history.
        self.assertEqual(waza("connect", "deepseek", "sk-pasted-0123456789").returncode, 2)
        self.assertEqual(waza("connect", "Not A Name").returncode, 2)
        self.assertEqual(waza("connect", "anthropic", stdin="\n").returncode, 1)  # Enter cancels
        self.assertIn("forgot myllm", waza("disconnect", "myllm").stderr)

        script = self.home / "script.jsonl"
        script.write_text('"hi"\n')
        p = waza("-m", f"mock/{script}", stdin="/connect\n/disconnect deepseek\n/connect deepseek sk-x\n/model deepseek/x\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("deepseek: key sk-…ef, endpoint https://api.deepseek.com", p.stdout)
        self.assertIn("forgot deepseek", p.stdout)
        self.assertIn("usage: /connect deepseek [URL]", p.stdout)
        self.assertIn("deepseek isn't connected; /connect deepseek adds it", p.stdout)

    def test_with_nothing_connected_there_is_no_model(self):
        me, waza = self.own_home()
        headless = waza("-p", "hi")
        self.assertEqual(headless.returncode, 1)
        self.assertIn("waza: No model provider yet. waza connect adds one, -m picks its model.", headless.stderr)

        stdin = "hello\n/goal be done\n/model\n/connect myllm http://127.0.0.1:9/v1\n\nhello\n/model myllm/m1\n"
        p = waza(stdin=stdin)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("claude", p.stdout)  # no default model to stand in
        self.assertIn("No model provider yet. /connect adds one, /model picks its model.", p.stdout)
        self.assertEqual(p.stdout.count("nothing connected yet · /connect"), 2)  # the task and the goal
        self.assertIn("connected myllm: no key, endpoint http://127.0.0.1:9/v1", p.stdout)
        self.assertIn("no model yet · /model", p.stdout)
        self.assertIn("now using myllm/m1", p.stdout)

        # Something connected but no model named: /model picks one of its.
        (me / ".config" / "waza" / "config.json").unlink()  # /model above named one for the next start
        self.assertIn("No model yet. /model picks one of myllm's.", waza(stdin="").stdout)

        # A model named for a provider that isn't connected: say which, and connecting it makes it ready.
        p = waza("-m", "deepseek/deepseek-chat", stdin="hi\n/connect deepseek\nsk-ds-0123456789abcdef\n")
        self.assertIn("deepseek isn't connected. /connect deepseek adds it, or /model picks a model of myllm.", p.stdout)
        self.assertIn("deepseek isn't connected · /connect deepseek or /model", p.stdout)
        self.assertIn("deepseek/deepseek-chat is ready", p.stdout)

    def test_model_switches_and_sets_the_effort(self):
        me, waza = self.own_home()
        waza("connect", "myllm", "http://127.0.0.1:9/v1", stdin="\n")
        script = self.home / "script.jsonl"
        script.write_text('"hi"\n')
        stdin = "/model high\n/model myllm/m1 high\n/model low\n/model\n/model myllm/m1 loud\n"
        p = waza("-m", f"mock/{script}", stdin=stdin)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("mock takes no reasoning effort", p.stdout)
        self.assertIn("now using myllm/m1 · effort high; the conversation starts over", p.stdout)
        self.assertIn("effort low from the next request", p.stdout)
        self.assertIn("myllm/m1 · effort low", p.stdout)
        self.assertIn("myllm: no list; /model myllm/<model>", p.stdout)  # nothing listens there
        self.assertIn("usage: /model [provider/model] [effort]", p.stdout)
        # The next waza starts the same way.
        self.assertEqual(json.loads((me / ".config" / "waza" / "config.json").read_text()), {"model": "myllm/m1", "effort": "low"})

    @unittest.skipUnless(sys.platform == "darwin" and backend() == "seatbelt", "the macOS sandbox")
    def test_sandboxed_code_cant_read_keys_from_waza_s_starting_environment(self):
        # On macOS, sandboxed code can read the environment a process of the user started with (sysctl
        # KERN_PROCARGS2). waza starts itself again without its keys there, so its parent shows none.
        probe = (
            "import ctypes, os\nlibc = ctypes.CDLL(None)\nmib = (ctypes.c_int * 3)(1, 49, os.getppid())\n"
            "size = ctypes.c_size_t(1 << 20)\nbuf = ctypes.create_string_buffer(size.value)\n"
            "libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)\n"
            "print('KEY SEEN' if b'WAZA_PROBE_API_KEY=' in buf.raw[: size.value] else 'KEY HIDDEN')"
        )
        script = self.home / "probe.jsonl"
        script.write_text(json.dumps(f"```python\n{probe}\n```") + "\n" + json.dumps("done") + "\n")
        env = dict(os.environ, WAZA_HOME=str(self.home), WAZA_PROBE_API_KEY="sk-probe-0123456789")
        p = subprocess.run(
            [sys.executable, "-m", "waza", "-m", f"mock/{script}", "-p", "go", "--no-learn"],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
            cwd=self.home,
        )
        self.assertIn("KEY HIDDEN", p.stderr, p.stderr)

    def test_unknown_command(self):
        self.assertEqual(self.waza("frobnicate").returncode, 2)

    def test_bypass_flag_runs_without_sandbox_or_prompts(self):
        p = self.waza("--bypass", "-p", "check", replies=["```python\nprint(2 + 3)\n```", "5", "done"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "5\n")
        self.assertIn("5", p.stderr)

    def test_load_log_handles_incremental_append_truncation_and_torn_lines(self):
        from waza.cli import load_log

        logp = self.home / "log.jsonl"
        logp.write_text('{"task":"a","in":10}\n{"task":"b","in":20}\n')
        self.assertEqual([r["task"] for r in load_log(self.home)], ["a", "b"])
        # Incremental append
        with open(logp, "a") as f:
            f.write('{"task":"c","in":30}\nnot-json\n{"task":"d","in":40}\n')
        self.assertEqual([r["task"] for r in load_log(self.home)], ["a", "b", "c", "d"])
        # Truncation / rewrite
        logp.write_text('{"task":"fresh","in":1}\n')
        self.assertEqual([r["task"] for r in load_log(self.home)], ["fresh"])
        # Partial line without trailing newline followed by completion
        logp.write_text('{"task":"part')
        self.assertEqual(load_log(self.home), [])
        with open(logp, "a") as f:
            f.write('ial","in":2}\n')
        self.assertEqual([r["task"] for r in load_log(self.home)], ["partial"])

    def test_outline_handles_escaped_docstrings_and_comments(self):
        from waza.cli import outline

        f = self.home / "esc.py"
        f.write_text('def esc(x):\n    """Quote \\"hi\\" here."""\n    return x\n')
        self.assertEqual(outline(f, "esc"), ("esc(x)", 'Quote "hi" here.'))
        c = self.home / "cmt.py"
        c.write_text('def cmt(x):\n    # comment before docstring\n    """Actual doc."""\n    return x\n')
        self.assertEqual(outline(c, "cmt"), ("cmt(x)", "Actual doc."))

    def test_permission_apply_rolls_back_on_sandbox_failure(self):
        from types import SimpleNamespace

        from waza.cli import Ui, permission_apply

        buf = self.home / "out.txt"
        with open(buf, "w") as stream:
            ui = Ui(stream)
            ui.permission = "auto"

            def boom(_policy):
                raise RuntimeError("sandbox boom")

            agent = SimpleNamespace(confirm=ui.confirm, policy=object(), set_sandbox=boom)
            self.assertFalse(permission_apply(agent, ui, "bypass"))
            self.assertEqual(ui.permission, "auto")


if __name__ == "__main__":
    unittest.main()
