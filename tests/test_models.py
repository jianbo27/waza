import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from waza import Agent
from waza.models import Anthropic, Mock, resolve


def sse(text, usage):
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        ),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        (
            "message_delta",
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 7}},
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


class FakeMessagesApi(BaseHTTPRequestHandler):
    replies, requests = [], []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, dict(self.headers), body))
        payload = sse(
            type(self).replies.pop(0),
            {"input_tokens": 10, "output_tokens": 1, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 0},
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class FakeChatApi(BaseHTTPRequestHandler):
    requests = []
    replies = []  # [(content for requests with a stop sequence, content without)], else "done"
    refuse_stop = False

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        if "stop" in body and type(self).refuse_stop:
            error = json.dumps({"error": {"message": "Unsupported parameter: 'stop'", "type": "invalid_request_error"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(error)))
            self.end_headers()
            self.wfile.write(error)
            return
        content = "done"
        if type(self).replies:
            with_stop, without = type(self).replies[0]
            content = with_stop if "stop" in body else without
            if "stop" not in body:
                type(self).replies.pop(0)
        payload = json.dumps(
            {
                "id": "c1",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55, "prompt_tokens_details": {"cached_tokens": 40}},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


try:
    import openai  # noqa: F401  the adapter's SDK is an optional extra
except ImportError:
    openai = None


@unittest.skipIf(openai is None, "the openai extra is not installed")
class OpenAIAdapterTest(unittest.TestCase):
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeChatApi)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        env = {"OPENAI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1", "OPENAI_API_KEY": "test", "WAZA_RETRIES": "0"}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        FakeChatApi.requests, FakeChatApi.replies, FakeChatApi.refuse_stop = [], [], False

    def test_a_reply_ends_where_its_first_python_block_closes(self):
        self.serve()
        FakeChatApi.replies = [("Look first.\n```python\nprint(1)", "unused")]
        model = resolve("openai/m")
        reply = model("s", [{"role": "user", "content": "go"}])
        self.assertEqual(reply.text, "Look first.\n```python\nprint(1)\n```")
        self.assertEqual(FakeChatApi.requests[0]["stop"], ["\n```\n"])
        self.assertEqual(len(FakeChatApi.requests), 1)

    def test_an_answer_cut_inside_another_block_is_asked_for_again(self):
        self.serve()
        FakeChatApi.replies = [("Use this:\n```text\nexample", "Use this:\n```text\nexample\n```\nThat is all.")]
        reply = resolve("openai/m")("s", [{"role": "user", "content": "go"}])
        self.assertEqual(reply.text, "Use this:\n```text\nexample\n```\nThat is all.")
        self.assertEqual(["stop" in r for r in FakeChatApi.requests], [True, False])
        self.assertEqual((reply.usage["in"], reply.last["in"]), (100, 50))  # cost counts both; context size, the last

    def test_an_endpoint_without_stop_sequences(self):
        self.serve()
        FakeChatApi.refuse_stop = True
        model = resolve("openai/m")
        self.assertEqual(model("s", [{"role": "user", "content": "go"}]).text, "done")
        self.assertEqual(model("s", [{"role": "user", "content": "go"}]).text, "done")
        self.assertEqual(["stop" in r for r in FakeChatApi.requests], [True, False, False])

    def test_effort_max_tokens_and_cached_usage(self):
        self.serve()
        with mock.patch.dict(os.environ, {"WAZA_EFFORT": "max", "WAZA_MAX_TOKENS": "131072"}):
            reply = resolve("openai/some-model")("system text", [{"role": "user", "content": "hi"}])
        with mock.patch.dict(os.environ, {"WAZA_EFFORT": "", "WAZA_MAX_TOKENS": ""}):
            with mock.patch("waza.config.get", return_value=None):
                resolve("openai/some-model")("system text", [{"role": "user", "content": "hi"}])
        self.assertEqual((reply.text, reply.usage), ("done", {"in": 50, "cached": 40, "out": 5}))
        first, second = FakeChatApi.requests
        self.assertEqual((first["reasoning_effort"], first["max_tokens"]), ("max", 131072))
        self.assertEqual(first["messages"][0], {"role": "system", "content": "system text"})
        self.assertNotIn("reasoning_effort", second)
        self.assertNotIn("max_tokens", second)


class AnthropicAdapterTest(unittest.TestCase):
    def test_request_shape_and_content_passed_back(self):
        FakeMessagesApi.replies = ["```python\n1 + 1\n```", "It is 2."]
        FakeMessagesApi.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeMessagesApi)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "test", "WAZA_EFFORT": "high"}
        try:
            with mock.patch.dict(os.environ, env), tempfile.TemporaryDirectory() as home:
                r = Agent("anthropic/claude-opus-5-5", tools={}, home=home).run("1 + 1?")
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(r.answer, "It is 2.")
        self.assertEqual(r.usage, {"in": 200, "cached": 180, "out": 14})
        (path, headers, first), (_, _, second) = FakeMessagesApi.requests
        self.assertTrue(path.startswith("/v1/messages"))
        self.assertEqual(first["model"], "claude-opus-5-5")
        self.assertEqual(first["thinking"], {"type": "adaptive"})
        self.assertEqual(first["output_config"], {"effort": "high"})
        self.assertEqual(first["cache_control"], {"type": "ephemeral"})
        self.assertEqual(first["fallbacks"], "default")
        self.assertIn("server-side-fallback-2026-07-01", headers.get("anthropic-beta", headers.get("Anthropic-Beta", "")))
        self.assertTrue(first["stream"])
        self.assertIsInstance(first["system"], list)
        self.assertEqual(first["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("You are waza.", first["system"][0]["text"])
        assistant, output = second["messages"][1], second["messages"][2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"][0]["type"], "text")  # the provider's blocks, sent back as they came
        self.assertEqual(output, {"role": "user", "content": "Output:\n2"})

    def test_no_fallbacks_for_models_without_them(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}):
            self.assertNotIn("claude-haiku-5-5", Anthropic.FALLBACKS)
            self.assertEqual(resolve("anthropic/claude-haiku-5-5").model, "claude-haiku-5-5")


class ResolveTest(unittest.TestCase):
    def test_specs(self):
        self.assertIsInstance(resolve(["hi"]), Mock)
        m = Mock(["x"])
        self.assertIs(resolve(m), m)
        with self.assertRaises(ValueError):
            resolve("nope/model")

    def test_mock_reads_jsonl(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write('"first"\n\n"second"\n')
        try:
            m = resolve(f"mock/{f.name}")
            self.assertEqual([m("s", []).text, m("s", []).text, m("s", []).text], ["first", "second", "(mock script exhausted)"])
        finally:
            os.unlink(f.name)

    def test_structured_tool_calls_markup_and_prediction_cleaning(self):
        from types import SimpleNamespace

        from waza.models import _clean_prediction, _tool_calls_markup, predict_next

        oa_call = SimpleNamespace(function=SimpleNamespace(name="sh", arguments='{"cmd": "pwd"}'))
        self.assertEqual(_tool_calls_markup([oa_call]), '<tool_call>{"name": "sh", "arguments": {"cmd": "pwd"}}</tool_call>')
        ant_call = SimpleNamespace(type="tool_use", name="read", input={"path": "a.py"})
        self.assertEqual(_tool_calls_markup([ant_call]), '<tool_call>{"name": "read", "arguments": {"path": "a.py"}}</tool_call>')
        self.assertEqual(_clean_prediction('"帮我运行测试"\nextra'), "帮我运行测试")
        self.assertEqual(_clean_prediction("› run pytest now"), "run pytest now")
        self.assertEqual(predict_next(Mock(["x"]), "hi", "hello"), "")


if __name__ == "__main__":
    unittest.main()
