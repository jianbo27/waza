import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
from test_models import sse

from waza import Agent, keys, magpie, models
from waza.cli import model_label
from waza.models import resolve

try:
    import openai
except ImportError:
    openai = None

CATALOG = [
    {
        "id": "claude/claude-opus-5-5",
        "owned_by": "claude",
        "reasoning": True,
        "reasoning_levels": ["low", "medium", "high", "xhigh", "max"],
        "context_window": 1_000_000,
        "max_output_tokens": 128_000,
        "magpie_label": "Claude Opus 5.5 · Claude Code",
    },
    {
        "id": "claude/claude-haiku-4-5",
        "owned_by": "claude",
        "reasoning": True,
        "reasoning_levels": [],
        "max_output_tokens": 32_000,
    },
    {
        "id": "aiand/qwen/qwen3.8-27b",
        "owned_by": "aiand",
        "reasoning": True,
        "supported_reasoning_levels": [{"effort": "none"}, {"effort": "low"}, {"effort": "medium"}, {"effort": "xhigh"}],
        "context_window": 262_144,
        "native_endpoints": ["/v1/chat/completions", "/v1/responses", "/v1/messages"],
    },
    {"id": "group/daily", "owned_by": "group"},
]
ROUTED = {"group/daily": "aiand/qwen/qwen3.8-27b"}  # the member a routing group's request went to


class Gateway(BaseHTTPRequestHandler):
    requests, replies = [], []

    def reply(self, body, content_type="application/json", served=None):
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if served:
            self.send_header("X-Magpie-Model", served)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        type(self).requests.append((self.path, dict(self.headers), None))
        if self.path == "/api/hello":
            self.reply({"name": "magpie", "version": "9.9"})
        elif self.path.startswith("/v1/models"):
            self.reply({"object": "list", "data": CATALOG})
        else:
            self.send_error(404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, dict(self.headers), body))
        text = type(self).replies.pop(0) if type(self).replies else "done"
        served = ROUTED.get(body["model"], body["model"])
        if self.path == "/v1/messages":
            usage = {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
            self.reply(sse(text, usage), "text/event-stream", served)
        elif self.path == "/v1/chat/completions":
            message = {"role": "assistant", "content": text}
            choice = {"index": 0, "finish_reason": "stop", "message": message}
            usage = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
            self.reply(
                {
                    "id": "c",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body["model"],
                    "choices": [choice],
                    "usage": usage,
                },
                served=served,
            )
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


def header(headers, name):
    return {k.lower(): v for k, v in headers.items()}.get(name.lower())


def key(headers):
    """The key a request carried, in either header magpie reads."""
    bearer = header(headers, "authorization") or ""
    return header(headers, "x-api-key") or bearer.removeprefix("Bearer ")


class MagpieTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "OPENAI_", "WAZA_", "MAGPIE_"))}
        env.update(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root / "xdg"), WAZA_RETRIES="0")
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        Gateway.requests, Gateway.replies = [], []
        for cache in (magpie._hello, magpie._catalog, models._listed):
            cache.clear()
            self.addCleanup(cache.clear)

    def install(self, port=None):
        """magpie's settings.json, as the app writes it."""
        d = self.root / "xdg" / "magpie"
        d.mkdir(parents=True, exist_ok=True)
        (d / "settings.json").write_text(json.dumps({"port": port or self.port}))

    def posts(self):
        return [r for r in Gateway.requests if r[2] is not None]

    def test_nothing_is_asked_without_magpie(self):
        self.assertFalse(magpie.installed())
        self.assertFalse(magpie.available())
        self.assertEqual(magpie.catalog(), [])
        self.assertEqual(Gateway.requests, [])

    def test_the_port_comes_from_magpie_s_settings(self):
        self.assertEqual(magpie.port(), 3425)
        with mock.patch.dict(os.environ, {"MAGPIE_ADDR": "0.0.0.0:4100"}):
            self.assertEqual(magpie.port(), 4100)
            self.install(4200)
            self.assertEqual(magpie.port(), 4200)
        self.assertEqual(magpie.gateway(), ("http://127.0.0.1:4200", "magpie-waza", False))

    def test_claude_models_go_in_anthropic_messages(self):
        self.install()
        Gateway.replies = ["```python\n1 + 1\n```", "It is 2."]
        agent = Agent("magpie/claude/claude-opus-5-5", tools={}, home=str(self.root / "waza"))
        self.addCleanup(agent.close)
        self.assertEqual(agent.run("1 + 1?").answer, "It is 2.")
        (path, headers, first), (_, second_headers, _) = self.posts()
        self.assertEqual(path, "/v1/messages")
        self.assertEqual(first["model"], "claude/claude-opus-5-5")
        self.assertEqual(key(headers), "magpie-waza")  # names waza in magpie's Usage
        self.assertTrue((header(headers, "user-agent") or "").startswith("waza/"))
        self.assertEqual(first["thinking"], {"type": "adaptive"})
        self.assertEqual(first["output_config"], {"effort": "high"})
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("fallbacks", first)
        session = header(headers, "x-magpie-session")
        self.assertTrue(session)
        self.assertEqual(header(second_headers, "x-magpie-session"), session)  # one conversation, one session
        self.assertEqual(agent.model.window, 1_000_000)
        self.assertEqual(agent.model.served, "claude/claude-opus-5-5")
        self.assertEqual(model_label(agent.model), "magpie/claude/claude-opus-5-5")

        agent.clear()
        agent.run("again")
        self.assertNotEqual(header(self.posts()[-1][1], "x-magpie-session"), session)

    def test_effort_follows_the_levels_a_model_takes(self):
        self.install()
        with mock.patch.dict(os.environ, {"WAZA_EFFORT": "max"}):
            self.assertEqual(resolve("magpie/claude/claude-opus-5-5").effort, "max")
        haiku = resolve("magpie/claude/claude-haiku-4-5")  # reasoning without levels: no thinking or effort sent
        haiku("s", [{"role": "user", "content": "hi"}])
        body = self.posts()[-1][2]
        self.assertNotIn("thinking", body)
        self.assertNotIn("output_config", body)
        self.assertEqual(body["max_tokens"], 32_000)  # the model's own reply limit

        qwen = {"reasoning": True, "supported_reasoning_levels": [{"effort": e} for e in ("none", "low", "medium", "xhigh")]}
        self.assertEqual(magpie.effort("high", qwen), "medium")
        self.assertEqual(magpie.effort("xhigh", qwen), "xhigh")
        self.assertEqual(magpie.effort("minimal", {"reasoning": True, "reasoning_levels": ["low", "high"]}), "low")
        self.assertIsNone(magpie.effort("high", {"reasoning": False, "reasoning_levels": ["high"]}))

    @unittest.skipIf(openai is None, "the openai extra is not installed")
    def test_other_models_go_in_chat_completions(self):
        self.install()
        Gateway.replies = ["Look.\n```python\nprint(1)\n```\nmore"]
        model = resolve("magpie/aiand/qwen/qwen3.8-27b")
        reply = model("s", [{"role": "user", "content": "go"}])
        self.assertEqual(reply.text, "Look.\n```python\nprint(1)\n```\nmore")
        path, headers, body = self.posts()[-1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(key(headers), "magpie-waza")
        self.assertTrue((header(headers, "user-agent") or "").startswith("waza/"))
        self.assertTrue(header(headers, "x-magpie-session"))
        self.assertEqual(body["reasoning_effort"], "medium")  # high isn't one of its levels
        self.assertEqual(body["stop"], ["\n```\n"])
        self.assertEqual(model.window, 262_144)
        self.assertEqual(model.env(), {})  # sub-agents find the gateway themselves

    @unittest.skipIf(openai is None, "the openai extra is not installed")
    def test_a_routing_group_shows_the_model_that_answered(self):
        self.install()
        model = resolve("magpie/group/daily")
        model("s", [{"role": "user", "content": "go"}])
        self.assertEqual(model_label(model), "magpie/group/daily → aiand/qwen/qwen3.8-27b")

    def test_a_saved_gateway_and_its_key(self):
        keys.save("magpie", "mgk-0123456789abcdef", f"http://127.0.0.1:{self.port}")
        self.assertTrue(magpie.installed())
        self.assertEqual(magpie.gateway(), (f"http://127.0.0.1:{self.port}", "mgk-0123456789abcdef", True))
        resolve("magpie/claude/claude-opus-5-5")("s", [{"role": "user", "content": "hi"}])
        self.assertEqual(key(self.posts()[-1][1]), "mgk-0123456789abcdef")
        self.assertIn("mgk…ef", magpie.status())

    def test_unknown_models_and_a_missing_gateway(self):
        self.install()
        with self.assertRaisesRegex(ValueError, "no model 'nope/x'"):
            resolve("magpie/nope/x")
        self.install(1)  # nothing listens there
        magpie._hello.clear()
        with self.assertRaisesRegex(ConnectionError, "no magpie gateway at http://127.0.0.1:1"):
            resolve("magpie/claude/claude-opus-5-5")

    def test_model_completes_from_the_catalog(self):
        from prompt_toolkit.document import Document

        from waza.tui import Slash

        self.install()
        models.listing("magpie")

        def done(text):
            return [c.text for c in Slash().get_completions(Document(text), None)]

        self.assertEqual(done("/model qwen"), ["magpie/aiand/qwen/qwen3.8-27b"])
        self.assertEqual(len(done("/model magpie/")), len(CATALOG))
        self.assertEqual(done("/model magpie/aiand/qwen/qwen3.8-27b hi"), ["high"])  # then its effort
        self.assertEqual(done("/connect deep"), ["deepseek"])

    def waza(self, *args, stdin=""):
        return subprocess.run(
            [sys.executable, "-m", "waza", *args], input=stdin, capture_output=True, text=True, env=dict(os.environ), timeout=60
        )

    def test_cli(self):
        self.assertNotIn("magpie", self.waza("connect").stderr)  # nothing about magpie for those without it
        self.assertEqual(self.waza("models").returncode, 1)

        # Installed and running, magpie is offered, but used only once connected.
        self.install()
        self.assertIn("can connect: anthropic, openai, magpie", self.waza("connect").stderr)
        self.assertEqual(self.waza("models").returncode, 1)
        self.assertEqual(self.waza("-p", "1 + 1?").returncode, 1)  # no default through magpie
        connected = self.waza("connect", "magpie")
        self.assertEqual(connected.returncode, 0, connected.stderr)
        self.assertIn(
            f"connected magpie: gateway http://127.0.0.1:{self.port}, key magpie-waza (magpie 9.9, 4 models)", connected.stderr
        )
        listing = self.waza("models")
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertEqual(listing.stdout.split(), [f"magpie/{m['id']}" for m in CATALOG])

        Gateway.replies = ["It is 2."]
        p = self.waza("-p", "1 + 1?", "-m", "magpie/claude/claude-opus-5-5", "--no-sandbox")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "It is 2.\n")


if __name__ == "__main__":
    unittest.main()
