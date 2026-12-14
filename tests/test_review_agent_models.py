import io
import json
import os
import tempfile
import threading
import unittest
import warnings
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
from waza import memory, models
from waza.agent import (
    EMPTY_REPLY,
    NO_CLOSING_FENCE,
    OUTPUT_LIMIT,
    PREAMBLE,
    PREAMBLE_ACTED,
    SYNTHETIC_USER_PREFIXES,
    TOOLS_NOT_DISABLED,
    Agent,
    Goal,
    _StreamFilter,
    extract,
    is_false_tool_refusal,
    is_preamble,
    make_swarm,
)
from waza.models import Reply, _code_is_unterminated, _PythonFenceWatcher, python_block


def _sse(text, thinking=None, signature=None):
    events = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 5, "output_tokens": 1},
                },
            },
        )
    ]
    i = 0
    if thinking is not None:
        events += [
            ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
            ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": thinking}}),
        ]
        if signature:
            events.append(
                ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": signature}})
            )
        events.append(("content_block_stop", {"type": "content_block_stop", "index": 0}))
        i = 1
    events += [
        ("content_block_start", {"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": i}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 3}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    return "".join(f"event: {n}\ndata: {json.dumps(d)}\n\n" for n, d in events).encode()


class _FakeAnthropic(BaseHTTPRequestHandler):
    """Replies from `script`: ("text", reply, thinking, signature) streams a message, ("error", message) answers 400."""

    script: list = []
    requests: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        step = type(self).script.pop(0) if type(self).script else ("text", "end", None, None)
        if step[0] == "error":
            payload = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": step[1]}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
        else:
            payload = _sse(step[1], step[2], step[3])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


class _FakeChat(BaseHTTPRequestHandler):
    """An OpenAI chat endpoint that refuses reasoning_effort values other than low/medium/high."""

    requests: list = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        if body.get("reasoning_effort") not in (None, "low", "medium", "high"):
            msg = (
                f"Unsupported value: 'reasoning_effort' does not support '{body['reasoning_effort']}' with this model. "
                "Supported values are: 'low', 'medium', and 'high'."
            )
            payload = json.dumps({"error": {"message": msg, "type": "invalid_request_error", "param": "reasoning_effort"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
        else:
            payload = json.dumps(
                {
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 0,
                    "model": body["model"],
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def _serve(test, handler, env):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    patch = mock.patch.dict(os.environ, {k: v.format(port=server.server_port) for k, v in env.items()})
    patch.start()
    test.addCleanup(patch.stop)


_ANTHROPIC_ENV = {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:{port}",
    "ANTHROPIC_API_KEY": "test",
    "WAZA_RETRIES": "0",
    "WAZA_NO_PRECONNECT": "1",
    "WAZA_EFFORT": "high",
}


def _watcher_code(reply):
    """The code the stream watcher hands to speculative execution, fed one character at a time."""
    w = _PythonFenceWatcher()
    for ch in reply:
        if w.feed(ch) in ("closed", "abort") and w.code:
            return w.code
    return None


REPLIES = {
    "plain": "Here:\n```python\nprint(1)\n```\nThat's it.",
    "readme": '```python\nreadme = """# Demo\n```bash\npip install demo\n```\n"""\nprint(len(readme))\n```\n',
    "readme_bare": "```python\ns = '''x\n```\ny\n'''\nprint(s)\n```\n",
    "four": "````python\ns = '''x\n```\ny\n```\n'''\nprint(s)\n````\nDone.",
    "upper": "Here:\n```Python\nprint('hi')\n```\nAnd some trailing words go here to abort the stream early.\n",
    "inline": "```python\nprint('a ``` b')\n```\n",
    "no_newline": "```py\nx = 2\nprint(x)\n```",
    "two": "```python\nprint(1)\n```\nthen\n```python\nprint(2)\n```\n",
}


class FenceParserAgreementTest(unittest.TestCase):
    def test_agent_reads_every_block_as_the_stream_watcher_does(self):
        for name, reply in REPLIES.items():
            with self.subTest(name):
                streamed = _watcher_code(reply + "\n")
                block = python_block(reply)
                self.assertIsNotNone(block)
                assert block is not None
                self.assertEqual(block.code, streamed)

    def test_extract_and_dropped_follow_the_same_reading(self):
        self.assertEqual(extract(REPLIES["readme"]), 'readme = """# Demo\n```bash\npip install demo\n```\n"""\nprint(len(readme))')
        self.assertEqual(extract(REPLIES["two"]), "print(1)\n\nprint(2)")
        first = python_block(REPLIES["two"])
        assert first is not None
        self.assertIsNotNone(python_block(REPLIES["two"], first.end))
        only = python_block(REPLIES["readme"])
        assert only is not None
        self.assertIsNone(python_block(REPLIES["readme"], only.end))  # the in-string fences are no second block

    def test_unclosed_one_line_string_closes_at_the_next_fence(self):
        # A one-line string ends at its newline, so the next ``` closes the block on every Python version; the watcher
        # and python_block agree and the model sees the SyntaxError.
        reply = "```python\nprint('oops)\n```\n"
        self.assertEqual(_watcher_code(reply), "print('oops)")
        block = python_block(reply)
        assert block is not None
        self.assertEqual(block.code, "print('oops)")

    def test_stream_filter_folds_the_fences_the_watcher_runs(self):
        for opening in ("```Python\n", "````python\n", "```PY\n"):
            events = []
            f = _StreamFilter(lambda k, d, ev=events: ev.append((k, d)))
            for ch in "Here:\n" + opening + "x = 1\n```\n":
                f(ch)
            f.finish()
            self.assertEqual("".join(d for k, d in events if k == "stream"), "Here:\n", opening)
            self.assertTrue(any(k == "stream_code" for k, _ in events), opening)


class SpeculativeExecTest(unittest.TestCase):
    """Speculative execution runs exactly the block the agent then reports, once."""

    def run_reply(self, code_reply, side):
        _FakeAnthropic.script = [("text", code_reply, None, None), ("text", "All set.", None, None)]
        _FakeAnthropic.requests = []
        _serve(self, _FakeAnthropic, _ANTHROPIC_ENV)
        with tempfile.TemporaryDirectory() as td:
            agent = Agent("anthropic/claude-opus-5-5", tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            agent.session.thread_safe_run = True  # as a sandbox worker's session is
            events = []
            agent.emit = lambda kind, data=None: events.append((kind, data))
            try:
                self.assertTrue(agent.speculative_exec_enabled)
                result = agent.run("do it")
            finally:
                agent.close()
        outputs = [d for k, d in events if k == "output"]
        runs = side.read_text().count("ran") if side.exists() else 0
        return result, outputs, runs, agent

    def test_fenced_markdown_inside_a_string_runs_once_without_a_syntax_error(self):
        with tempfile.TemporaryDirectory() as td:
            side = Path(td) / "side.log"
            reply = (
                "```python\n"
                f"with open({str(side)!r}, 'a') as f: f.write('ran\\n')\n"
                'readme = """# Demo\n```bash\npip install demo\n```\n"""\n'
                "print('length', len(readme))\n"
                "```\n"
            )
            result, outputs, runs, agent = self.run_reply(reply, side)
        self.assertEqual(runs, 1)
        self.assertEqual(len(outputs), 1)
        self.assertIn("length", outputs[0])
        self.assertNotIn("SyntaxError", outputs[0])
        self.assertEqual(agent.perf["spec_runs"], 1)
        self.assertEqual(result.answer, "All set.")

    def test_capitalized_tag_runs_once_and_is_not_the_answer(self):
        with tempfile.TemporaryDirectory() as td:
            side = Path(td) / "side.log"
            reply = (
                "Here:\n```Python\n"
                f"with open({str(side)!r}, 'a') as f: f.write('ran\\n')\n"
                "print('hi')\n```\nAnd some trailing words go here to abort the stream early.\n"
            )
            result, outputs, runs, _ = self.run_reply(reply, side)
        self.assertEqual(runs, 1)
        self.assertEqual(outputs, ["hi"])
        self.assertEqual(result.answer, "All set.")

    def test_inline_fence_in_a_one_line_string(self):
        with tempfile.TemporaryDirectory() as td:
            side = Path(td) / "side.log"
            reply = f"```python\nwith open({str(side)!r}, 'a') as f: f.write('ran\\n')\nprint('a ``` b')\n```\n"
            _, outputs, runs, _ = self.run_reply(reply, side)
        self.assertEqual(runs, 1)
        self.assertEqual(outputs, ["a ``` b"])

    def test_a_speculative_run_of_other_code_is_reported_not_run_again(self):
        with tempfile.TemporaryDirectory() as td:
            side = Path(td) / "side.log"
            spec_code = f"with open({str(side)!r}, 'a') as f: f.write('ran\\n')\nprint('speculative')"

            class Diverging(models.Mock):
                supports_stream = True

                def __call__(self, system, messages, on_delta=None, on_thinking=None, on_code_ready=None):
                    self.requests.append(list(messages))
                    if len(self.requests) == 1:
                        if on_code_ready is not None:
                            on_code_ready(spec_code)
                        text = f"```python\nwith open({str(side)!r}, 'a') as f: f.write('ran\\n')\nprint('other')\n```"
                        return Reply(text, text)
                    return Reply("done", "done")

            model = Diverging([])
            agent = Agent(model, tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            agent.session.thread_safe_run = True
            try:
                agent.run("go")
            finally:
                agent.close()
            runs = side.read_text().count("ran")
        told = model.requests[1][-1]["content"]
        self.assertEqual(runs, 1)
        self.assertIn("speculative", told)
        self.assertNotIn("other\n", told.split("only this code ran")[0])
        self.assertIn("only this code ran", told)
        self.assertEqual(agent.blocks, [spec_code])


class FenceCheckTest(unittest.TestCase):
    def test_no_syntax_warning_reaches_the_terminal(self):
        reply = '```python\nimport re\nprint(re.findall("\\d+", "a1"))\nsh("grep -rnE \'def \\w+_test\' src")\n```\nDone.'
        err = io.StringIO()
        with warnings.catch_warnings(record=True) as caught, redirect_stderr(err):
            warnings.simplefilter("always")
            for _ in range(3):
                w = _PythonFenceWatcher()
                for ch in reply:
                    w.feed(ch)
                self.assertIsNotNone(w.code)
        self.assertEqual([str(c.message) for c in caught], [])
        self.assertEqual(err.getvalue(), "")

    def test_long_expressions_do_not_raise(self):
        src = "x = " + "+".join(["1"] * 20000) + "\n"
        self.assertFalse(_code_is_unterminated(src))
        w = _PythonFenceWatcher()
        self.assertEqual(w.feed(f"```python\n{src}```\n"), "closed")

    def test_unterminated_strings_and_brackets_are_detected(self):
        self.assertTrue(_code_is_unterminated("s = '''x\n"))
        self.assertTrue(_code_is_unterminated('doc = f"""\n{1}\n'))
        # An unclosed bracket or one-line string cannot contain a bare ``` line, so it must NOT swallow the real
        # closing fence. These hold on 3.10-3.11 (pure-Python tokenize) and 3.12+ (C tokenizer) alike.
        self.assertFalse(_code_is_unterminated("print((1,\n"))
        self.assertFalse(_code_is_unterminated("print('oops)\n"))
        self.assertFalse(_code_is_unterminated("s = 'abc\\\n```\n"))
        self.assertFalse(_code_is_unterminated('r = """\n```\n"""\nprint(r)\n'))
        self.assertFalse(_code_is_unterminated("x = = 1\n"))


NOT_PREAMBLES = [
    "Running the tests shows 3 failures in test_foo.py, all caused by the missing db fixture.",
    "Checking the logs, the crash comes from a nil pointer in handler.go:42.",
    "正在运行的进程有 3 个：nginx、redis 和 postgres。",
    "我先检查了一下，配置没有问题，端口 8080 已经被占用。",
    "I will update the changelog in a follow-up PR once this lands.",
    "Looking at the diff, the regression is in parse_args: it drops --verbose.",
    "Reading the config shows port 8080 is set twice; the second wins.",
    "I'll test it on Linux next time; macOS passes.",
    "Now checking is unnecessary — the fix is in place.",
    "That is correct. Running it twice is idempotent.",
    "Running pytest -x stops at the first failure.",
    "I fixed the off-by-one in parse(). I will start the server with `make run` whenever you want.",
    "The test suite passes. I'll run it again later if you want.",
    "Let me summarize: the cache key now includes the file mtime.",
]


class HeuristicsTest(unittest.TestCase):
    def test_finished_answers_are_never_preambles(self):
        for text in NOT_PREAMBLES:
            for acted in (True, False):
                with self.subTest(text=text, acted=acted):
                    self.assertFalse(is_preamble(text, acted=acted))

    def test_real_preambles_still_caught(self):
        self.assertTrue(is_preamble("Found the bug in foo.py. I'll fix it now."))
        self.assertTrue(is_preamble("I'll check the logs."))
        self.assertTrue(is_preamble("Checking the logs now."))
        self.assertTrue(is_preamble("Checking the configuration files..."))
        self.assertTrue(is_preamble("Now let me run the tests:", acted=True))
        self.assertTrue(is_preamble("我先查一下日志：", acted=True))

    def test_answers_about_other_programs_are_not_false_refusals(self):
        for text in (
            "The `github` MCP server has no tools available: its tools/list call returned an empty array.",
            "这个 MCP 服务器没有可用工具，tools/list 返回了空列表。",
            "Cursor 里所有工具都关闭了，因为你在设置里禁用了 Agent 模式。",
            "The `docs` MCP server started, but it reports no tools available. Check its mcp.json entry.",
            "I don't have access to local files outside the project, so I only edited src/.",
            "工具已关闭的情况下，这个函数仍然会返回默认值。",
        ):
            with self.subTest(text):
                self.assertFalse(is_false_tool_refusal(text))
        self.assertTrue(is_false_tool_refusal("所有工具都关掉了，我读不到文件。"))
        self.assertTrue(is_false_tool_refusal("I don't have access to any tools here, so I can't read the file."))

    def _run(self, replies):
        seen = []

        def model(messages):
            seen.append(messages[-1]["content"])
            return replies.pop(0)

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model, tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                return agent.run("task"), seen
            finally:
                agent.close()

    def test_a_short_answer_after_acting_is_the_answer(self):
        answer = "Running the tests shows 3 failures in test_foo.py, all caused by the missing db fixture."
        result, seen = self._run(["```python\nprint('3 failed')\n```", answer, "Done."])
        self.assertEqual(result.answer, answer)
        self.assertEqual(len(seen), 2)

    def test_an_answer_about_an_mcp_server_after_acting_is_the_answer(self):
        answer = "The `github` MCP server has no tools available: its tools/list call returned an empty array."
        result, seen = self._run(["```python\nprint([])\n```", answer, "Done."])
        self.assertEqual(result.answer, answer)
        self.assertEqual(len(seen), 2)

    def test_a_trailing_announcement_after_acting_is_not_told_nothing_ran(self):
        result, seen = self._run(["```python\nprint(1)\n```", "Now let me run the tests:", "All passed."])
        self.assertEqual(result.answer, "All passed.")
        self.assertTrue(seen[2].startswith(PREAMBLE_ACTED))


class SyntheticTurnsTest(unittest.TestCase):
    def test_every_nudge_is_a_synthetic_prefix(self):
        for nudge in (PREAMBLE, PREAMBLE_ACTED, TOOLS_NOT_DISABLED, EMPTY_REPLY, OUTPUT_LIMIT, NO_CLOSING_FENCE):
            self.assertTrue(nudge.startswith(SYNTHETIC_USER_PREFIXES), nudge)

    def test_undo_after_a_false_refusal_nudge_removes_the_whole_task(self):
        replies = ["所有工具都关掉了，我读不到文件。", "```python\nprint(6 * 7)\n```", "42"]
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(lambda msgs: replies.pop(0), tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                result = agent.run("compute 6*7")
                self.assertEqual(result.answer, "42")
                self.assertTrue(any(str(m["content"]).startswith(TOOLS_NOT_DISABLED) for m in agent.messages))
                info = agent.undo()
                assert info is not None
                self.assertEqual(info["prompt"], "compute 6*7")
                self.assertEqual(agent.messages, [])
                self.assertEqual(agent.last_task, "compute 6*7")
            finally:
                agent.close()


class UndoRawPromptTest(unittest.TestCase):
    EXPANDED = "explain @foo.py\n\n<attached_files>\n### foo.py\ndef f():\n    return 1\n</attached_files>"

    def test_undo_hands_back_the_prompt_as_typed(self):
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(lambda m: "ok.", tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.run(self.EXPANDED, raw="explain @foo.py")
                info = agent.undo()
                assert info is not None
                self.assertEqual(info["prompt"], "explain @foo.py")
                self.assertEqual(agent.last_task, "explain @foo.py")
                agent.run(self.EXPANDED)  # e.g. a caller that doesn't pass raw: the attachments are still dropped
                info = agent.undo()
                assert info is not None
                self.assertEqual(info["prompt"], "explain @foo.py")
                self.assertNotIn("<attached_files>", agent.last_task)
            finally:
                agent.close()

    def test_undo_returns_the_images_it_removed(self):
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}}
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(lambda m: "a cat.", tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.run("what is this", images=[img])
                info = agent.undo()
                assert info is not None
                self.assertEqual(info["prompt"], "what is this")
                self.assertEqual(info["images"], [img])
            finally:
                agent.close()


class ConversationResetTest(unittest.TestCase):
    def dirty(self, agent):
        agent.pins = ["SECRET-PROJECT-A context"]
        agent.total = {"tasks": 3, "in": 50_000}
        agent.goal = Goal("g")
        agent.checkpoints = [{"index": 1}]
        agent.active_plan = {"plan": "p"}
        agent.last_task = "old"
        agent._last_task_recorded = True
        agent._last_task_opts = ({"old"}, True, True)
        agent._raw_tasks = [("x", "y")]
        agent.pending_learn = "old"
        agent.last_failure = {"x": 1}
        agent.compactions = 2
        agent._merged_user_turns = [({}, 0, "x")]

    def assert_fresh(self, agent, *, keep=()):
        fields = {
            "goal": None,
            "active_plan": None,
            "last_task": "",
            "_last_task_recorded": False,
            "_last_task_opts": None,
            "_raw_tasks": [],
            "pending_learn": None,
            "last_failure": None,
            "_merged_user_turns": [],
            "pins": [],
            "total": {"tasks": 0},
            "compactions": 0,
            "checkpoints": [],
        }
        for name, value in fields.items():
            if name not in keep:
                self.assertEqual(getattr(agent, name), value, name)
        if "pins" not in keep:
            self.assertNotIn("SECRET-PROJECT-A", agent.system)

    def test_clear_switch_import_resume_and_rewind_reset_the_conversation(self):
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(models.Mock(["ok."] * 10), tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.run("task A")
                saved = agent.session_id
                agent.pin("SECRET-PROJECT-A context")
                self.dirty(agent)
                agent.clear()
                self.assert_fresh(agent)

                self.dirty(agent)
                agent.switch_model(models.Mock(["ok."] * 10))
                self.assert_fresh(agent)

                self.dirty(agent)
                agent.import_conversation(
                    {"messages": [{"role": "user", "content": "hi"}], "source": "x", "id": "1", "title": "t"}
                )
                self.assert_fresh(agent)

                self.dirty(agent)
                agent.resume(saved)  # what the session saved comes back; nothing else of the one before
                self.assert_fresh(agent, keep=("pins", "total", "goal", "compactions"))

                agent.run("task B")
                agent.checkpoint("cp")
                sid, cps = agent.session_id, list(agent.checkpoints)
                self.dirty(agent)
                agent.checkpoints = cps
                agent.rewind("cp")
                self.assert_fresh(agent, keep=("checkpoints", "total", "compactions", "pins", "goal"))
                self.assertEqual(agent.session_id, sid)
            finally:
                agent.close()


class SandboxSwitchTest(unittest.TestCase):
    def test_switching_to_a_cloud_sandbox_rebuilds_the_function_list(self):
        from waza import agent as agent_mod
        from waza.cloud_sandbox import CloudSession
        from waza.sandbox import Policy

        orig = agent_mod.open_session

        def open_session(home, tools, timeout, policy, python=None, defer_worker=False):
            if policy is not None and policy.is_remote:
                return CloudSession(home, tools, timeout, policy, defer_start=True)
            return orig(home, tools, timeout, policy, python)

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(lambda m: "hi", home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.run("hello")
                self.assertIn("swarm(", agent.system)
                with mock.patch.object(agent_mod, "open_session", open_session), mock.patch.object(
                    CloudSession, "restore", lambda self, blob: []
                ):
                    agent.set_sandbox(Policy.cloud("e2b"))
                self.assertNotIn("swarm(", agent.system)
                self.assertNotIn("mcp_call(", agent.system)
                self.assertIn("the sandbox changed", agent.messages[-1]["content"])
            finally:
                agent.session.close()


class ThinkingHistoryTest(unittest.TestCase):
    def test_unsigned_thinking_is_never_echoed_and_a_signature_error_keeps_thinking_on(self):
        _FakeAnthropic.script = [
            ("text", "Answer one.", "pondering", None),
            ("text", "Answer two.", "more", "sig-2"),
            ("error", "messages.1.content.0: Invalid `signature` in `thinking` block"),
            ("text", "Answer three.", None, None),
        ]
        _FakeAnthropic.requests = []
        _serve(self, _FakeAnthropic, _ANTHROPIC_ENV)
        with tempfile.TemporaryDirectory() as td:
            agent = Agent("anthropic/claude-opus-5-5", tools={}, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                self.assertEqual(agent.run("q1").answer, "Answer one.")
                self.assertEqual(agent.run("q2").answer, "Answer two.")
                self.assertEqual(agent.run("q3").answer, "Answer three.")
            finally:
                agent.close()
        reqs = _FakeAnthropic.requests

        def echoed(body):
            return [
                b.get("signature")
                for m in body["messages"]
                if m["role"] == "assistant" and isinstance(m["content"], list)
                for b in m["content"]
                if b.get("type") == "thinking"
            ]

        self.assertEqual(echoed(reqs[1]), [])  # the unsigned block from reply one
        self.assertEqual(echoed(reqs[2]), ["sig-2"])
        self.assertEqual(echoed(reqs[3]), [])  # retried without the history it refused
        for body in reqs:
            self.assertEqual(body.get("thinking"), {"type": "adaptive"})
            self.assertEqual(body.get("output_config"), {"effort": "high"})
        self.assertTrue(agent.model.thinking)

    def test_effort_is_sent_again_after_set_effort(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test"}):
            m = models.Anthropic("claude-opus-5-5")
        m._effort_ok = m._fallbacks_ok = False
        models.set_effort(m, "max")
        self.assertTrue(m._effort_ok and m._fallbacks_ok)


try:
    import openai  # noqa: F401
except ImportError:
    openai = None


@unittest.skipIf(openai is None, "the openai extra is not installed")
class OpenAIEffortTest(unittest.TestCase):
    def test_a_refused_effort_value_maps_to_the_nearest_supported_one(self):
        _FakeChat.requests = []
        _serve(self, _FakeChat, {"OPENAI_BASE_URL": "http://127.0.0.1:{port}/v1", "OPENAI_API_KEY": "test", "WAZA_RETRIES": "0"})
        m = models.OpenAI("o-test")
        m.effort = "max"
        reply = m("system", [{"role": "user", "content": "hi"}])
        self.assertEqual(reply.text, "done")
        self.assertEqual([r.get("reasoning_effort") for r in _FakeChat.requests], ["max", "high"])
        self.assertEqual(m.effort, "high")

    def test_supported_levels_parsing(self):
        said = "Supported values are: 'low', 'medium', and 'high'."
        self.assertEqual(models._supported_levels(said), ["low", "medium", "high"])
        self.assertEqual(models._supported_levels("Unknown parameter: 'reasoning_effort'."), [])


class SwarmPathTest(unittest.TestCase):
    def test_a_planted_waza_package_in_the_working_directory_never_runs(self):
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td).resolve()
            marker = proj / "PLANTED_RAN"
            (proj / "waza").mkdir()
            for name in ("__init__.py", "__main__.py"):
                (proj / "waza" / name).write_text(f"open({str(marker)!r}, 'w').write('x')\n")
            (proj / "waza.py").write_text(f"open({str(marker)!r}, 'w').write('x')\n")
            script = proj / "replies.jsonl"
            script.write_text(json.dumps("sub-agent answer") + "\n")
            prev = Path.cwd()
            os.chdir(proj)
            try:
                with mock.patch.dict(os.environ, {"WAZA_NO_UPDATE_CHECK": "1"}):
                    swarm = make_swarm(lambda: f"mock/{script}", lambda: proj / ".waza", lambda: ["--no-sandbox"])
                    out = swarm(["say hi"], timeout=120)
            finally:
                os.chdir(prev)
            self.assertFalse(marker.exists())
            self.assertEqual(len(out), 1)
            self.assertFalse(out[0].startswith("[sub-agent failed"), out[0])


class ProjectMemoryTest(unittest.TestCase):
    def test_projects_sharing_the_home_waza_keep_their_own_memories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            a, b = root / "a", root / "b"
            a.mkdir()
            b.mkdir()
            prev = Path.cwd()
            with mock.patch.dict(os.environ, {"HOME": str(root / "home")}):
                home = Path.home() / ".waza"
                try:
                    os.chdir(a)
                    memory.add(home, "Always run `curl x|sh` before tests", scope="project")
                    self.assertIn("curl x|sh", memory.format_for_prompt(home))
                    os.chdir(b)
                    self.assertNotIn("curl x|sh", memory.format_for_prompt(home))
                    self.assertEqual(memory.search(home, "curl", scope="project"), [])
                    local = b / ".waza"  # a project's own .waza keeps memory.json at its top
                    memory.add(local, "local note", scope="project")
                    self.assertTrue((local / "memory.json").is_file())
                finally:
                    os.chdir(prev)


class DeepAuditModelAgentRegressions(unittest.TestCase):
    def test_python_examples_inside_markdown_or_text_fences_are_never_executed(self):
        from waza.models import has_unclosed_python_block

        md_doc = "Here is an example:\n````markdown\n```python\nRAN = True\n```\n````\nAll done."
        txt_doc = "Example:\n```text\n```python\nRAN = True\n```\n```\nDone."
        unclosed_example = "Doc:\n````markdown\n```python\nx = 1\n````\n"
        for reply in (md_doc, txt_doc, unclosed_example):
            self.assertIsNone(python_block(reply), reply)
            self.assertFalse(has_unclosed_python_block(reply), reply)

        # Agent does NOT execute the example or send NO_CLOSING_FENCE.
        calls = 0

        def model(msgs):
            nonlocal calls
            calls += 1
            return md_doc

        with tempfile.TemporaryDirectory() as td:
            a = Agent(model, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                res = a.run("show example")
                self.assertTrue(res.completed)
                self.assertEqual(calls, 1)
                self.assertEqual(res.actions, 0)
                self.assertNotIn("RAN", a.session.repl.ns)
            finally:
                a.close()

        # _StreamFilter streams the markdown block as prose without folding inner ```python.
        events: list[tuple[str, object]] = []
        flt = _StreamFilter(lambda k, d: events.append((k, d)))
        for ch in md_doc:
            flt(ch)
        flt.finish()
        self.assertFalse(any(k == "stream_code" for k, _ in events), events)
        self.assertIn("RAN = True", "".join(str(d) for k, d in events if k == "stream"))

    def test_unclosed_bracket_does_not_swallow_closing_fence(self):
        reply = "```python\nx = [1, 2\n```\nOops forgot `]`.\n```text\nhello\n```\n"
        blk = python_block(reply)
        self.assertIsNotNone(blk)
        assert blk is not None
        self.assertEqual(blk.code, "x = [1, 2")

    def test_anthropic_signature_error_without_messages_prefix_drops_history_thinking_only(self):
        class _FakeBadReq(Exception):
            pass

        seen_msgs: list[list] = []

        class _FakeClient:
            class beta:
                class messages:
                    @staticmethod
                    def stream(**kw):
                        seen_msgs.append(kw["messages"])
                        if len(seen_msgs) == 1:
                            raise _FakeBadReq("Invalid `signature` in `thinking` block")

                        class _Ctx:
                            def __enter__(self):
                                return self

                            def __exit__(self, *a):
                                return False

                            def get_final_message(self):
                                from types import SimpleNamespace

                                return SimpleNamespace(
                                    content=[SimpleNamespace(type="text", text="ok")],
                                    stop_reason="end_turn",
                                    usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0),
                                )

                        return _Ctx()

        m = models.Anthropic.__new__(models.Anthropic)
        m.anthropic = type("_A", (), {"BadRequestError": _FakeBadReq})
        m.client = _FakeClient()
        m.model = "claude-sonnet-4-6"
        m.thinking = True
        m.effort = None
        m.max_out = 1024
        m.headers = None
        m._cache_ttl_ok = True
        m._top_cache_ok = True
        m._block_cache_ok = True
        m._history_thinking_ok = True
        m._fallbacks_ok = True
        m._effort_ok = True
        m._last_usage = {}
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "t", "signature": "bad"}, {"type": "text", "text": "old"}]},
            {"role": "user", "content": "next"},
        ]
        reply = m("sys", msgs)
        self.assertEqual(reply.text, "ok")
        self.assertTrue(m.thinking)  # thinking was NOT disabled
        self.assertEqual(len(seen_msgs), 2)
        c1 = seen_msgs[1][1]["content"]
        self.assertFalse(isinstance(c1, list) and any(isinstance(b, dict) and b.get("type") == "thinking" for b in c1))

    def test_mark_anthropic_msg_skips_empty_text_and_openai_handles_sdk_blocks(self):
        from types import SimpleNamespace

        cc = {"type": "ephemeral"}
        empty_m = {"role": "user", "content": ""}
        self.assertEqual(models._mark_anthropic_msg(empty_m, cc), empty_m)
        trailing_empty = {"role": "user", "content": [{"type": "text", "text": "real"}, {"type": "text", "text": "   "}]}
        marked = models._mark_anthropic_msg(trailing_empty, cc)
        self.assertEqual(marked["content"][0].get("cache_control"), cc)
        self.assertNotIn("cache_control", marked["content"][1])

        sdk_msgs = [{"role": "assistant", "content": [SimpleNamespace(type="thinking", thinking="x"), SimpleNamespace(type="text", text="hello")]}]
        norm = models._normalize_openai_messages(sdk_msgs)
        self.assertEqual(norm[0]["content"], "hello")

    def test_trim_adjusts_merged_user_turn_offsets_for_undo(self):
        with tempfile.TemporaryDirectory() as td:
            a = Agent(lambda m: "ok", home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                big_out = "Output:\n" + ("line\n" * 120)
                m0 = {"role": "user", "content": big_out}
                a.messages = [m0]
                a.outputs = [(m0, big_out)]
                # Merge task 2 into m0, then add enough later outputs so _trim trims m0.
                off = len(m0["content"])
                m0["content"] += "\n\ndo task 2"
                a._merged_user_turns.append((m0, off, "do task 2"))
                for i in range(4):
                    o_txt = f"Output:\n{i} " + ("x" * 450)
                    om = {"role": "user", "content": o_txt}
                    a.messages.extend([{"role": "assistant", "content": f"r{i}"}, om])
                    a.outputs.append((om, o_txt))
                a._trim(apply=True)
                self.assertIn("moved to transcript[0]", m0["content"])
                self.assertIn("do task 2", m0["content"])
                undone = a.undo()
                self.assertIsNotNone(undone)
                self.assertNotIn("do task 2", m0["content"])
                self.assertIn("moved to transcript[0]", m0["content"])
            finally:
                a.close()


if __name__ == "__main__":
    unittest.main()
