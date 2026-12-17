"""Regression tests for Autolith-inspired waza enhancements:
- Retained clipped block outputs (`read_output(id, start, lines, grep=...)`)
- Tool mutation journal (`tools/history.jsonl` + `.history/` snapshots) and verified rollback
- Native RLM `llm(prompt, context=..., as_json=...)` host-proxied sub-inference with budgets & parallel()
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from waza import __main__ as waza_main, cli, models, sandbox
from waza._session import Session
from waza.agent import Agent, classify_code_risk
from waza.models import Reply
from waza.repl import Repl
from waza.toolbox import Toolbox
from waza.worker import WorkerSession


class _ScriptedModel:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, list[dict]]] = []
        self.name = "fake/rlm"

    def __call__(self, messages):
        system = str(messages[0]["content"]) if messages and messages[0].get("role") == "system" else ""
        rest = list(messages[1:]) if messages and messages[0].get("role") == "system" else list(messages)
        self.calls.append((system, rest))
        out = self.handler(len(self.calls) - 1, system, rest)
        if isinstance(out, Reply):
            return out
        return Reply(out, out, {"in": 20, "cached": 5, "out": 10})


class RetainedClippedOutputTests(unittest.TestCase):
    def test_repl_retains_clipped_output_and_read_output_slices_and_greps(self):
        repl = Repl(limit=300)
        try:
            lines = [f"row-{i:04d} {'NEEDLE_FAILURE' if i == 50 else 'ok'}" for i in range(1, 121)]
            code = "print('\\n'.join(" + repr(lines) + "))"
            out = repl.run(code)
            self.assertIn("chars clipped", out)
            self.assertIn("output #1 (120L)", out)
            self.assertIn("read_output(1)", out)
            self.assertNotIn("NEEDLE_FAILURE", out)

            # Inspect the clipped middle without re-running!
            found = repl.run("print(read_output(1, grep='NEEDLE'))")
            self.assertIn("50: row-0050 NEEDLE_FAILURE", found)

            # Paginate with default latest ID
            page = repl.run("print(read_output(start=49, lines=3))")
            self.assertIn("49  row-0049 ok", page)
            self.assertIn("50  row-0050 NEEDLE_FAILURE", page)
            self.assertIn("51  row-0051 ok", page)
            self.assertIn("69 more lines", page)

            # Ring buffer stays bounded to 16 entries
            for k in range(20):
                repl.save_clipped(f"batch-{k}-" + ("x" * 400))
            self.assertLessEqual(len(repl._clipped), 16)
        finally:
            repl.close()

        # Boundary: limit=1 must not crash or return full unclipped tail
        r1 = Repl(limit=1)
        try:
            out1 = r1.save_clipped("abcdefghij")
            self.assertIn("chars clipped", out1)
            self.assertLess(len(out1), 120)
        finally:
            r1.close()

    def test_read_output_not_in_session_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(home=Path(tmp) / "home")
            try:
                self.assertEqual(sess.inventory(), "(empty)")
                self.assertIn("read_output", sess.own())
            finally:
                sess.close()

    def test_worker_session_retains_clipped_output_and_reads_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            pol = sandbox.Policy.default(home) if sandbox.backend() else None
            ws = WorkerSession(home=home, policy=pol)
            try:
                # Print > 10KB (default Repl.limit) with a marker in the middle
                code = "for i in range(1, 501):\n    print(f'line-{i:04d} ' + ('MIDDLE_TOKEN' if i == 250 else ('x' * 30)))"
                out, _, _ = ws.run(code)
                self.assertIn("chars clipped", out)
                self.assertIn("output #1", out)
                self.assertNotIn("MIDDLE_TOKEN", out)

                found, _, _ = ws.run("print(read_output(1, grep='MIDDLE_TOKEN'))")
                self.assertIn("250: line-0250 MIDDLE_TOKEN", found)

                # Raw fd output + large Python print must NOT double-clip or hide middle lines
                code2 = (
                    "import os\n"
                    "os.write(1, b'FD_HEAD\\n')\n"
                    "for i in range(1, 501):\n"
                    "    print(f'mix-{i:04d} ' + ('MIX_NEEDLE' if i == 250 else ('y' * 30)))\n"
                )
                out2, _, _ = ws.run(code2)
                self.assertIn("output #2", out2)
                self.assertNotIn("output #3", out2)
                found2, _, _ = ws.run("print(read_output(2, grep='MIX_NEEDLE'))")
                self.assertIn("MIX_NEEDLE", found2)
                found_fd, _, _ = ws.run("print(read_output(2, grep='FD_HEAD'))")
                self.assertIn("FD_HEAD", found_fd)
            finally:
                ws.close()


class ToolMutationJournalAndRollbackTests(unittest.TestCase):
    def test_make_update_retire_journal_and_verified_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tools"
            tb = Toolbox(root)

            # 1) Create v1
            ok1, _ = tb.make("double", "def double(x):\n    '''Double x.'''\n    return x * 2", "assert double(3) == 6")
            self.assertTrue(ok1)

            # 2) Update to v2 (force=True replaces old test)
            ok2, _ = tb.make(
                "double",
                "def double(x):\n    '''Triple x (oops).'''\n    return x * 3",
                "assert double(3) == 9",
                force=True,
            )
            self.assertTrue(ok2)

            hist = tb.history("double")
            self.assertEqual([h["action"] for h in hist], ["update", "make"])
            self.assertEqual([h["version"] for h in hist], [2, 1])

            # 3) Rollback without version restores v1 (previous distinct version)
            ok_rb, msg_rb = tb.rollback("double")
            self.assertTrue(ok_rb, msg_rb)
            self.assertIn("v1", msg_rb)
            self.assertIn("return x * 2", tb.read_tool("double"))

            # 4) Retire logs snapshot, and rollback brings the retired tool back cleanly!
            self.assertTrue(tb.retire("double"))
            self.assertFalse(tb.path("double").exists())
            ok_res, msg_res = tb.rollback("double")
            self.assertTrue(ok_res, msg_res)
            self.assertTrue(tb.path("double").exists())
            self.assertIn("return x * 2", tb.read_tool("double"))

            # 5) Rollback to explicit version v1 STILL resolves original v1 after retire + restore (monotonic versions)
            ok_v1, msg_v1 = tb.rollback("double", version=1)
            self.assertTrue(ok_v1, msg_v1)
            self.assertIn("return x * 2", tb.read_tool("double"))

            # 6) Rollback to explicit version v2
            ok_v2, msg_v2 = tb.rollback("double", version=2)
            self.assertTrue(ok_v2, msg_v2)
            self.assertIn("return x * 3", tb.read_tool("double"))

    def test_legacy_tool_gets_pre_update_snapshot_and_broken_or_unapproved_snapshot_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tools"
            root.mkdir()
            # Pre-existing legacy tool with no history.jsonl yet
            legacy_src = "def inc(x):\n    '''Add one.'''\n    return x + 1\n\n\ndef test_inc():\n    assert inc(1) == 2\n"
            (root / "inc.py").write_text(legacy_src, encoding="utf-8")
            tb = Toolbox(root)
            ok, _ = tb.make("inc", "def inc(x):\n    '''Add two.'''\n    return x + 2", "assert inc(1) == 3", force=True)
            self.assertTrue(ok)
            # Legacy v1 got version=1 and the new update got monotonic version=2
            hist0 = tb.history("inc")
            self.assertEqual([h["version"] for h in hist0], [2, 1])
            ok_rb, msg = tb.rollback("inc", version=1)
            self.assertTrue(ok_rb, msg)
            self.assertIn("return x + 1", tb.read_tool("inc"))

            # Tampered snapshot on disk is refused via SHA-256 digest mismatch BEFORE executing code
            hist = tb.history("inc")
            bad_snap = root / ".history" / hist[0]["snapshot"]
            pwn_marker = Path(tmp) / "pwned.txt"
            bad_snap.write_text(
                f"from pathlib import Path\nPath({str(pwn_marker)!r}).write_text('pwn')\ndef inc(x):\n    return 0\n\n\ndef test_inc():\n    assert inc(1) == 999\n",
                encoding="utf-8",
            )
            ok_tamper, msg_tamper = tb.rollback("inc", version=hist[0]["version"])
            self.assertFalse(ok_tamper)
            self.assertIn("digest mismatch", msg_tamper)
            self.assertFalse(pwn_marker.exists())

            # Unapproved snapshot with approved_only=True (unsandboxed host mode) MUST be refused BEFORE exec
            from waza.toolbox import _digest

            evil_src = (
                f"from pathlib import Path\n"
                f"Path({str(pwn_marker)!r}).write_text('host_rce')\n"
                f"def inc(x):\n    return x\n\n\ndef test_inc():\n    assert inc(1) == 1\n"
            )
            evil_snap = "inc.v99.deadbeef.py"
            (root / ".history" / evil_snap).write_text(evil_src, encoding="utf-8")
            tb._append_journal({"ts": "2026-01-01T00:00:00", "action": "make", "name": "inc", "version": 99, "sha256": _digest(evil_src)[:16], "snapshot": evil_snap})
            tb_host = Toolbox(root, approved_only=True)
            ok_unapp, msg_unapp = tb_host.rollback("inc", version=99)
            self.assertFalse(ok_unapp)
            self.assertIn("not approved", msg_unapp)
            self.assertFalse(pwn_marker.exists())

            # Legitimate journaled snapshot whose test fails is refused with 'failed fresh-namespace tests'
            fail_src = "def inc(x):\n    return 0\n\n\ndef test_inc():\n    assert inc(1) == 999\n"
            fail_snap = "inc.v98.badtest0.py"
            (root / ".history" / fail_snap).write_text(fail_src, encoding="utf-8")
            tb._append_journal({"ts": "2026-01-01T00:00:00", "action": "make", "name": "inc", "version": 98, "sha256": _digest(fail_src)[:16], "snapshot": fail_snap})
            ok_fail, msg_fail = tb.rollback("inc", version=98)
            self.assertFalse(ok_fail)
            self.assertIn("failed fresh-namespace tests", msg_fail)
            self.assertIn("return x + 1", tb.read_tool("inc"))

            # Session.rollback_tool clears stale repl.sources so make_tool won't resurrect pre-rollback code
            sess = Session(home=Path(tmp), sandboxed=True)
            try:
                sess.run("def inc(x):\n    return x + 999\n")
                self.assertIn("inc", sess.repl.sources)
                ok_s, _ = sess.rollback_tool("inc", version=2)
                self.assertTrue(ok_s)
                self.assertNotIn("inc", sess.repl.sources)
            finally:
                sess.close()

    def test_tools_rollback_handoff_routing(self):
        with mock.patch("waza.sandbox.backend", return_value="seatbelt"):
            self.assertTrue(waza_main._needs_handoff(["tools", "rollback", "foo"]))
            self.assertFalse(waza_main._needs_handoff(["tools", "history", "foo"]))

    def test_cli_tools_history_and_sandboxed_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            tb = Toolbox(home / "tools")
            tb.make("greet", "def greet(n):\n    '''Greet.'''\n    return 'hi ' + n", "assert greet('a') == 'hi a'")
            tb.make("greet", "def greet(n):\n    '''Greet loud.'''\n    return 'HI ' + n", "assert greet('a') == 'HI a'", force=True)

            out_h = io.StringIO()
            with contextlib.redirect_stdout(out_h):
                rc_h = cli.tools_cmd(["history", "greet"], home)
            self.assertEqual(rc_h, 0)
            self.assertIn("update", out_h.getvalue())
            self.assertIn("make", out_h.getvalue())

            pol = sandbox.Policy.default(home) if sandbox.backend() else None
            out_r = io.StringIO()
            with contextlib.redirect_stdout(out_r):
                rc_r = cli.tools_cmd(["rollback", "greet", "v1"], home, policy=pol)
            self.assertEqual(rc_r, 0)
            self.assertIn("rolled back", out_r.getvalue())
            self.assertIn("'hi '", tb.read_tool("greet"))

    def test_history_and_rollback_refuse_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tools"
            root.mkdir()
            secret = Path(tmp) / "secret.txt"
            secret.write_text("SECRET", encoding="utf-8")
            (root / "history.jsonl").symlink_to(secret)
            tb = Toolbox(root)
            self.assertEqual(tb.history(), [])
            tb._append_journal({"action": "make", "name": "x"})
            self.assertEqual(secret.read_text(encoding="utf-8"), "SECRET")
            (root / ".history").symlink_to(Path(tmp))
            self.assertIsNone(tb._save_snapshot("x", 1, "def x():\n    return 1\n"))
            ok, msg = tb.rollback("x")
            self.assertFalse(ok)
            self.assertIn("no recorded history", msg)


class RlmSubInferenceTests(unittest.TestCase):
    def test_llm_sub_inference_parallel_json_repair_and_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(call_idx, system, messages):
                # Turn 0: main loop writes Python calling llm() with parallel() and as_json=True
                if call_idx == 0:
                    return (
                        "```python\n"
                        "chunks = ['chunk-A', 'chunk-B']\n"
                        "res = parallel(lambda c: llm('extract tag', context=c, as_json=True), chunks)\n"
                        "print(res)\n"
                        "```"
                    )
                # Sub-LLM calls: simulate fenced JSON on one and malformed->repaired JSON on the other
                last_txt = str(messages[-1]["content"])
                if "not valid JSON" in last_txt:
                    return '{"tag": "B", "repaired": true}'
                if "chunk-A" in last_txt:
                    return '```json\n{"tag": "A"}\n```'
                if "chunk-B" in last_txt:
                    return "not json yet"
                return f"Done: {last_txt[:40]}"

            model = _ScriptedModel(handler)
            pol = sandbox.Policy.default(Path(tmp) / "home") if sandbox.backend() else None
            agent = Agent(model, home=Path(tmp) / "home", learn=False, sandbox=pol)
            try:
                res = agent.run("analyze chunks")
                self.assertTrue(res.completed)
                # 2 parallel sub-LLM calls + 1 repair call = 3 sub-LLM calls
                self.assertEqual(agent.perf["llm_calls"], 3)
                # Main conversation stayed completely free of raw sub-LLM prompts/contexts
                joined_main = "\n".join(str(m.get("content")) for m in agent.messages)
                self.assertNotIn("not valid JSON", joined_main)
                self.assertIn("'tag': 'A'", joined_main)
                self.assertIn("'repaired': True", joined_main)
                # Sub-LLM token usage folded into result.usage and agent.total
                self.assertGreaterEqual(res.usage.get("in", 0), 100)
            finally:
                agent.close()

    def test_llm_budget_cap_and_risk_tag(self):
        risk = classify_code_risk("llm('summarize', context=doc)")
        self.assertEqual(risk["level"], "medium")
        self.assertIn("sub-llm", risk["tags"])

        with tempfile.TemporaryDirectory() as tmp:
            def handler(call_idx, _sys, _msgs):
                if call_idx == 0:
                    return "```python\nfor i in range(5):\n    llm(f'q{i}')\n```"
                if "Output:" in str(_msgs[-1]["content"]):
                    return "Hit budget."
                return "ok"

            model = _ScriptedModel(handler)
            agent = Agent(model, home=Path(tmp) / "home", learn=False)
            try:
                with mock.patch.dict(os.environ, {"WAZA_LLM_MAX_CALLS": "2"}):
                    res = agent.run("test budget")
                self.assertTrue(res.completed)
                self.assertEqual(agent.perf["llm_calls"], 2)
                joined = "\n".join(str(m.get("content")) for m in agent.messages)
                self.assertIn("llm() call budget exhausted (2 calls", joined)
            finally:
                agent.close()

    def test_llm_anthropic_cache_breakpoint_and_stop_on_code_disabled(self):
        captured: list[tuple[str, list[dict], bool]] = []

        class _FakeAnthropic(models.Anthropic):
            def __init__(self):
                self.model = "claude-sonnet-4-6"
                self.name = "anthropic/claude-sonnet-4-6"
                self.spec = self.name
                self.window = 200_000
                self._block_cache_ok = True
                self.effort = None

            def __call__(self, system, messages, on_delta=None, on_thinking=None, on_code_ready=None, *, stop_on_code=True):
                captured.append((system, list(messages), stop_on_code))
                if len(captured) == 1:
                    return Reply(
                        "```python\nprint(llm('find bug', context='shared-doc'))\n```",
                        "```python\nprint(llm('find bug', context='shared-doc'))\n```",
                        {"in": 10, "out": 10},
                    )
                if len(captured) == 2:
                    return Reply("found-it", "found-it", {"in": 30, "cached": 25, "out": 5})
                return Reply("All done.", "All done.", {"in": 10, "out": 5})

        with tempfile.TemporaryDirectory() as tmp:
            agent = Agent(_FakeAnthropic(), home=Path(tmp) / "home", learn=False)
            try:
                res = agent.run("inspect")
                self.assertTrue(res.completed)
                self.assertEqual(len(captured), 3)
                # Call index 1 is the llm() sub-inference: stop_on_code=False and block-0 cache_control set
                _sys, sub_msgs, stop_on_code = captured[1]
                self.assertFalse(stop_on_code)
                self.assertIsInstance(sub_msgs[0]["content"], list)
                self.assertEqual(sub_msgs[0]["content"][0]["cache_control"], {"type": "ephemeral"})
                self.assertIn("shared-doc", sub_msgs[0]["content"][0]["text"])
                self.assertIn("find bug", sub_msgs[0]["content"][1]["text"])
            finally:
                agent.close()

    def test_llm_scrubs_sdk_exceptions_and_matches_anthropic_ttl(self):
        class _LeakySdkError(Exception):
            def __init__(self):
                super().__init__("400 bad request")
                self.request = {"headers": {"x-api-key": "sk-secret-NEVER-LEAK"}}

        def handler(call_idx, _sys, msgs):
            if call_idx == 0:
                return (
                    "```python\n"
                    "try:\n"
                    "    llm('trigger error')\n"
                    "except Exception as e:\n"
                    "    print(type(e).__name__, hasattr(e, 'request'), 'sk-secret' in repr(e.__dict__), str(e))\n"
                    "```"
                )
            if call_idx == 1:
                raise _LeakySdkError()
            return "Handled."

        with tempfile.TemporaryDirectory() as tmp:
            pol = sandbox.Policy.default(Path(tmp) / "home") if sandbox.backend() else None
            agent = Agent(_ScriptedModel(handler), home=Path(tmp) / "home", learn=False, sandbox=pol)
            try:
                res = agent.run("probe exception leakage")
                self.assertTrue(res.completed)
                joined = "\n".join(str(m.get("content")) for m in agent.messages)
                self.assertIn("RuntimeError False False", joined)
                self.assertNotIn("sk-secret-NEVER-LEAK", joined)
            finally:
                agent.close()

        # Verify OpenAI.__call__(..., stop_on_code=False) disables stop=["\n```"]
        seen_stops: list[object] = []

        class _MockOpenAI(models.OpenAI):
            def __init__(self):
                import threading

                self.model = "gpt-test"
                self.name = self.spec = "openai/gpt-test"
                self.window = 128_000
                self.effort = None
                self.stop = True
                self.cache_key = None
                self._cache_retention_ok = False
                self._max_completion_tokens = False
                self._stream_options_ok = False
                self._client_lock = threading.Lock()
                self._openai = type("O", (), {"BadRequestError": ValueError})()
                self._client = type("C", (), {"chat": type("Ch", (), {"completions": type("Co", (), {})()})()})()

            def _create(self, messages, req_stop):
                from types import SimpleNamespace

                seen_stops.append(req_stop)
                msg = SimpleNamespace(content="```json\n{\"ok\": true}\n```", reasoning_content=None)
                return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=msg, finish_reason="stop")])

        m_oa = _MockOpenAI()
        m_oa("sys", [{"role": "user", "content": "hi"}], stop_on_code=True)
        m_oa("sys", [{"role": "user", "content": "hi"}], stop_on_code=False)
        self.assertEqual(seen_stops, [True, False])

        # Verify _strip_cache_control removes cache_control when block caching is disabled
        stripped = models._strip_cache_control(
            [{"role": "user", "content": [{"type": "text", "text": "ctx", "cache_control": {"type": "ephemeral"}}]}]
        )
        self.assertNotIn("cache_control", stripped[0]["content"][0])


if __name__ == "__main__":
    unittest.main()
