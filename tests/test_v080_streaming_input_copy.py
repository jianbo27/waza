"""Tests for v0.8.0: streaming output (Anthropic/OpenAI/Agent/RpcUi/Classic TUI), input/mouse, and Copy fixes."""

from contextlib import contextmanager
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from prompt_toolkit.input import DummyInput
from prompt_toolkit.output import DummyOutput
from rich.console import Console

import test_review_isolation  # noqa: F401 - private HOME for the test run

import waza
from waza import cli, models, nsh_host
from waza.agent import Agent, _StreamFilter
from waza.models import Reply
from waza.rpc import LoopbackWsServer, RpcUi
from waza.tui import Tui


class TestV080StreamingAndCopy(unittest.TestCase):
    def test_stream_filter_prose_and_python_fold(self):
        events = []
        f = _StreamFilter(lambda kind, data: events.append((kind, data)))
        for ch in ["\n", "Let me ", "check.\n", "```", "py", "thon\n", "x = 1\n", "print(x)\n", "```"]:
            f(ch)
        f.finish()

        streamed = "".join(d for k, d in events if k == "stream")
        self.assertEqual(streamed, "Let me check.\n")
        code_events = [d["lines"] for k, d in events if k == "stream_code"]
        self.assertEqual(code_events, [1, 2, 3])
        self.assertEqual(events[-1][0], "stream_end")

    def test_stream_filter_allows_non_python_markdown_fences(self):
        events = []
        f = _StreamFilter(lambda kind, data: events.append((kind, data)))
        for ch in ["Result:\n", "```", "json\n", '{"ok": true}\n', "```"]:
            f(ch)
        f.finish()

        streamed = "".join(d for k, d in events if k == "stream")
        self.assertEqual(streamed, 'Result:\n```json\n{"ok": true}\n```')
        self.assertFalse(any(k == "stream_code" for k, _ in events))

    def test_stream_filter_reset_on_none(self):
        events = []
        f = _StreamFilter(lambda kind, data: events.append((kind, data)))
        f("partial")
        f(None)
        f("fresh answer")
        f.finish()
        self.assertIn(("stream_reset", None), events)
        after_reset = "".join(d for k, d in events[events.index(("stream_reset", None)) + 1 :] if k == "stream")
        self.assertEqual(after_reset, "fresh answer")

    def test_anthropic_streams_deltas_and_preserves_usage(self):
        m = models.Anthropic("claude-sonnet-4-6", api_key="test-key")
        final_msg = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Hello world!")],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=40, cache_creation_input_tokens=0, output_tokens=5),
        )

        class _FakeStream:
            response = SimpleNamespace(headers={"x-magpie-model": "claude-served"})

            def __iter__(self):
                yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="thinking_delta", thinking="pondering..."))
                yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="Hello "))
                yield SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta", text="world!"))

            def get_final_message(self):
                return final_msg

        @contextmanager
        def _fake_stream_cm(**kwargs):
            yield _FakeStream()

        m._anthropic = SimpleNamespace(BadRequestError=Exception)
        m._client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=_fake_stream_cm)))

        deltas = []
        thinking = []
        reply = m("sys", [{"role": "user", "content": "hi"}], on_delta=deltas.append, on_thinking=thinking.append)
        self.assertEqual(thinking, [len("pondering...")])
        self.assertEqual(deltas, ["Hello ", "world!"])
        self.assertEqual(reply.text, "Hello world!")
        self.assertEqual(reply.usage, {"in": 50, "cached": 40, "out": 5})
        self.assertEqual(m.served, "claude-served")

    def test_openai_streams_deltas_and_usage(self):
        m = models.OpenAI("gpt-4o", api_key="test-key")
        chunks = [
            SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content="Hi ", tool_calls=None), finish_reason=None)]),
            SimpleNamespace(usage=None, choices=[SimpleNamespace(delta=SimpleNamespace(content="there!", tool_calls=None), finish_reason="stop")]),
            SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=20, completion_tokens=4, prompt_tokens_details=SimpleNamespace(cached_tokens=8)),
                choices=[],
            ),
        ]

        class _FakeRaw:
            headers = {"x-magpie-model": "gpt-served"}

            def parse(self):
                return iter(chunks)

        @contextmanager
        def _fake_create(**kwargs):
            self.assertTrue(kwargs.get("stream"))
            self.assertEqual(kwargs.get("stream_options"), {"include_usage": True})
            yield _FakeRaw()

        m._openai = SimpleNamespace(BadRequestError=Exception)
        m._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(with_streaming_response=SimpleNamespace(create=_fake_create)))
        )

        deltas = []
        reply = m("sys", [{"role": "user", "content": "hi"}], on_delta=deltas.append)
        self.assertEqual(deltas, ["Hi ", "there!"])
        self.assertEqual(reply.text, "Hi there!")
        self.assertEqual(reply.usage, {"in": 20, "cached": 8, "out": 4})
        self.assertEqual(m.served, "gpt-served")

    def test_openai_stream_omits_stop_fence_and_never_blanks_non_python_blocks(self):
        m = models.OpenAI.__new__(models.OpenAI)
        m.model = "gpt-5"
        m.effort = None
        m.stop = True
        m.cache_key = None
        m._cache_retention_ok = False
        m._max_completion_tokens = False
        m._stream_options_ok = True
        m.headers = {}
        m.served = None

        chunks = [
            SimpleNamespace(usage=None, choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(reasoning_content="plan", content=None, tool_calls=None))]),
            SimpleNamespace(usage=None, choices=[SimpleNamespace(finish_reason=None, delta=SimpleNamespace(content="Example:\n```bash\necho hi\n```\nDone.", tool_calls=None))]),
            SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=8, prompt_tokens_details=None), choices=[]),
        ]

        class _FakeRaw:
            headers = {}

            def parse(self):
                return iter(chunks)

        calls = []

        @contextmanager
        def _fake_create(**kwargs):
            calls.append(kwargs)
            self.assertNotIn("stop", kwargs)
            yield _FakeRaw()

        m._openai = SimpleNamespace(BadRequestError=Exception)
        m._client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(with_streaming_response=SimpleNamespace(create=_fake_create)))
        )

        deltas = []
        thinking = []
        reply = m("sys", [{"role": "user", "content": "hi"}], on_delta=deltas.append, on_thinking=thinking.append)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(None, deltas)
        self.assertEqual(thinking, [4])
        self.assertEqual(reply.text, "Example:\n```bash\necho hi\n```\nDone.")

    def test_agent_streams_when_model_supports_stream(self):
        class _StreamModel:
            supports_stream = True
            name = "fake/stream"
            window = 100_000

            def __call__(self, system, messages, on_delta=None):
                if on_delta is not None:
                    on_delta("Alpha ")
                    on_delta("Beta")
                return Reply("Alpha Beta", "Alpha Beta", {"in": 10, "out": 2})

        events = []
        with tempfile.TemporaryDirectory() as tmp:
            a = Agent(model=models.Mock([]), home=tmp, sandbox=False)
            a.model = _StreamModel()
            a.emit = lambda k, d: events.append((k, d))
            try:
                res = a.run("say alpha beta", learn=False)
                self.assertEqual(res.answer, "Alpha Beta")
                self.assertEqual("".join(d for k, d in events if k == "stream"), "Alpha Beta")
                self.assertIn(("stream_end", None), events)
                self.assertIn(("answer", "Alpha Beta"), events)
            finally:
                a.close()

    def test_rpc_ui_streaming_and_dual_copy(self):
        sent = []
        srv = mock.MagicMock(spec=LoopbackWsServer)
        srv.send.side_effect = sent.append
        ui = RpcUi(srv)

        ui.event("stream", "Hello ")
        ui.event("stream", "world!")
        ui.event("stream_end", None)
        ui.event("answer", "Hello world!")

        stream_msgs = [m["text"] for m in sent if m.get("type") == "stream"]
        self.assertEqual("".join(stream_msgs), "Hello world!")
        self.assertTrue(any(m.get("type") == "answer" and m.get("text") == "Hello world!" for m in sent))

        # RpcUi.copy sends BOTH WS copy (OSC 52) AND invokes _copy_to_clipboard (pbcopy/wl-copy/xclip)
        with mock.patch.object(cli, "_copy_to_clipboard", return_value="pbcopy") as mclip:
            via = ui.copy("answer text")
        self.assertEqual(via, "pbcopy")
        mclip.assert_called_once_with("answer text")
        self.assertTrue(any(m.get("type") == "copy" and m.get("text") == "answer text" for m in sent))

    def test_classic_tui_streaming_and_ctrl_y_binding(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            ui = Tui(Path(tmp), input=DummyInput(), output=DummyOutput(), console=Console(file=buf, force_terminal=False, width=80))
            # Verify c-y is bound on the main prompt bindings (not just confirm bar)
            kb = ui.bindings()
            keys = [tuple(str(k) for k in b.keys) for b in kb.bindings]
            self.assertTrue(any("c-y" in k or "Keys.ControlY" in k for k in keys), f"c-y missing from main bindings: {keys}")

            # Verify streaming lifecycle clears live display cleanly before final answer
            ui.event("stream", "Part 1 ")
            ui.event("stream", "Part 2")
            ui.event("stream_end", None)
            ui.event("answer", "Part 1 Part 2")
            self.assertIsNone(ui._stream_live)
            self.assertIsNone(ui._stream_text)
            self.assertIn("Part 1 Part 2", buf.getvalue())

    def test_nsh_host_mouse_default_and_opt_out(self):
        # Verify mouse is enabled by default and WAZA_NO_MOUSE=1 adds --no-mouse
        captured_cmds = []

        def _fake_popen(cmd, **kw):
            captured_cmds.append(list(cmd))
            raise OSError("stop before launch")

        dummy_agent = SimpleNamespace(emit=lambda *a: None, confirm=None, model=SimpleNamespace())
        dummy_ui = SimpleNamespace(permission="ask")
        with (
            mock.patch.object(nsh_host, "bundle_path", return_value=Path(__file__)),
            mock.patch.object(nsh_host, "find_host", return_value=Path("/usr/bin/true")),
            mock.patch.object(nsh_host, "_check_compatible", return_value=True),
            mock.patch("subprocess.Popen", side_effect=_fake_popen),
        ):
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WAZA_NO_MOUSE", None)
                os.environ.pop("WAZA_MOUSE", None)
                nsh_host.run_nsh_tui(dummy_agent, dummy_ui, auto_download=False)
            with mock.patch.dict(os.environ, {"WAZA_NO_MOUSE": "1"}, clear=False):
                nsh_host.run_nsh_tui(dummy_agent, dummy_ui, auto_download=False)

        self.assertEqual(len(captured_cmds), 2)
        self.assertNotIn("--no-mouse", captured_cmds[0])
        self.assertIn("--no-mouse", captured_cmds[1])

    def test_nsh_host_captures_stderr_and_filters_weak_glibc_warning(self):
        import io
        import subprocess

        class _TtyBuf(io.StringIO):
            def isatty(self):
                return True

        def _run_case(returncode, stderr_bytes, *, connected=True):
            seen_kwargs = []

            class _FakeProc:
                def __init__(self):
                    self.returncode = returncode
                    self.stderr = io.BytesIO(stderr_bytes)

                def wait(self, timeout=None):
                    return returncode

                def poll(self):
                    return returncode

                def terminate(self):
                    pass

                def kill(self):
                    pass

            def _fake_popen(cmd, **kw):
                seen_kwargs.append(kw)
                return _FakeProc()

            dummy_agent = SimpleNamespace(emit=lambda *a: None, confirm=None, model=SimpleNamespace())
            dummy_ui = SimpleNamespace(permission="ask")
            err_buf = io.StringIO()
            out_buf = _TtyBuf()
            with (
                mock.patch.object(nsh_host, "bundle_path", return_value=Path(__file__)),
                mock.patch.object(nsh_host, "find_host", return_value=Path("/usr/bin/true")),
                mock.patch.object(nsh_host, "_check_compatible", return_value=True),
                mock.patch("subprocess.Popen", side_effect=_fake_popen),
                mock.patch("waza.rpc.LoopbackWsServer.wait_connected", return_value=connected),
                mock.patch("waza.cli.chat", return_value=0),
                mock.patch("sys.stderr", err_buf),
                mock.patch("sys.stdout", out_buf),
            ):
                rc = nsh_host.run_nsh_tui(dummy_agent, dummy_ui, auto_download=False)
            return rc, seen_kwargs[0], err_buf.getvalue(), out_buf.getvalue()

        weak_line = b"/home/ubuntu/.cache/waza/nsh/v0.9.0/nsh-tui-host: /lib/x86_64-linux-gnu/libc.so.6: weak version `GLIBC_2.39' not found\n"

        # 1. Clean exit (rc=0) with weak-GLIBC warning: stderr captured, nothing leaked, main-screen probe line cleared.
        rc0, kw0, err0, out0 = _run_case(0, weak_line)
        self.assertEqual(rc0, 0)
        self.assertEqual(kw0.get("stderr"), subprocess.PIPE)
        self.assertEqual(err0, "")
        self.assertTrue(out0.endswith("\r\x1b[2K"))

        # 2. Non-zero exit (rc=1) with ONLY weak-GLIBC warning: filtered out, full terminal reset emitted.
        _, _, err1, out1 = _run_case(1, weak_line)
        self.assertEqual(err1, "")
        self.assertIn("\x1b[?1000l", out1)
        self.assertIn("\x1b[<u\x1b[?1049l\x1b[?25h", out1)

        # 3. Non-zero exit (rc=1) with weak-GLIBC + real error: weak warning stripped, real error printed.
        _, _, err2, _ = _run_case(1, weak_line + b"panic: fatal terminal error\n")
        self.assertNotIn("GLIBC_2.39", err2)
        self.assertIn("panic: fatal terminal error", err2)

    def test_nsh_host_mouse_motion_suppression_preserves_clicks_and_opt_outs(self):
        import io

        class _TtyBuf(io.StringIO):
            def isatty(self):
                return True

        class _FakeProc:
            returncode = 0

            def __init__(self):
                self.stderr = io.BytesIO(b"")

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        def _capture_stdout(env_patch):
            out_buf = _TtyBuf()
            dummy_agent = SimpleNamespace(emit=lambda *a: None, confirm=None, model=SimpleNamespace())
            dummy_ui = SimpleNamespace(permission="ask")
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch.object(nsh_host, "bundle_path", return_value=Path(__file__)),
                mock.patch.object(nsh_host, "find_host", return_value=Path("/usr/bin/true")),
                mock.patch.object(nsh_host, "_check_compatible", return_value=True),
                mock.patch("subprocess.Popen", return_value=_FakeProc()),
                mock.patch("waza.rpc.LoopbackWsServer.wait_connected", return_value=True),
                mock.patch("waza.cli.chat", return_value=0),
                mock.patch("sys.stdout", out_buf),
            ):
                nsh_host.run_nsh_tui(dummy_agent, dummy_ui, auto_download=False)
            return out_buf.getvalue()

        # Default disables 120Hz hover (?1003l) while explicitly re-arming clicks/drag (?1002h) + SGR (?1006h).
        default_out = _capture_stdout({"WAZA_NO_MOUSE": "", "WAZA_MOUSE": "", "WAZA_MOUSE_HOVER": ""})
        self.assertIn("\x1b[?1003l\x1b[?1002h\x1b[?1006h", default_out)
        # Opt-out via WAZA_MOUSE_HOVER=1 or WAZA_NO_MOUSE=1 skips writing the override.
        self.assertNotIn("\x1b[?1003l", _capture_stdout({"WAZA_MOUSE_HOVER": "1", "WAZA_NO_MOUSE": ""}))
        self.assertNotIn("\x1b[?1003l", _capture_stdout({"WAZA_NO_MOUSE": "1", "WAZA_MOUSE_HOVER": ""}))

    def test_core_review_regressions(self):
        import subprocess
        from waza import keys, sandbox, updater
        from waza._session import grep
        from waza.worker import WorkerSession

        # 1. WorkerSession._death handles subprocess.TimeoutExpired without NameError
        class _HangingProc:
            pid = 999999

            def __init__(self):
                self.calls = 0
                self.killed = False

            def wait(self, timeout=None):
                self.calls += 1
                if self.calls == 1 and timeout is not None:
                    raise subprocess.TimeoutExpired("python", timeout)
                return -9

            def kill(self):
                self.killed = True

        ws = WorkerSession.__new__(WorkerSession)
        ws._lifecycle_lock = __import__("threading").RLock()
        ws.proc = _HangingProc()
        ws.errlog = None
        with mock.patch("os.killpg"):
            msg = ws._death()
        self.assertIn("code -9", msg)

        # 2. bwrap_args protects git worktree .git pointer file and target gitdir config/hooks
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / "wt"
            gd = Path(td) / "main.git" / "worktrees" / "wt"
            wt.mkdir()
            (gd / "hooks").mkdir(parents=True)
            (gd / "config").write_text("[core]\n", encoding="utf-8")
            (wt / ".git").write_text(f"gitdir: {gd}\n", encoding="utf-8")
            args = sandbox.Policy(write=(wt,)).bwrap_args()
            ro_targets = [args[i + 1] for i in range(len(args) - 1) if args[i] == "--ro-bind"]
            self.assertIn(str(wt.resolve() / ".git"), ro_targets)
            self.assertIn(str(gd.resolve() / "config"), ro_targets)
            self.assertIn(str(gd.resolve() / "hooks"), ro_targets)

        # 3. Cross-provider OpenAI call normalizes Anthropic thinking blocks
        captured_msgs = []

        class _DummyRaw:
            headers: dict[str, str] = {}

            def parse(self):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
                    usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, prompt_tokens_details=None),
                )

        class _DummyRawApi:
            def create(self, **kw):
                captured_msgs.append(kw["messages"])
                return _DummyRaw()

        oa = models.OpenAI.__new__(models.OpenAI)
        oa.name = "gpt-5"
        oa.model = "gpt-5"
        oa.spec = "openai/gpt-5"
        oa.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(with_raw_response=_DummyRawApi())))
        oa.openai = SimpleNamespace(BadRequestError=RuntimeError)
        oa.effort = None
        oa.stop = True
        oa.cache_key = None
        oa._cache_retention_ok = False
        oa.max_tokens = None
        oa.headers = None
        oa.served = None
        oa.last_served_model = None
        oa._stream_max_tokens = None
        oa(
            "sys",
            [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": "sig"}, {"type": "text", "text": "hello"}]},
            ],
        )
        self.assertEqual(captured_msgs[0][-1]["content"], "hello")

        # 4. keys.credentials never fabricates LOCAL_KEY for SANDBOX_SERVICES & preserves custom api protocol
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(keys, "path", return_value=Path(td) / "keys.json"):
                keys._LOAD_CACHE = None
                try:
                    keys.save("e2b", None, None)
                    creds, src = keys.credentials("e2b")
                    self.assertEqual(creds, {})
                    self.assertIsNone(src)

                    keys.save("myclaude", "sk-1", "https://relay.example.com", api="anthropic")
                    keys.save("myclaude", "sk-2", "https://relay.example.com")
                    self.assertEqual(keys.saved("myclaude").get("api"), "anthropic")
                finally:
                    keys._LOAD_CACHE = None

        # 5. cli.update_cmd reports network errors even when cached latest exists
        with mock.patch.object(
            updater,
            "check_latest",
            return_value={
                "current": waza.__version__,
                "latest": waza.__version__,
                "has_update": False,
                "ahead": False,
                "method": "uv-tool",
                "command_display": "uv tool upgrade waza",
                "error": "offline",
            },
        ):
            warns = []
            fake_ui = SimpleNamespace(warn=warns.append, say=lambda *_: None, dim=lambda *_: None)
            rc = cli.update_cmd(fake_ui, "check")
            self.assertEqual(rc, 1)
            self.assertTrue(any("offline" in w for w in warns))

        # 6. grep matches $-anchored regex on CRLF files
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "crlf.txt"
            fp.write_bytes(b"alpha\r\nbeta\r\n")
            res = str(grep(r"alpha$", str(fp)))
            self.assertIn("alpha", res)
            self.assertNotIn("(no matches)", res)

        # 7. Post-compaction Agent.undo() strips only merged prompt and keeps compaction summary
        with tempfile.TemporaryDirectory() as td:
            a = Agent(model=models.Mock(["first", "summary note", "second reply"]), home=Path(td), sandbox=None, learn=False)
            try:
                a.run("initial task")
                a.compact()
                summary_before = a.messages[0]["content"]
                a.run("follow-up question")
                undone = a.undo()
                self.assertIsNotNone(undone)
                self.assertEqual(undone["prompt"], "follow-up question")
                self.assertEqual(len(a.messages), 1)
                self.assertEqual(a.messages[0]["content"], summary_before)
            finally:
                a.close()

        # 8. RpcUi disconnect/quit invokes _interrupt_main at most once on duplicate disconnect events
        srv = LoopbackWsServer()
        rui = RpcUi(srv)
        try:
            rui._busy = True
            with mock.patch.object(rui, "_interrupt_main") as imock:
                rui.handle_client_message({"type": "quit"})
                rui.handle_client_message({"type": "disconnected"})
                rui.handle_client_message({"type": "disconnected"})
            imock.assert_called_once()
        finally:
            srv.close()

    def test_version_consistency(self):
        root = Path(__file__).resolve().parents[1]
        v = waza.__version__
        self.assertRegex(v, r"^\d+\.\d+\.\d+")
        self.assertIn(f"## [{v}]", (root / "CHANGELOG.md").read_text(encoding="utf-8"))
        self.assertIn(f'id="v{v}"', (root / "site/changelog.html").read_text(encoding="utf-8"))
        self.assertIn(f"Changelog (v{v})", (root / "site/index.html").read_text(encoding="utf-8"))
        self.assertIn(f'"version": "{v}"', (root / "tui-nsh/nsh.json").read_text(encoding="utf-8"))
        app_tsx = (root / "tui-nsh/App.tsx").read_text(encoding="utf-8")
        self.assertIn(f'signal("{v}")', app_tsx)
        self.assertIn(f'version: "{v}"', app_tsx)
        self.assertIn(f"waza {v}", (root / "tui-nsh/App.test.tsx").read_text(encoding="utf-8"))
        self.assertIn(v, (root / "src/waza/nsh_tui/bundle.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
