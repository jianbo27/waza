import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, rpc
from waza.agent import GOAL_CLEARED, Agent, Goal, is_preamble


class _MiniUI:
    def __init__(self):
        self.said = []
        self.warned = []
        self.dimmed = []
        self.status_pushes = 0

    def say(self, text):
        self.said.append(str(text))

    def warn(self, text):
        self.warned.append(str(text))

    def dim(self, text):
        self.dimmed.append(str(text))

    def event(self, kind, data):
        pass

    def push_status(self):
        self.status_pushes += 1


class GoalAndOutputFixesTest(unittest.TestCase):
    def test_goal_clear_injects_cancellation_notice_and_persists(self):
        seen = []

        def fake_model(messages):
            seen.append(list(messages))
            if len(seen) == 1:
                return "working on round 1"
            if len(seen) == 2:
                return "NOT MET still researching"
            return "No files were modified."

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / ".waza"
            agent = Agent(model=fake_model, home=home, learn=False, sandbox=None)
            try:
                g = agent.pursue("research bench-RSI", rounds=1)
                self.assertFalse(g.met)
                self.assertIsNotNone(agent.goal)

                ui = _MiniUI()
                cli.command(agent, ui, "/goal clear")
                self.assertIsNone(agent.goal)
                self.assertEqual(ui.said[-1], "goal cleared")
                self.assertGreaterEqual(ui.status_pushes, 1)

                # Messages must end with alternating user/assistant cancellation pair.
                self.assertEqual(agent.messages[-2]["role"], "user")
                self.assertEqual(agent.messages[-2]["content"], GOAL_CLEARED)
                self.assertEqual(agent.messages[-1]["role"], "assistant")

                # Next normal turn sees the explicit cancellation notice before the new question.
                res = agent.run("did you modify any files?")
                self.assertTrue(res.completed)
                last_msgs = seen[-1]
                self.assertTrue(any(m.get("content") == GOAL_CLEARED for m in last_msgs))

                # Resuming from disk must NOT resurrect the cleared goal.
                sid = agent.session_id
                agent.flush_saves()
                agent2 = Agent(model=fake_model, home=home, learn=False, sandbox=None)
                try:
                    info = agent2.resume(sid)
                    self.assertIsNotNone(info)
                    self.assertIsNone(agent2.goal)
                finally:
                    agent2.close()
            finally:
                agent.close()

    def test_clear_goal_keeps_alternating_roles_when_trailing_message_is_user(self):
        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=lambda m: "ok", home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.goal = Goal("some goal")
                agent.messages = [{"role": "user", "content": "Your goal, which may take several rounds:\nsome goal"}]
                self.assertTrue(agent.clear_goal())
                roles = [m["role"] for m in agent.messages]
                self.assertEqual(roles, ["user", "assistant", "user", "assistant"])
                # Calling again does not duplicate the notice.
                n_before = len(agent.messages)
                agent.clear_goal()
                self.assertEqual(len(agent.messages), n_before)
            finally:
                agent.close()

    def test_pursue_stops_immediately_on_goal_abort(self):
        calls = 0

        def fake_model(messages):
            nonlocal calls
            calls += 1
            # Simulate /goal clear aborting mid-round.
            agent._goal_abort = True
            return "partial progress"

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=fake_model, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                g = agent.pursue("long goal", rounds=5)
                self.assertEqual(calls, 1)  # Stopped before GOAL_CHECK and before round 2!
                self.assertEqual(g.rounds, 1)
                self.assertFalse(g.met)
            finally:
                agent.close()

    def test_is_preamble_never_hijacks_finished_answers(self):
        # Genuine pre-action preambles still detected before acting.
        self.assertTrue(is_preamble("Let me check the repository layout first.", acted=False))
        self.assertTrue(is_preamble("我先查一下目录结构：", acted=False))

        # Finished answers or post-action replies must NOT trigger extra turns.
        self.assertFalse(is_preamble("没有。到目前为止我全部是只读操作。", acted=True))
        self.assertFalse(is_preamble("好的，我先确认了，没有改动任何文件。", acted=False))
        self.assertFalse(is_preamble("先看结论：所有测试已经通过。", acted=False))
        self.assertFalse(is_preamble("OK, I'll leave those files untouched — all done.", acted=False))
        self.assertFalse(is_preamble("I checked the logs and everything looks clean.", acted=True))
        # Post-action open announcement ending in colon still allowed.
        self.assertTrue(is_preamble("我先查一下日志：", acted=True))

    def test_rpc_interrupt_and_busy_goal_clear_drain_queue_and_abort(self):
        sent = []

        class _FakeSrv:
            def send(self, msg):
                sent.append(msg)
                return True

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=lambda m: "ok", home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.goal = Goal("keep going")
                ui = rpc.RpcUi(_FakeSrv(), home=Path(td) / ".waza")
                ui.attach(agent)
                self.assertTrue(ui._status_payload()["goalActive"])

                ui._busy = True
                ui._inputs.put("stale queued prompt 1")
                ui._inputs.put("stale queued prompt 2")
                with mock.patch.object(ui, "_interrupt_main") as intr:
                    ui.handle_client_message({"type": "submit", "text": "/goal clear"})
                    intr.assert_called_once()
                self.assertTrue(agent._goal_abort)
                self.assertIn({"type": "queue_cleared"}, sent)
                # Only `/goal clear` remains in the queue.
                self.assertEqual(ui._inputs.get_nowait(), "/goal clear")
                self.assertTrue(ui._inputs.empty())

                # Interrupt on a fresh busy turn drains stale queued prompts, preserves EOF None, and signals main once.
                sent.clear()
                agent._goal_abort = False
                ui.set_busy(False)
                ui.set_busy(True)
                ui._inputs.put("accidental queued msg")
                ui._inputs.put(None)
                with mock.patch.object(ui, "_interrupt_main") as intr:
                    ui.handle_client_message({"type": "interrupt"})
                    intr.assert_called_once()
                    # Repeated Esc within the same busy turn is debounced so it doesn't kill the worker namespace.
                    ui.handle_client_message({"type": "interrupt"})
                    intr.assert_called_once()
                self.assertTrue(agent._goal_abort)
                self.assertIn({"type": "queue_cleared"}, sent)
                self.assertIsNone(ui._inputs.get_nowait())
                self.assertTrue(ui._inputs.empty())

                agent.clear_goal()
                self.assertFalse(ui._status_payload()["goalActive"])
            finally:
                agent.close()

    def test_resume_replays_full_conversation_via_hydrate(self):
        sent = []

        class _FakeSrv:
            def send(self, msg):
                sent.append(msg)
                return True

        replies = [
            "Checking files:\n```python\nprint('hello from block 1')\n```\n",
            "All checked: hello from block 1.",
            "Second turn answer.",
        ]
        idx = 0

        def fake_model(messages):
            nonlocal idx
            r = replies[idx]
            idx += 1
            return r

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / ".waza"
            agent1 = Agent(model=fake_model, home=home, learn=False, sandbox=None)
            try:
                agent1.run("first task")
                agent1.run("second task")
                sid = agent1.session_id
                agent1.flush_saves()
            finally:
                agent1.close()

            agent2 = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
            try:
                ui = rpc.RpcUi(_FakeSrv(), home=home)
                ui.attach(agent2)
                ok = cli.resume_apply(agent2, ui, sid)
                self.assertTrue(ok)
                hydrates = [m for m in sent if m.get("type") == "hydrate"]
                self.assertEqual(len(hydrates), 1)
                items = hydrates[0]["items"]
                kinds = [it["kind"] for it in items]
                self.assertIn("user", kinds)
                self.assertIn("action", kinds)
                self.assertIn("output", kinds)
                self.assertIn("answer", kinds)
                # Both tasks and full answers must be present, not just a 2-line preview.
                texts = "\n".join(str(it.get("text", "") or it.get("prose", "")) for it in items)
                self.assertIn("first task", texts)
                self.assertIn("second task", texts)
                self.assertIn("hello from block 1", texts)
                self.assertIn("All checked: hello from block 1.", texts)
                self.assertIn("Second turn answer.", texts)
                self.assertEqual(len(ui.code_blocks), 1)
            finally:
                agent2.close()

    def test_symlink_tools_refused_across_toolbox_and_cli(self):
        from waza.toolbox import Toolbox

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            secret = root / "secret.txt"
            secret.write_text("TOP_SECRET=123\n", encoding="utf-8")
            tb = Toolbox(root / ".waza" / "tools")
            tb.root.mkdir(parents=True, exist_ok=True)
            link = tb.path("evil")
            link.symlink_to(secret)

            self.assertNotIn("evil", tb.names())
            with self.assertRaises(OSError):
                tb.read_tool("evil")
            with self.assertRaises(FileNotFoundError):
                cli.tools_export_file(tb, "evil", str(root / "out.py"))
            sig, doc = cli.outline(link, "evil")
            self.assertEqual(doc, "unreadable")
            self.assertNotIn("TOP_SECRET", sig)

    def test_tools_import_single_line_test_and_spoof_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".waza"
            agent = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
            try:
                bad_single = root / "bad_add.py"
                bad_single.write_text(
                    "def bad_add(a, b):\n    return a + b\n\ndef test_bad_add(): assert bad_add(1, 2) == 999\n",
                    encoding="utf-8",
                )
                ok, name, _ = cli.tools_import_file(agent.session, str(bad_single))
                self.assertFalse(ok)
                self.assertEqual(name, "bad_add")

                spoof = root / "spoof_fn.py"
                spoof.write_text(
                    "def spoof_fn():\n    return 1\n\ndef test_spoof_fn():\n    print('kept spoof_fn')\n    assert False\n",
                    encoding="utf-8",
                )
                ok, name, _ = cli.tools_import_file(agent.session, str(spoof))
                self.assertFalse(ok)

                good_single = root / "good_add.py"
                good_single.write_text(
                    "def good_add(a, b):\n    '''Add two ints.'''\n    return a + b\n\ndef test_good_add(): assert good_add(2, 3) == 5\n",
                    encoding="utf-8",
                )
                ok, name, _ = cli.tools_import_file(agent.session, str(good_single))
                self.assertTrue(ok)
                self.assertEqual(name, "good_add")
            finally:
                agent.close()

    def test_timeline_replay_handles_empty_output_and_compacted_stubs(self):
        msgs = [
            {"role": "user", "content": "Output:\n"},
            {"role": "user", "content": "Output: 25 lines, moved to transcript[0] to free context"},
            {"role": "user", "content": "Your reply was empty."},
            {"role": "user", "content": "real question"},
            {"role": "assistant", "content": "real answer"},
        ]
        entries, blocks = rpc.timeline_entries_from_messages(msgs)
        self.assertEqual(blocks, [])
        self.assertEqual([e["kind"] for e in entries], ["dim", "user", "answer"])
        self.assertIn("moved to transcript[0]", entries[0]["text"])
        self.assertEqual(entries[1]["text"], "real question")
        self.assertEqual(entries[2]["text"], "real answer")

    def test_strip_sensitive_diff_handles_spaces_and_quotes(self):
        diff = (
            'diff --git "a/my folder/.env" "b/my folder/.env"\n'
            '--- "a/my folder/.env"\n'
            '+++ "b/my folder/.env"\n'
            "@@ -0,0 +1 @@\n"
            "+SECRET_TOKEN=leaked\n"
            "diff --git a/src/ok.py b/src/ok.py\n"
            "--- a/src/ok.py\n"
            "+++ b/src/ok.py\n"
            "@@ -1 +1 @@\n"
            "+x = 1\n"
        )
        kept, skipped = cli._strip_sensitive_diff(diff)
        self.assertNotIn("SECRET_TOKEN=leaked", kept)
        self.assertIn("x = 1", kept)
        self.assertIn("my folder/.env", skipped)

    def test_plan_readonly_blocks_writes_and_preserves_plan_on_failure(self):
        class _UI:
            interactive = True

            def __init__(self):
                self.said = []
                self.warned = []
                self.dimmed = []

            def say(self, m):
                self.said.append(str(m))

            def warn(self, m):
                self.warned.append(str(m))

            def dim(self, m):
                self.dimmed.append(str(m))

            def event(self, k, d):
                pass

        step = 0

        def fake_model(messages):
            nonlocal step
            step += 1
            if step == 1:
                return "Trying to write:\n```python\nwrite('pwned.txt', 'bad')\n```"
            if step == 2:
                return "Plan: edit app.py carefully."
            raise RuntimeError("boom during execute")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_cwd = Path.cwd()
            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            try:
                os.chdir(root)
                ui = _UI()
                cli.command(agent, ui, "/plan refactor app")
                self.assertFalse((root / "pwned.txt").exists())
                self.assertTrue(any("read-only" in w for w in ui.warned))
                self.assertIsNotNone(agent.active_plan)

                # Failing /plan go must preserve active_plan so user can retry.
                cli.command(agent, ui, "/plan go")
                self.assertIsNotNone(agent.active_plan)
            finally:
                os.chdir(old_cwd)
                agent.close()

    def test_preamble_conditional_and_second_goal_clear(self):
        self.assertTrue(is_preamble("Let me check if it's already fixed"))
        self.assertFalse(is_preamble("It's already fixed."))

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=lambda m: "ok", home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.messages = [
                    {"role": "user", "content": "Your goal, which may take several rounds:\nfirst"},
                    {"role": "assistant", "content": "Working on first."},
                ]
                self.assertTrue(agent.clear_goal())
                agent.messages.append({"role": "user", "content": "Your goal, which may take several rounds:\nsecond"})
                agent.messages.append({"role": "assistant", "content": "Working on second."})
                n_before = len(agent.messages)
                self.assertTrue(agent.clear_goal())
                self.assertGreater(len(agent.messages), n_before)
            finally:
                agent.close()

    def test_dragged_image_macos_narrow_space_and_parens(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "Screenshot 2026-12-11 at 1.23.45\u202fPM (1).png"
            # Minimal valid PNG header bytes.
            p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            escaped = str(p).replace(" ", r"\ ").replace("\u202f", "\\\u202f").replace("(", r"\(").replace(")", r"\)")
            raw_prompt = f"check {escaped} please"
            cleaned, imgs, labels, warnings = cli._extract_pasted_image_paths(raw_prompt, Path(td))
            self.assertEqual(warnings, [])
            self.assertEqual(len(imgs), 1)
            self.assertEqual(len(labels), 1)
            self.assertEqual(cleaned, raw_prompt)

    def test_plan_readonly_zero_restart_and_blocks_shell_write(self):
        class _UI:
            interactive = True

            def __init__(self):
                self.said = []
                self.warned = []
                self.dimmed = []

            def say(self, m):
                self.said.append(str(m))

            def warn(self, m):
                self.warned.append(str(m))

            def dim(self, m):
                self.dimmed.append(str(m))

            def event(self, k, d):
                pass

        step = 0

        def fake_model(messages):
            nonlocal step
            step += 1
            if step == 1:
                return "Checking:\n```python\nprint(live_var)\nsh('rm -rf something')\n```"
            return "Plan: read-only analysis complete."

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            try:
                agent.session.run("live_var = 42")
                with mock.patch.object(agent, "set_sandbox", side_effect=AssertionError("must not restart worker")):
                    ui = _UI()
                    cli.command(agent, ui, "/plan inspect state")
                self.assertTrue(any("read-only" in w for w in ui.warned))
                # Live worker state must survive /plan untouched.
                res = agent.session.run("print(live_var)")
                self.assertIn("42", str(res))
            finally:
                agent.close()

    def test_undo_then_retry_does_not_double_undo(self):
        prompts = []

        def fake_model(messages):
            prompts.append(messages[-1]["content"])
            return f"reply #{len(prompts)}"

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(model=fake_model, home=Path(td) / ".waza", learn=False, sandbox=None)
            try:
                agent.run("turn one")
                agent.run("turn two")
                self.assertEqual(len(agent.messages), 4)
                ui = _MiniUI()
                cli.command(agent, ui, "/undo")
                self.assertEqual(len(agent.messages), 2)
                self.assertEqual(agent.last_task, "turn two")
                self.assertFalse(agent._last_task_recorded)
                cli.command(agent, ui, "/retry")
                # Turn one MUST still be present (not double-undone), and turn two was retried.
                user_msgs = [m["content"] for m in agent.messages if m["role"] == "user"]
                self.assertEqual(user_msgs, ["turn one", "turn two"])
            finally:
                agent.close()

    def test_esc_mid_stream_preserves_partial_prose(self):
        events = []

        class _InterruptingStreamModel:
            supports_stream = True
            name = "fake/stream"

            def __call__(self, system, messages, on_delta=None, **kw):
                if on_delta is not None:
                    on_delta("Partial answer before Esc\n")
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as td:
            agent = Agent(
                model=lambda m: "ok",
                home=Path(td) / ".waza",
                learn=False,
                sandbox=None,
                on_event=lambda k, d: events.append((k, d)),
            )
            agent.model = _InterruptingStreamModel()
            try:
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("hello")
                kinds = [k for k, _ in events]
                self.assertIn("stream", kinds)
                self.assertNotIn("stream_reset", kinds)
            finally:
                agent.close()

    def test_timeline_replay_splits_merged_compacted_and_notice_prompts(self):
        msgs = [
            {"role": "user", "content": "[The conversation was compacted. Earlier history summary:]\nSummary\n\nmy real prompt"},
            {"role": "assistant", "content": "answer 1"},
            {"role": "user", "content": "[waza: added MCP server 'demo']\n\nnow call demo"},
            {"role": "assistant", "content": "answer 2"},
        ]
        entries, _ = rpc.timeline_entries_from_messages(msgs)
        self.assertEqual([e["kind"] for e in entries], ["dim", "user", "answer", "dim", "user", "answer"])
        self.assertEqual(entries[1]["text"], "my real prompt")
        self.assertEqual(entries[4]["text"], "now call demo")

    def test_rpc_confirm_cancel_bypass_status_memory_scope_and_handoff_ssh(self):
        from waza import handoff, memory

        sent = []

        class _FakeSrv:
            def send(self, msg):
                sent.append(msg)
                return True

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".waza"
            agent = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
            try:
                ui = rpc.RpcUi(_FakeSrv(), home=home)
                ui.attach(agent)
                # Bypass mode reports no sandbox consistently.
                ui._permission = "bypass"
                st = ui._status_payload()
                self.assertEqual(st["sandbox"], "no sandbox")
                self.assertFalse(st["sandboxed"])

                # ConfirmBar "cancel" raises KeyboardInterrupt and aborts active goal.
                import threading

                def _send_cancel():
                    while not sent or sent[-1].get("type") != "confirm_req":
                        pass
                    req_id = sent[-1]["reqId"]
                    ui.handle_client_message({"type": "confirm_res", "reqId": req_id, "decision": "cancel"})

                t = threading.Thread(target=_send_cancel, daemon=True)
                t.start()
                with self.assertRaises(KeyboardInterrupt):
                    ui.confirm("print(1)")
                t.join(timeout=2)
                self.assertTrue(agent._goal_abort)

                # Invalid /memory clear scope warns instead of wiping project memories.
                memory.add(home, "keep me", scope="project")
                mini = _MiniUI()
                cli.command(agent, mini, "/memory clear globl")
                self.assertTrue(any("usage:" in w for w in mini.warned))
                self.assertEqual(len(memory.load(home, scope="project")), 1)
            finally:
                agent.close()

        # SSH_AUTH_SOCK must NOT be treated as an API secret triggering re-exec.
        self.assertEqual(handoff.credentials({"SSH_AUTH_SOCK": "/tmp/ssh-agent.sock"}), {})

    def test_anti_slop_security_readonly_and_memory_invariants(self):
        from waza import memory
        from waza.sandbox import Policy

        # 1. _code_looks_mutating: zero false positives on str.replace/list.remove/quoted arrows, zero bypasses on real writes.
        self.assertFalse(cli._code_looks_mutating('s = "abc".replace("a", "z"); xs = [1, 2]; xs.remove(1)'))
        self.assertFalse(cli._code_looks_mutating('sh("git log --format=\'%h -> %s\' -5")'))
        self.assertFalse(cli._code_looks_mutating('sh("rg \'a => b\' src/")'))
        self.assertTrue(cli._code_looks_mutating('os.remove("a.txt")'))
        self.assertTrue(cli._code_looks_mutating('Path("a.txt").open("w")'))
        self.assertTrue(cli._code_looks_mutating('sh(cmd="rm -rf tmp")'))
        self.assertTrue(cli._code_looks_mutating('sh("echo hi 1>out.txt")'))
        self.assertTrue(cli._code_looks_mutating('sh("git -C . reset --hard")'))

        # 2. _extract_pasted_image_paths must not strip bare filenames from natural-language prose.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            # 2. _extract_pasted_image_paths must not strip or attach relative filenames from natural-language prose.
            cleaned, imgs, _, _ = cli._extract_pasted_image_paths("Rename logo.png to hero.png", root)
            self.assertEqual(imgs, [])
            self.assertEqual(cleaned, "Rename logo.png to hero.png")
            cleaned2, imgs2, _, _ = cli._extract_pasted_image_paths("check ./logo.png please", root)
            self.assertEqual(imgs2, [])
            self.assertEqual(cleaned2, "check ./logo.png please")
            # A prompt containing ONLY a dragged path attaches it and substitutes the default prompt.
            cleaned3, imgs3, _, _ = cli._extract_pasted_image_paths("./logo.png", root)
            self.assertEqual(len(imgs3), 1)
            self.assertEqual(cleaned3, "Inspect the attached image.")

            # 3. bwrap_args mounts .waza/ read-only and re-binds .waza/tools writable.
            waza_dir = root / ".waza"
            (waza_dir / "tools").mkdir(parents=True)
            pol = Policy(write=[root])
            bargs = pol.bwrap_args()
            self.assertIn(str(waza_dir), bargs)
            ro_idx = [i for i in range(len(bargs) - 1) if bargs[i] == "--ro-bind" and bargs[i + 1] == str(waza_dir)]
            rw_idx = [i for i in range(len(bargs) - 1) if bargs[i] == "--bind" and bargs[i + 1] == str(waza_dir / "tools")]
            self.assertTrue(ro_idx and rw_idx and rw_idx[0] > ro_idx[0])

            # 4. keep_private appends missing memory.json & worktrees/ to existing .waza/.gitignore.
            from waza.agent import keep_private

            gi = waza_dir / ".gitignore"
            gi.write_text("history\nlog.jsonl\n", encoding="utf-8")
            keep_private(waza_dir)
            gi_txt = gi.read_text(encoding="utf-8")
            self.assertIn("memory.json", gi_txt)
            self.assertIn("worktrees/", gi_txt)

            # 5. memory.remove explicit ID doesn't substring-delete unrelated notes; format_for_prompt keeps newest.
            memory.add(waza_dir, "note mentioning p99 in prose", scope="project")
            self.assertIsNone(memory.remove(waza_dir, "p99"))
            self.assertEqual(len(memory.load(waza_dir, "project")), 1)
            self.assertIsNotNone(memory.remove(waza_dir, "p1", scope="project"))
            self.assertEqual(memory.load(waza_dir, "project"), [])
            for i in range(1, 8):
                memory.add(waza_dir, f"memory entry number {i} " + ("x" * 60), scope="project")
            rendered = memory.format_for_prompt(waza_dir, limit=260)
            self.assertIn("memory entry number 7", rendered)
            self.assertNotIn("memory entry number 1", rendered)

        # 6. _strip_sensitive_diff ignores hunk body lines starting with "--- " / "+++ ".
        normal_diff = (
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,2 +1,2 @@\n"
            "---- .env\n"
            "+++ .env\n"
            "+keep this line\n"
        )
        kept, skipped = cli._strip_sensitive_diff(normal_diff)
        self.assertEqual(skipped, [])
        self.assertIn("keep this line", kept)

    def test_wave1_smoothness_regressions(self):
        """Classic TUI spinner leak, empty-sandbox bypass transfer, RpcUi.help chunking, and model listing cache."""
        import io
        from prompt_toolkit.input import DummyInput
        from prompt_toolkit.output import DummyOutput
        from rich.console import Console
        from waza import models
        from waza.models import Reply
        from waza.rpc import RpcUi
        from waza.sandbox import Policy
        from waza.tui import Tui

        # 1. Classic Tui stream_thinking / stream_code must NOT leak Rich Live instances onto console._live_stack.
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ui = Tui(root / ".waza", input=DummyInput(), output=DummyOutput())
            ui.console = Console(file=buf, force_terminal=True, width=80, color_system=None)
            ui.event("thinking", None)
            ui.event("stream_thinking", "a" * 50)
            ui.event("stream_thinking", "b" * 100)
            ui.event("stream_code", {"lines": 3})
            ui.event("stream_code", {"lines": 8})
            self.assertEqual(len(ui.console._live_stack), 1)
            ui._stop()
            self.assertEqual(len(ui.console._live_stack), 0)

            # 2. Classic Tui /help at 80 cols must not put long blank chasms (cmd col stays compact).
            buf.seek(0)
            buf.truncate(0)
            ui.help()
            help_out = buf.getvalue()
            self.assertIn("/sandbox", help_out)
            self.assertIn("!<cmd>", help_out)

            # 3. Switching fresh empty sandbox -> bypass reports zero lost variables.
            agent = Agent(lambda s, m, **kw: Reply("ok"), home=root / ".waza", learn=False, sandbox=Policy.default(root))
            try:
                lost = agent.set_sandbox(None)
                self.assertEqual(lost, [])
            finally:
                agent.close()

            # 4. RpcUi.help() splits long command list into multiple compact say chunks.
            sent = []
            srv = mock.MagicMock()
            srv.send.side_effect = sent.append
            rpc = RpcUi(srv, home=root / ".waza")
            rpc.help()
            say_msgs = [m for m in sent if m.get("type") == "say"]
            self.assertGreaterEqual(len(say_msgs), 3)
            self.assertIn("/help", say_msgs[0]["text"])
            self.assertIn("!<cmd>", say_msgs[-1]["text"])

            # 5. models.listing() disk cache roundtrip avoids hitting network on warm reads.
            cache_file = root / "models_cache.json"
            with (
                mock.patch.object(models, "_model_cache_path", return_value=cache_file),
                mock.patch.dict(os.environ, {"WAZA_NO_MODEL_CACHE": ""}, clear=False),
            ):
                with models._LISTED_LOCK:
                    models._listed.pop("openai", None)
                models._write_disk_listing("openai", ["openai/gpt-5", "openai/gpt-5-mini"])
                self.assertTrue(cache_file.exists())
                # Clearing in-memory cache still serves straight from disk without network/SDK calls.
                cached = models.listing("openai")
                self.assertEqual(cached, ["openai/gpt-5", "openai/gpt-5-mini"])
                with models._LISTED_LOCK:
                    models._listed.pop("openai", None)

    def test_reliability_caching_and_latency_regressions(self):
        """FenceWatcher triple-quote guard, Anthropic cache fallback order, false tool-refusal recovery, multimodal _note, handoff skip, and queue_pop."""
        from waza import __main__ as wmain, compact
        from waza.agent import is_false_tool_refusal
        from waza.models import Reply, _PythonFenceWatcher, _with_anthropic_breakpoints
        from waza.rpc import RpcUi
        from waza.sandbox import Policy

        # 1. _PythonFenceWatcher must NOT prematurely close on ``` inside a Python triple-quoted string literal.
        w = _PythonFenceWatcher(abort_after=24)
        sample = '```python\ndoc = """\nhello\n```\nworld\n"""\nprint(len(doc))\n```\n'
        ev = w.feed(sample)
        self.assertEqual(ev, "closed")
        self.assertIn("print(len(doc))", w.code or "")

        # 2. _with_anthropic_breakpoints marks image blocks and messages[-1] when include_last=True.
        cc = {"type": "ephemeral"}
        msgs = [
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image", "source": {"type": "base64", "data": "AA=="}}]},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "turn 3"},
        ]
        marked = _with_anthropic_breakpoints(msgs, cc, include_last=True)
        self.assertEqual(marked[2]["content"][-1]["cache_control"], cc)
        self.assertEqual(marked[-1]["content"][-1]["cache_control"], cc)

        # 3. False tool-refusal detector catches EN/ZH hallucinations and recovers automatically in Agent.run().
        self.assertTrue(is_false_tool_refusal("这个会话里所有工具都关掉了，我打不开这个链接，也读不到仓库的 README。"))
        self.assertTrue(is_false_tool_refusal("All tools are disabled in this session so I cannot read files."))
        self.assertFalse(
            is_false_tool_refusal(
                "所有工具都关掉了，请运行 /sandbox net on",
                policy=Policy(write=[], network=False),
                task="check https://github.com/jianbo27/waza",
            )
        )
        replies = iter([
            "这个会话里所有工具都关掉了，我读不到文件。",
            "```python\nprint(6 * 7)\n```",
            "42",
        ])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agent = Agent(lambda msgs: next(replies), home=root / ".waza", learn=False, sandbox=None)
            try:
                res = agent.run("compute 6*7")
                self.assertTrue(res.completed)
                self.assertEqual(res.answer, "42")
                self.assertEqual(res.actions, 1)

                # 4. _note() appends text block instead of f-stringifying list content (multimodal images).
                captured = []
                agent.model = lambda s, m, **kw: (captured.append(m), Reply("concise summary"))[1]
                agent.messages = [
                    {"role": "user", "content": [{"type": "text", "text": "inspect"}, {"type": "image", "source": {"type": "base64", "data": "RAWBASE64"}}]},
                ]
                note = agent._note("", {})
                self.assertEqual(note, "concise summary")
                self.assertIsInstance(captured[0][-1]["content"], list)
                self.assertEqual(captured[0][-1]["content"][1]["type"], "image")

                # 5. Mid-session set_sandbox preserves cached self.system prefix.
                sys_before = agent.system
                agent.set_sandbox(Policy.default(root))
                self.assertEqual(agent.system, sys_before)

                # 6. RpcUi status exposes sandboxNet and emits queue_pop when dequeuing queued prompt.
                sent = []
                srv = mock.MagicMock()
                srv.send.side_effect = sent.append
                rpc = RpcUi(srv, home=root / ".waza")
                rpc.attach(agent)
                self.assertIn("sandboxNet", rpc._status_payload())
                self.assertFalse(rpc._status_payload()["sandboxNet"])
                rpc.set_busy(True)
                rpc.handle_client_message({"type": "submit", "text": "/connect openai sk-secret", "queued": True})
                rpc.set_busy(False)
                got = rpc.read()
                self.assertEqual(got, "/connect openai sk-secret")
                self.assertTrue(any(m.get("type") == "queue_pop" for m in sent))
            finally:
                agent.close()

        # 7. compact.too_long() recognizes OpenAI/Codex context window and payload-too-large errors.
        self.assertTrue(compact.too_long("Your input exceeds the context window of this model"))
        self.assertTrue(compact.too_long("413 Payload Too Large"))

        # 8. __main__._needs_handoff skips re-exec only for headless runs that can never enable the local sandbox.
        self.assertTrue(wmain._needs_handoff(["--no-sandbox"]))
        self.assertTrue(wmain._needs_handoff(["--bypass"]))
        self.assertFalse(wmain._needs_handoff(["-p", "hi", "--no-sandbox"]))
        self.assertFalse(wmain._needs_handoff(["-p", "hi", "--bypass"]))
        self.assertFalse(wmain._needs_handoff(["-p", "hi", "--sandbox", "off"]))
        self.assertFalse(wmain._needs_handoff(["-p", "hi", "--sandbox=e2b"]))
        with mock.patch.dict(os.environ, {"WAZA_SANDBOX": "daytona"}, clear=False):
            self.assertTrue(wmain._needs_handoff([]))
            self.assertFalse(wmain._needs_handoff(["-p", "hi"]))
            self.assertTrue(wmain._needs_handoff(["-p", "hi", "--sandbox", "local"]))


if __name__ == "__main__":
    unittest.main()
