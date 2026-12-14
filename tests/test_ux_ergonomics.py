import queue
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, models, rpc, sandbox, sessions
from waza.agent import Agent


class _FakeUi:
    def __init__(self):
        self.events = []
        self.permission = "auto"
        self.always = True
        self.interactive = True

    def say(self, text, color=None):
        self.events.append(("say", str(text)))

    def dim(self, text):
        self.events.append(("dim", str(text)))

    def warn(self, text):
        self.events.append(("warn", str(text)))

    def footer(self, text):
        self.events.append(("footer", str(text)))

    def event(self, kind, data):
        self.events.append((kind, data))


class _FakeServer:
    def __init__(self):
        self.sent = []

    def send(self, obj):
        self.sent.append(obj)
        return True


class _CountingModel(models.Mock):
    def __init__(self, responses):
        super().__init__(responses)
        self.prompts = []

    def __call__(self, system, messages):
        for m in reversed(messages):
            if m.get("role") == "user":
                self.prompts.append(m.get("content", ""))
                break
        return super().__call__(system, messages)


class _FlakyModel(models.Mock):
    def __init__(self):
        super().__init__(["ok after retry"])
        self.calls = 0

    def __call__(self, system, messages):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("transient 502")
        return super().__call__(system, messages)


class UxErgonomicsTest(unittest.TestCase):
    def test_retry_rolls_back_turn_and_supports_nudge(self):
        with tempfile.TemporaryDirectory() as td:
            model = _CountingModel(["first draft", "concise draft"])
            ui = _FakeUi()
            agent = Agent(model=model, home=Path(td), sandbox=None, on_event=ui.event)
            try:
                cli.run_task(agent, ui, "explain caching")
                self.assertEqual(len(agent.messages), 2)
                self.assertEqual(model.prompts[-1], "explain caching")

                cli.command(agent, ui, "/retry keep it under 2 lines")
                # Old turn rolled back so messages still has only 2 entries (no duplicate bloat).
                self.assertEqual(len(agent.messages), 2)
                self.assertIn("explain caching", model.prompts[-1])
                self.assertIn("keep it under 2 lines", model.prompts[-1])
            finally:
                agent.close()

    def test_retry_after_error_reruns_same_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            model = _FlakyModel()
            ui = _FakeUi()
            agent = Agent(model=model, home=Path(td), sandbox=None, on_event=ui.event)
            try:
                cli.run_task(agent, ui, "check latency")
                self.assertTrue(any(k == "warn" and "transient 502" in v for k, v in ui.events))

                cli.command(agent, ui, "/retry")
                self.assertEqual(model.calls, 2)
                self.assertTrue(any(k == "answer" and v == "ok after retry" for k, v in ui.events))
            finally:
                agent.close()

    def test_unknown_command_suggests_close_match(self):
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=models.Mock(["ok"]), home=Path(td), sandbox=None)
            try:
                ui = _FakeUi()
                cli.command(agent, ui, "/modle")
                warns = [v for k, v in ui.events if k == "warn"]
                self.assertTrue(warns and "did you mean" in warns[0] and "/model" in warns[0], warns)
            finally:
                agent.close()

    def test_sandbox_net_block_detection_and_rpc_hint_once(self):
        self.assertTrue(cli.looks_like_sandbox_net_block("URLError: <urlopen error [Errno 1] Operation not permitted>"))
        self.assertTrue(cli.looks_like_sandbox_net_block("socket.gaierror: [Errno 8] nodename nor servname provided"))
        self.assertTrue(cli.looks_like_sandbox_net_block("curl: (6) Could not resolve host: example.com"))
        # Plain file write permission error must NOT trigger a network hint.
        self.assertFalse(cli.looks_like_sandbox_net_block("PermissionError: [Errno 1] Operation not permitted: '/etc/hosts'"))

        srv = _FakeServer()
        ui = rpc.RpcUi(srv)
        ui.agent = SimpleNamespace(policy=sandbox.Policy(network=False))
        ui.set_busy(True)
        ui.event("output", "URLError: <urlopen error [Errno 1] Operation not permitted>")
        ui.event("output", "socket.gaierror: Temporary failure in name resolution")
        hints = [m for m in srv.sent if m.get("type") == "sandbox_net_hint"]
        self.assertEqual(len(hints), 1)

        # When network is already enabled, never emit a network-blocked hint.
        srv.sent.clear()
        ui.agent = SimpleNamespace(policy=sandbox.Policy(network=True))
        ui.set_busy(True)
        ui.event("output", "URLError: <urlopen error [Errno 1] Operation not permitted>")
        self.assertEqual([m for m in srv.sent if m.get("type") == "sandbox_net_hint"], [])

    def test_rpc_clear_queue_and_enable_net_and_retry(self):
        srv = _FakeServer()
        ui = rpc.RpcUi(srv)
        ui.handle_client_message({"type": "submit", "text": "first queued"})
        ui.handle_client_message({"type": "submit", "text": "second queued"})
        ui.handle_client_message({"type": "clear_queue"})
        with self.assertRaises(queue.Empty):
            ui._inputs.get_nowait()
        self.assertTrue(any(m.get("type") == "toast" and "cleared 2 queued" in m.get("text", "") for m in srv.sent))

        # Preserve EOF sentinel if already queued.
        ui._inputs.put("drop me")
        ui._inputs.put(None)
        ui.handle_client_message({"type": "clear_queue"})
        self.assertIsNone(ui._inputs.get_nowait())

        # enable_net_and_retry queues both commands in exact order.
        ui.handle_client_message({"type": "enable_net_and_retry"})
        self.assertEqual(ui._inputs.get_nowait(), "/sandbox net on")
        self.assertEqual(ui._inputs.get_nowait(), "/retry")

    def test_rpc_banner_async_init_sends_recent_session(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            sessions.save(
                home,
                "sess-prev-1",
                {
                    "id": "sess-prev-1",
                    "title": "benchmark startup latency",
                    "updated_ts": time.time() - 600,
                    "messages": [{"role": "user", "content": "benchmark startup latency"}, {"role": "assistant", "content": "done"}],
                    "tasks": [{"task": "benchmark startup latency", "actions": 1}],
                },
            )
            srv = _FakeServer()
            ui = rpc.RpcUi(srv, home=home)
            agent = Agent(model=models.Mock(["ok"]), home=home, sandbox=None)
            try:
                ui.banner(agent)
                deadline = time.monotonic() + 3.0
                extra = None
                while time.monotonic() < deadline:
                    extra = next((m for m in srv.sent if m.get("type") == "init_extra"), None)
                    if extra is not None:
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(extra)
                rec = extra.get("recentSession")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["id"], "sess-prev-1")
                self.assertEqual(rec["title"], "benchmark startup latency")
            finally:
                agent.close()


if __name__ == "__main__":
    unittest.main()
