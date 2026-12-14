import base64
import io
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, importers, models, skills
from waza.agent import is_preamble
from waza.cli import Ui, command, sandbox_cmd
from waza.models import Mock
from waza.rpc import LoopbackWsServer, RpcUi, _ws_recv, _ws_send
from waza.sandbox import Policy, backend


class SkillsTest(unittest.TestCase):
    def test_discover_and_activate_skill(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            proj = root / "proj"
            sk_dir = proj / ".waza" / "skills" / "pdf-audit"
            sk_dir.mkdir(parents=True)
            (sk_dir / "SKILL.md").write_text(
                "---\nname: pdf-audit\ndescription: Audit PDF tables cleanly\n---\n\nAlways inspect fonts first.\n",
                encoding="utf-8",
            )
            found = skills.discover(cwd=proj, home=root / "empty-home")
            self.assertEqual([s.name for s in found], ["pdf-audit"])
            self.assertEqual(found[0].scope, "project")
            self.assertEqual(found[0].description, "Audit PDF tables cleanly")
            self.assertIn("Always inspect fonts first.", found[0].body())

            a = Agent(Mock(["ok"]), tools={}, home=root / "home", learn=False)
            # Before any messages: skill goes into system prompt (cache-friendly Breakpoint #1)
            a.activate_skill(found[0])
            self.assertIn("Always inspect fonts first.", a.system)
            # After messages exist: activating appends without busting system prompt
            a.run("hi")
            old_sys = a.system
            a.deactivate_skill("pdf-audit")
            self.assertEqual(a.system, old_sys)
            self.assertIn("deactivated skill", a.messages[-1]["content"])
            a.close()


class ImportersTest(unittest.TestCase):
    def test_import_claude_and_codex_sessions(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            # 1) Claude Code JSONL
            cdir = home / ".claude" / "projects" / "demo"
            cdir.mkdir(parents=True)
            cfile = cdir / "sess-claude-1.jsonl"
            cfile.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "sessionId": "c1", "cwd": "/tmp/app", "message": {"role": "user", "content": "Fix login bug"}}),
                        json.dumps({"type": "assistant", "sessionId": "c1", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm"}]}}),
                        json.dumps({"type": "assistant", "sessionId": "c1", "message": {"role": "assistant", "content": [{"type": "text", "text": "Checked auth.py and fixed it."}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            # 2) Codex CLI JSONL (including developer message that must be skipped)
            xdir = home / ".codex" / "sessions" / "2026" / "12" / "09"
            xdir.mkdir(parents=True)
            xfile = xdir / "rollout-codex-1.jsonl"
            xfile.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "x1", "cwd": "/tmp/repo"}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "INTERNAL HARNESS"}]}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>\nOptimize SQL query"}]}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Added composite index."}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            found = importers.discover(home=home)
            self.assertEqual({s.source for s in found}, {"claude", "codex"})

            parsed_c = importers.parse_file(cfile)
            assert parsed_c is not None
            self.assertEqual(parsed_c["source"], "claude")
            self.assertEqual(len(parsed_c["messages"]), 2)
            self.assertEqual(parsed_c["messages"][1]["content"], "Checked auth.py and fixed it.")

            parsed_x = importers.parse_file(xfile)
            assert parsed_x is not None
            self.assertEqual(parsed_x["source"], "codex")
            self.assertEqual(len(parsed_x["messages"]), 2)
            self.assertEqual(parsed_x["messages"][0]["content"], "Optimize SQL query")
            self.assertNotIn("INTERNAL HARNESS", json.dumps(parsed_x))

            a = Agent(Mock(["continued"]), tools={}, home=home / "waza-home", learn=False)
            info = a.import_conversation(parsed_x)
            self.assertEqual(info["source"], "codex")
            self.assertEqual(len(a.messages), 2)
            a.close()


class SandboxCachingAndRpcTest(unittest.TestCase):
    def test_sandbox_cmd_accepts_net_shorthand_and_updates_system_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock(["ok"]), tools={}, home=home, learn=False)
            # Empty write policy must NOT generate an unfiltered `(deny file-write* )`
            sb = Policy(write=[], network=True).seatbelt(home)
            self.assertNotIn("(deny file-write* )", sb)
            self.assertIn("com.apple.nehelper", sb)
            if backend():
                sandbox_cmd(a, ui, "net")
                self.assertIsNotNone(a.policy)
                self.assertTrue(a.policy.network)
                self.assertIn("It can use the network.", a.system)
                sandbox_cmd(a, ui, "off")
                self.assertIsNone(a.policy)
                self.assertNotIn("It has no network access.", a.system)
            a.close()

    def test_preamble_does_not_false_positive_on_chinese_answers(self):
        self.assertFalse(is_preamble("接下来你可以运行 pytest 验证。"))
        self.assertFalse(is_preamble("我先总结一下：一共修改了 3 个文件。"))
        self.assertFalse(is_preamble("让我解释一下原因：缓存命中率低是因为前缀变了。"))
        self.assertTrue(is_preamble("我先核对会议城市与官方议程，再按标准筛第一版。"))

    def test_anthropic_breakpoints_and_openai_predict_retry(self):
        # 1) Anthropic breakpoints helper attaches cache_control on penultimate turn non-destructively
        cc = models._anthropic_cache_control(allow_ttl=False)
        msgs = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ]
        marked = models._with_anthropic_breakpoints(msgs, cc)
        self.assertIsInstance(msgs[1]["content"], str)  # original untouched
        self.assertEqual(marked[1]["content"][0]["cache_control"], {"type": "ephemeral"})

        # 2) OpenAI predict_next retries with larger cap when reasoning model exhausts max_tokens (finish_reason=length)
        calls = []

        class FakeOpenAI(models.OpenAI):
            def __init__(self):
                self.model = "gpt-5"
                self.levels = ["low", "high"]
                self.effort = "high"
                self.headers = {"X-Magpie-Session": "abc"}
                self._max_completion_tokens = False
                self.openai = SimpleNamespace(BadRequestError=ValueError)

                def create(**kw):
                    calls.append(kw)
                    if len(calls) == 1:
                        return SimpleNamespace(
                            choices=[SimpleNamespace(message=SimpleNamespace(content=""), finish_reason="length")]
                        )
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="继续整理成表格"), finish_reason="stop")]
                    )

                comp = SimpleNamespace(create=create)
                cli = SimpleNamespace(chat=SimpleNamespace(completions=comp))
                self.client = SimpleNamespace(with_options=lambda **kw: cli)

        pred = models.predict_next(FakeOpenAI(), "帮我调研", "这是调研总结")
        self.assertEqual(pred, "继续整理成表格")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("X-Magpie-Session", calls[0].get("extra_headers", {}))

    def test_loopback_ws_server_and_rpc_ui_roundtrip(self):
        srv = LoopbackWsServer()
        ui = RpcUi(srv)
        srv.start(ui.handle_client_message)
        done = threading.Event()
        errors = []

        def client_flow():
            try:
                s = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
                try:
                    key = base64.b64encode(os.urandom(16)).decode()
                    req = (
                        f"GET /?token={srv.token} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{srv.port}\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n"
                    )
                    s.sendall(req.encode())
                    resp = bytearray()
                    while not resp.endswith(b"\r\n\r\n"):
                        ch = s.recv(1)
                        if not ch:
                            break
                        resp.extend(ch)
                    assert b"101 Switching Protocols" in resp
                    # Receive say message, then send submit
                    msg = json.loads(_ws_recv(s))
                    assert msg["type"] == "say" and msg["text"] == "hello nsh"
                    _ws_send(s, json.dumps({"type": "submit", "text": "ping"}))
                    done.wait(timeout=5)
                finally:
                    s.close()
            except Exception as e:
                errors.append(e)

        t = threading.Thread(target=client_flow, daemon=True)
        t.start()
        self.assertTrue(srv.wait_connected(timeout=5))
        ui.say("hello nsh")
        self.assertEqual(ui.read(), "ping")
        done.set()
        t.join(timeout=5)
        srv.close()
        self.assertEqual(errors, [])

    def test_command_routes_skills_and_import(self):
        with tempfile.TemporaryDirectory() as d:
            out = io.StringIO()
            ui = Ui(out)
            a = Agent(Mock(["ok"]), tools={}, home=Path(d), learn=False)
            self.assertTrue(command(a, ui, "/SKILLS list"))
            self.assertTrue(command(a, ui, "/SANDBOX"))
            a.close()

    def test_rpc_wait_connected_unblocks_on_close(self):
        import time

        srv = LoopbackWsServer()
        srv.start(lambda _: None)
        t0 = time.monotonic()
        threading.Timer(0.05, srv.close).start()
        self.assertFalse(srv.wait_connected(timeout=5.0))
        self.assertLess(time.monotonic() - t0, 1.0)

    def test_rpc_history_roundtrip_and_skips_connect_secrets(self):
        from waza.rpc import _append_history, _load_history

        with tempfile.TemporaryDirectory() as d:
            hp = Path(d) / "history"
            _append_history(hp, "list python files")
            _append_history(hp, "/connect openai sk-secret-1234567890")
            _append_history(hp, "explain @src/waza/cli.py")
            _append_history(hp, "explain @src/waza/cli.py")
            loaded = _load_history(hp)
            self.assertEqual(loaded, ["list python files", "explain @src/waza/cli.py"])

    def test_default_tui_uses_nsh_and_falls_back_cleanly(self):
        import subprocess
        import sys
        from unittest import mock

        from waza import cli, nsh_host

        # Importing waza.rpc in a fresh interpreter must NOT pull in waza.tui / prompt_toolkit.
        chk = subprocess.run(
            [sys.executable, "-c", "import sys, waza.rpc; assert 'waza.tui' not in sys.modules"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

        with tempfile.TemporaryDirectory() as d:
            seen: dict[str, object] = {}

            def fake_run_nsh(agent, ui, home=None, auto_download=True, on_start=None):
                seen["auto_download"] = auto_download
                seen["ui_type"] = type(ui).__name__
                seen["home"] = home
                return 0

            with (
                mock.patch.object(sys.stdin, "isatty", return_value=True),
                mock.patch.object(sys.stdout, "isatty", return_value=True),
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(nsh_host, "run_nsh_tui", side_effect=fake_run_nsh),
            ):
                os.environ.pop("WAZA_TUI", None)
                os.environ.pop("WAZA_NSH_NO_DOWNLOAD", None)
                rc = cli.main(["--home", d, "--no-sandbox"])
            self.assertEqual(rc, 0)
            self.assertTrue(seen["auto_download"])
            # Lightweight Ui was used before nsh launch (did not eagerly instantiate prompt_toolkit Tui).
            self.assertEqual(seen["ui_type"], "Ui")


if __name__ == "__main__":
    unittest.main()
