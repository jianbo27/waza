import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, cloud_sandbox, keys, models, rpc, sandbox
from waza.agent import Agent


class _StatefulMockDriver:
    """In-memory stateful Python driver that executes the real _REMOTE_BOOTSTRAP & __waza_exec."""

    def __init__(self, name="e2b", sandbox_id="sbx-mock-001"):
        self.name = name
        self.sandbox_id = sandbox_id
        self.remote_workdir = "/home/user"
        self.ns: dict = {}
        self.files: dict[str, bytes] = {}
        self.closed = False

    def exec_python(self, code: str, timeout: int = 600):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                exec(compile(code, "<mock-cloud>", "exec"), self.ns)
            return buf.getvalue(), ""
        except Exception as e:
            return buf.getvalue(), f"{type(e).__name__}: {e}"

    def upload_bytes(self, remote_path: str, data: bytes):
        self.files[remote_path] = bytes(data)

    def download_bytes(self, remote_path: str) -> bytes:
        if remote_path not in self.files:
            raise FileNotFoundError(remote_path)
        return self.files[remote_path]

    def close(self):
        self.closed = True


class CloudSandboxTest(unittest.TestCase):
    def test_policy_cloud_helpers(self):
        p = sandbox.Policy.cloud("e2b", template="python-ml")
        self.assertTrue(p.is_remote)
        self.assertEqual(p.provider, "e2b")
        self.assertEqual(p.label(), "e2b (python-ml)")
        self.assertEqual(p.flags(), ["--sandbox", "e2b", "--sandbox-template", "python-ml"])
        self.assertIn("E2B cloud sandbox", p.describe())

        d = sandbox.Policy.cloud("daytona")
        self.assertTrue(d.is_remote)
        self.assertEqual(d.label(), "daytona")
        self.assertEqual(d.flags(), ["--sandbox", "daytona"])
        self.assertIn("Daytona cloud sandbox", d.describe())

        with self.assertRaises(ValueError):
            sandbox.Policy.cloud("unknown")

    def test_cloud_session_stateful_repl_submit_make_tool_snapshot_and_sync(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / ".waza"
            work = Path(td) / "proj"
            work.mkdir()
            (work / "app.py").write_text("print('hi')\n", encoding="utf-8")
            (work / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (work / "cert.pem").write_text("PRIVATE\n", encoding="utf-8")
            (work / ".git").mkdir()
            (work / ".git" / "config").write_text("[core]\n", encoding="utf-8")

            drv = _StatefulMockDriver("e2b", "e2b-live-99")
            pol = sandbox.Policy.cloud("e2b")
            made_events = []
            sess = cloud_sandbox.CloudSession(home=home, policy=pol, driver=drv)
            sess.on_make = made_events.append

            # 1. Persistent state across run() calls
            out1, done1, val1 = sess.run("x = 40\ny = 2")
            self.assertEqual((out1, done1, val1), ("", False, None))
            out2, done2, val2 = sess.run("x + y")
            self.assertEqual(out2.strip(), "42")
            self.assertFalse(done2)
            self.assertIsNone(val2)

            # 2. submit() returns structured value
            out3, done3, val3 = sess.run("print('done')\nsubmit({'ans': x + y})")
            self.assertIn("done", out3)
            self.assertTrue(done3)
            self.assertEqual(val3, {"ans": 42})

            # 3. inventory() reflects live cloud variables
            inv = sess.inventory()
            self.assertIn("x: int = 40", inv)

            # 4. make_tool verifies in isolated namespace and persists to local ~/.waza/tools
            out4, done4, _ = sess.run(
                "def double(n):\n    return n * 2\n"
                "def test_double():\n    assert double(5) == 10\n"
                "print(make_tool(double, test_double))\n"
            )
            self.assertFalse(done4)
            self.assertIn("kept double as a tool", out4)
            self.assertEqual(made_events, ["double"])
            self.assertTrue((home / "tools" / "double.py").is_file())
            self.assertEqual(sess.new, ["double"])
            used, retired = sess.end_task()
            self.assertEqual(retired, [])

            # 5. snapshot() + restore() transfers namespace as base64 str (matching Session/WorkerSession)
            blob, lost = sess.snapshot()
            self.assertIsInstance(blob, str)
            self.assertTrue(blob)
            self.assertEqual(lost, [])

            # check_all() returns list[(name, error_or_None)] and call_tool() returns (output, failed)
            checked = sess.check_all()
            self.assertEqual(checked, [("double", None)])
            tool_out, tool_failed = sess.call_tool("double", {"n": 21})
            self.assertFalse(tool_failed)
            self.assertEqual(tool_out.strip(), "42")
            unk_out, unk_failed = sess.call_tool("no_such_tool", {})
            self.assertTrue(unk_failed)
            self.assertIn("unknown tool", unk_out)

            # submit() handles nested non-JSON values (set/Path) cleanly via repr fallback
            _, sub_ok, sub_val = sess.run("submit({'items': {1, 2}})")
            self.assertTrue(sub_ok)
            self.assertIn("items", str(sub_val))

            drv2 = _StatefulMockDriver("daytona", "dt-live-2")
            sess2 = cloud_sandbox.CloudSession(home=home, policy=sandbox.Policy.cloud("daytona"), driver=drv2)
            self.assertEqual(sess2.restore(blob), [])
            out5, _, _ = sess2.run("double(x)")
            self.assertEqual(out5.strip(), "80")

            # 6. sync_to_sandbox skips secrets, symlinks, and .git; sync_from_sandbox blocks path traversal
            secret_outside = Path(td) / "host_secret.txt"
            secret_outside.write_text("TOP_SECRET\n", encoding="utf-8")
            (work / "leak_link.txt").symlink_to(secret_outside)
            n_up, skipped = sess.sync_to_sandbox(work)
            self.assertEqual(n_up, 1)
            self.assertIn("/home/user/app.py", drv.files)
            self.assertNotIn("/home/user/leak_link.txt", drv.files)
            self.assertTrue(any("leak_link.txt" in s and "symlink" in s for s in skipped))
            self.assertTrue(any(".env" in s for s in skipped))
            self.assertTrue(any("cert.pem" in s for s in skipped))
            self.assertNotIn("/home/user/.git/config", drv.files)

            drv.files["/home/user/report.txt"] = b"cloud output"
            old_cwd = Path.cwd()
            try:
                os.chdir(work)
                saved = sess.sync_from_sandbox("/home/user/report.txt")
                self.assertEqual(saved.read_text(encoding="utf-8"), "cloud output")
                with self.assertRaises(ValueError):
                    sess.sync_from_sandbox("/home/user/report.txt", str(Path(td) / "escape.txt"))
            finally:
                os.chdir(old_cwd)

            sess.close()
            sess2.close()
            self.assertTrue(drv.closed)
            self.assertTrue(drv2.closed)

    def test_e2b_and_daytona_drivers_with_fake_sdks(self):
        # Fake e2b_code_interpreter SDK
        e2b_calls = []

        class _FakeE2BSandbox:
            def __init__(self, **kw):
                e2b_calls.append(("create", kw))
                self.sandbox_id = "e2b-test-id"
                self._files = {}
                self.files = SimpleNamespace(
                    write=lambda p, d: self._files.__setitem__(p, d),
                    read=lambda p, format="bytes": self._files[p],
                )

            @classmethod
            def create(cls, **kw):
                return cls(**kw)

            def run_code(self, code, timeout=600):
                e2b_calls.append(("run_code", code))
                return SimpleNamespace(logs=SimpleNamespace(stdout=["hello-e2b\n"], stderr=[]), error=None)

            def kill(self):
                e2b_calls.append(("kill",))

        fake_e2b_mod = types.ModuleType("e2b_code_interpreter")
        fake_e2b_mod.Sandbox = _FakeE2BSandbox  # type: ignore[attr-defined]

        # Fake Daytona v2 SDK (with v0 namespace + code_interpreter + fs)
        dt_calls = []

        class _FakeDaytonaSandbox:
            def __init__(self):
                self.id = "dt-test-id"
                self._files = {}
                self.code_interpreter = SimpleNamespace(
                    create_context=lambda: "ctx-1",
                    run_code=lambda code, context=None, timeout=600: SimpleNamespace(stdout="hello-daytona\n", stderr="", error=None),
                )
                self.fs = SimpleNamespace(
                    upload_file=lambda data, path: self._files.__setitem__(path, data),
                    download_file=lambda path: self._files[path],
                )

        class _FakeDaytonaConfig:
            def __init__(self, api_key=None, api_url=None, target=None):
                dt_calls.append(("config", api_key, api_url, target))

        class _FakeDaytona:
            def __init__(self, config=None):
                self.v0 = SimpleNamespace(
                    create=lambda: _FakeDaytonaSandbox(),
                    delete=lambda sbx: dt_calls.append(("delete", sbx.id)),
                )

        fake_dt_mod = types.ModuleType("daytona")
        fake_dt_mod.Daytona = _FakeDaytona  # type: ignore[attr-defined]
        fake_dt_mod.DaytonaConfig = _FakeDaytonaConfig  # type: ignore[attr-defined]

        with (
            mock.patch.dict(sys.modules, {"e2b_code_interpreter": fake_e2b_mod, "daytona": fake_dt_mod}),
            mock.patch.dict(os.environ, {"E2B_API_KEY": "e2b_test_secret", "DAYTONA_API_KEY": "dt_test_secret", "DAYTONA_API_URL": "https://dt.local/api"}, clear=False),
        ):
            e2b_drv = cloud_sandbox._E2BDriver(sandbox.Policy.cloud("e2b", template="base"), timeout=300)
            self.assertEqual(e2b_drv.sandbox_id, "e2b-test-id")
            out, err = e2b_drv.exec_python("print(1)")
            self.assertEqual((out, err), ("hello-e2b\n", ""))
            e2b_drv.upload_bytes("/home/user/a.txt", b"abc")
            self.assertEqual(e2b_drv.download_bytes("/home/user/a.txt"), b"abc")
            e2b_drv.close()
            self.assertIn(("kill",), e2b_calls)

            dt_drv = cloud_sandbox._DaytonaDriver(sandbox.Policy.cloud("daytona"), timeout=300)
            self.assertEqual(dt_drv.sandbox_id, "dt-test-id")
            out2, err2 = dt_drv.exec_python("print(2)")
            self.assertEqual((out2, err2), ("hello-daytona\n", ""))
            dt_drv.upload_bytes("/home/daytona/b.txt", b"xyz")
            self.assertEqual(dt_drv.download_bytes("/home/daytona/b.txt"), b"xyz")
            dt_drv.close()
            self.assertIn(("delete", "dt-test-id"), dt_calls)

    def test_sandbox_services_do_not_pollute_llm_connected_providers(self):
        with tempfile.TemporaryDirectory() as td:
            keys_file = Path(td) / "keys.json"
            with mock.patch.object(keys, "path", return_value=keys_file):
                keys._LOAD_CACHE = None
                keys.save("e2b", "e2b_saved_key")
                keys.save("daytona", "dt_saved_key", "https://self.daytona.local/api")
                self.assertNotIn("e2b", keys.connected())
                self.assertNotIn("daytona", keys.connected())
                c_e2b, src_e2b = keys.credentials("e2b")
                self.assertEqual(c_e2b["api_key"], "e2b_saved_key")
                self.assertEqual(src_e2b, "saved")
                c_dt, _ = keys.credentials("daytona")
                self.assertEqual(c_dt["base_url"], "https://self.daytona.local/api")
                keys._LOAD_CACHE = None

    def test_agent_and_rpc_status_with_cloud_sandbox(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / ".waza"
            pol = sandbox.Policy.cloud("e2b", template="py312")
            drv = _StatefulMockDriver("e2b", "e2b-agent-123")
            orig_cls = cloud_sandbox.CloudSession
            with mock.patch.object(
                cloud_sandbox,
                "CloudSession",
                side_effect=lambda h, t, to, p, defer_start=False: orig_cls(h, t, to, p, defer_start=defer_start, driver=drv),
            ):
                agent = Agent(
                    model=models.Mock(["```python\nprint(6 * 7)\n```", "The answer is 42."]),
                    home=home,
                    sandbox=pol,
                    learn=False,
                )
                try:
                    res = agent.run("what is 6*7?")
                    self.assertEqual(res.answer, "The answer is 42.")
                    self.assertEqual(res.actions, 1)
                    srv = SimpleNamespace(send=lambda m: True)
                    ui = rpc.RpcUi(srv)
                    ui.attach(agent)
                    st = ui._status_payload()
                    self.assertTrue(st["sandboxed"])
                    self.assertEqual(st["sandbox"], "e2b (py312)")
                    self.assertIn("E2B cloud sandbox", st["sandboxDesc"])
                    self.assertIn("e2b-agent-12", st["sandboxDesc"])
                    self.assertIn("E2B cloud sandbox", cli.sandbox_status(agent))
                finally:
                    agent.close()


if __name__ == "__main__":
    unittest.main()
