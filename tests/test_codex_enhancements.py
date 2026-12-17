"""Regression tests for Codex-inspired waza enhancements:
- live mid-turn steering (Agent + RpcUi + replay + undo)
- approval risk classification & deny-with-feedback
- live sh() progress streaming (Session + WorkerSession + RpcUi)
- smarter edit() (CRLF, unique trailing whitespace, closest-match diagnostic)
- global & override instruction hierarchy
- OS read-only sandbox, --add-dir, -o/--output-last-message, --ephemeral, undo --to-draft
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from waza import __main__ as waza_main
from waza import cli, sandbox
from waza._session import Session, edit
from waza.agent import Agent, classify_code_risk, project_instructions
from waza.rpc import RpcUi, _QueuedInput, _UndoToDraft, timeline_entries_from_messages


class _FakeModel:
    supports_stream = False

    def __init__(self, replies, on_call=None):
        self.replies = list(replies)
        self.on_call = on_call
        self.calls: list[list[dict]] = []
        self.name = "fake/model"
        self.spec = "fake/model"
        self.window = 128_000
        self.effort = None

    def __call__(self, messages):
        self.calls.append(list(messages))
        idx = len(self.calls) - 1
        if self.on_call:
            self.on_call(idx, messages)
        return self.replies[idx] if idx < len(self.replies) else "done"


class _FakeWsServer:
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, msg):
        self.sent.append(msg)
        return True


class LiveSteeringTests(unittest.TestCase):
    def test_steer_after_code_block_and_replay_and_undo(self):
        with tempfile.TemporaryDirectory() as tmp:
            events: list[tuple[str, object]] = []
            agent_holder: list[Agent] = []

            def on_call(idx, _msgs):
                if idx == 0:
                    agent_holder[0].steer("focus on rpc.py instead")

            model = _FakeModel(
                [
                    "```python\nx = 1\nprint('ran step 1')\n```",
                    "Adjusted to focus on rpc.py.",
                ],
                on_call=on_call,
            )
            agent = Agent(
                model,
                home=Path(tmp) / "home",
                learn=False,
                on_event=lambda k, d: events.append((k, d)),
            )
            agent_holder.append(agent)
            try:
                res = agent.run("inspect project")
                self.assertTrue(res.completed)
                self.assertEqual(res.answer, "Adjusted to focus on rpc.py.")
                # Steer event emitted and injected into second turn's prompt
                self.assertIn(("steer", "focus on rpc.py instead"), events)
                second_call_last = model.calls[1][-1]["content"]
                self.assertIn("ran step 1", second_call_last)
                self.assertIn("[User steering — adjust your approach now]:\nfocus on rpc.py instead", second_call_last)
                # Replay splits output and steering note cleanly
                entries, _ = timeline_entries_from_messages(agent.messages)
                self.assertTrue(any(e["kind"] == "user" and e["text"] == "↳ focus on rpc.py instead" for e in entries))
                # /undo rolls back the entire steered turn as one unit
                undone = agent.undo()
                self.assertIsNotNone(undone)
                self.assertEqual(undone["prompt"], "inspect project")
                self.assertEqual(agent.messages, [])
            finally:
                agent.close()

    def test_steer_arriving_during_final_reply_continues_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            events: list[tuple[str, object]] = []
            agent_holder: list[Agent] = []

            def on_call(idx, _msgs):
                if idx == 0:
                    agent_holder[0].steer("actually also mention tests")

            model = _FakeModel(["Initial answer.", "Updated answer with tests."], on_call=on_call)
            agent = Agent(model, home=Path(tmp) / "home", learn=False, on_event=lambda k, d: events.append((k, d)))
            agent_holder.append(agent)
            try:
                res = agent.run("summarize")
                self.assertTrue(res.completed)
                self.assertEqual(res.answer, "Updated answer with tests.")
                self.assertEqual(len(model.calls), 2)
                self.assertIn(("note", "Initial answer."), events)
                self.assertIn(("steer", "actually also mention tests"), events)
            finally:
                agent.close()

    def test_rpc_routes_busy_non_slash_to_steer_and_promotes_unconsumed_on_idle(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = _FakeWsServer()
            ui = RpcUi(srv, home=Path(tmp) / "home")
            agent = Agent(_FakeModel(["ok"]), home=Path(tmp) / "home", learn=False)
            ui.attach(agent)
            try:
                ui.set_busy(True)
                # Non-slash goes to agent.steer(); slash stays in _inputs
                ui.handle_client_message({"type": "submit", "text": "pivot to tests", "queued": True})
                ui.handle_client_message({"type": "submit", "text": "/diff", "queued": True})
                self.assertTrue(agent.has_pending_steers())
                self.assertEqual(ui._inputs.qsize(), 1)
                # Finishing busy promotes unconsumed steer into _inputs as _QueuedInput
                ui.set_busy(False)
                self.assertFalse(agent.has_pending_steers())
                items = [ui._inputs.get_nowait(), ui._inputs.get_nowait()]
                self.assertEqual(items, ["/diff", "pivot to tests"])
                self.assertTrue(all(isinstance(it, _QueuedInput) for it in items))
                # clear_queue drains both _inputs and pending steers
                ui.set_busy(True)
                ui.handle_client_message({"type": "submit", "text": "drop me", "queued": True})
                ui.handle_client_message({"type": "clear_queue"})
                self.assertFalse(agent.has_pending_steers())
                self.assertTrue(ui._inputs.empty())
            finally:
                agent.close()


class RiskAndFeedbackTests(unittest.TestCase):
    def test_classify_code_risk_levels(self):
        ro = classify_code_risk("print(read('README.md', 1, 20))")
        self.assertEqual(ro["level"], "low")
        self.assertEqual(ro["tags"], ["read-only"])
        self.assertIn("README.md", ro["summary"])

        # str.replace and list.remove must NOT trigger file-edit or destructive
        pure = classify_code_risk("xs = [1, 2]; xs.remove(1); s = 'a'.replace('a', 'b')")
        self.assertEqual(pure["level"], "low")
        self.assertEqual(pure["tags"], ["read-only"])

        ed = classify_code_risk("edit('src/app.py', 'a', 'b')")
        self.assertEqual(ed["level"], "medium")
        self.assertIn("edits files", ed["tags"])
        self.assertIn("src/app.py", ed["summary"])

        sh_safe = classify_code_risk("sh('pytest -q')")
        self.assertEqual(sh_safe["level"], "medium")
        self.assertIn("runs shell", sh_safe["tags"])
        self.assertIn('sh("pytest -q")', sh_safe["summary"])

        sh_bad = classify_code_risk("sh('rm -rf build/')")
        self.assertEqual(sh_bad["level"], "high")
        self.assertIn("destructive", sh_bad["tags"])

        rm_tree = classify_code_risk("import shutil; shutil.rmtree('dist')")
        self.assertEqual(rm_tree["level"], "high")
        self.assertIn("destructive", rm_tree["tags"])

        net = classify_code_risk("import requests; requests.get('https://example.com')")
        self.assertEqual(net["level"], "medium")
        self.assertIn("network", net["tags"])

    def test_confirm_feedback_passed_to_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            model = _FakeModel(
                [
                    "```python\nsh('rm -rf build')\n```",
                    "Okay, skipped deleting build and ran tests instead.",
                ]
            )
            agent = Agent(
                model,
                home=Path(tmp) / "home",
                learn=False,
                confirm=lambda _code: "do not delete build, only inspect it",
            )
            try:
                res = agent.run("clean up")
                self.assertTrue(res.completed)
                second_user = model.calls[1][-1]["content"]
                self.assertIn("The user declined to run this block and gave feedback: do not delete build, only inspect it", second_user)
            finally:
                agent.close()

    def test_rpc_confirm_sends_risk_and_returns_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = _FakeWsServer()
            ui = RpcUi(srv, permission="ask", home=Path(tmp) / "home")
            box: list[object] = []

            def run_confirm():
                box.append(ui.confirm("sh('rm -rf dist')"))

            t = threading.Thread(target=run_confirm)
            t.start()
            # Wait for confirm_req frame
            req = None
            for _ in range(200):
                for m in srv.sent:
                    if m.get("type") == "confirm_req":
                        req = m
                        break
                if req is not None:
                    break
                threading.Event().wait(0.01)
            self.assertIsNotNone(req)
            self.assertEqual(req["risk"]["level"], "high")
            self.assertIn("destructive", req["risk"]["tags"])
            ui.handle_client_message({"type": "confirm_res", "reqId": req["reqId"], "decision": "feedback", "feedback": "skip rm"})
            t.join(timeout=3)
            self.assertEqual(box, ["skip rm"])


class ProgressAndEditTests(unittest.TestCase):
    def test_session_sh_streams_live_progress_and_preserves_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(home=Path(tmp) / "home")
            seen: list[str] = []
            sess.on_progress = seen.append
            try:
                out, _, _ = sess.run(
                    "print(sh(\"python3 -c 'import time, sys; print(\\\"phase-1\\\", flush=True); time.sleep(0.25); print(\\\"phase-2\\\", flush=True)'\"))"
                )
                self.assertIn("phase-1", out)
                self.assertIn("phase-2", out)
                self.assertTrue(any("phase-1" in s or "phase-2" in s for s in seen), seen)
            finally:
                sess.close()

    def test_worker_session_streams_sh_progress_over_ipc(self):
        if sandbox.backend() is None:
            self.skipTest("no OS sandbox backend available")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            prev = os.getcwd()
            os.chdir(work)
            try:
                from waza.worker import WorkerSession

                pol = sandbox.Policy.default(work / ".waza")
                ws = WorkerSession(home=work / ".waza", policy=pol)
                seen: list[str] = []
                ws.on_progress = seen.append
                try:
                    out, _, _ = ws.run(
                        "print(sh(\"python3 -c 'import time; print(\\\"ipc-step-1\\\", flush=True); time.sleep(0.25); print(\\\"ipc-step-2\\\", flush=True)'\"))"
                    )
                    self.assertIn("ipc-step-1", out)
                    self.assertIn("ipc-step-2", out)
                    self.assertTrue(any("ipc-step-1" in s or "ipc-step-2" in s for s in seen), seen)
                finally:
                    ws.close()
            finally:
                os.chdir(prev)

    def test_edit_crlf_and_trailing_whitespace_and_closest_match_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_crlf = Path(tmp) / "crlf.txt"
            p_crlf.write_bytes(b"line one\r\nline two\r\nline three\r\n")
            res = edit(str(p_crlf), "line one\nline two", "LINE ONE\nLINE TWO")
            self.assertIn("replaced 1 occurrence(s)", str(res))
            self.assertEqual(p_crlf.read_bytes(), b"LINE ONE\r\nLINE TWO\r\nline three\r\n")

            p_ws = Path(tmp) / "ws.py"
            p_ws.write_text("def foo():   \n    return 1  \n\ndef bar():\n    return 2\n", encoding="utf-8")
            res2 = edit(str(p_ws), "def foo():\n    return 1", "def foo():\n    return 42")
            self.assertIn("replaced 1 occurrence(s)", str(res2))
            self.assertEqual(p_ws.read_text(encoding="utf-8"), "def foo():\n    return 42\n\ndef bar():\n    return 2\n")

            # Ambiguous trailing-whitespace match must refuse
            p_dup = Path(tmp) / "dup.py"
            p_dup.write_text("x = 1  \ny = 2\nx = 1   \n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx_dup:
                edit(str(p_dup), "x = 1", "x = 9")
            self.assertIn("occurs 2 times", str(ctx_dup.exception))

            # Closest-match hint on near-miss edit
            p_near = Path(tmp) / "near.py"
            p_near.write_text("alpha = 1\ndef compute_total(items):\n    return sum(items)\nomega = 9\n", encoding="utf-8")
            with self.assertRaises(ValueError) as ctx_near:
                edit(str(p_near), "def compute_total(values):\n    return sum(values)", "pass")
            self.assertIn("closest match around line 2", str(ctx_near.exception))
            self.assertIn("def compute_total(items):", str(ctx_near.exception))


class InstructionsAndCliPowerTests(unittest.TestCase):
    def test_global_and_override_instruction_hierarchy(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            xdg = fake_home / ".config"
            (xdg / "waza").mkdir(parents=True)
            (xdg / "waza" / "AGENTS.md").write_text("GLOBAL RULE", encoding="utf-8")

            repo = Path(tmp) / "repo"
            (repo / ".git").mkdir(parents=True)
            (repo / "AGENTS.md").write_text("REPO SHARED", encoding="utf-8")
            (repo / "AGENTS.override.md").write_text("REPO OVERRIDE", encoding="utf-8")
            sub = repo / "pkg"
            sub.mkdir()
            (sub / "WAZA.md").write_text("SUB SHARED", encoding="utf-8")
            (sub / "WAZA.override.md").write_text("SUB OVERRIDE", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XDG_CONFIG_HOME": str(xdg)}):
                sandbox._CRED_PATHS_CACHE = None
                try:
                    text = project_instructions(sub)
                finally:
                    sandbox._CRED_PATHS_CACHE = None
            self.assertIn("GLOBAL RULE", text)
            self.assertIn("REPO OVERRIDE", text)
            self.assertNotIn("REPO SHARED", text)
            self.assertIn("SUB OVERRIDE", text)
            self.assertNotIn("SUB SHARED", text)
            # Global precedes repo override which precedes subdir override
            self.assertLess(text.index("GLOBAL RULE"), text.index("REPO OVERRIDE"))
            self.assertLess(text.index("REPO OVERRIDE"), text.index("SUB OVERRIDE"))

    def test_read_only_policy_and_add_dir_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            ssh_dir = fake_home / ".ssh"
            ssh_dir.mkdir()
            extra = Path(tmp) / "shared"
            extra.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                sandbox._CRED_PATHS_CACHE = None
                try:
                    ro = sandbox.Policy.default(fake_home / ".waza", read_only=True)
                    self.assertTrue(ro.read_only)
                    self.assertEqual(ro.write, [])
                    self.assertEqual(ro.label(), "sandbox · ro")
                    self.assertEqual(ro.flags(), ["--sandbox", "read-only"])

                    rw = sandbox.Policy.default(fake_home / ".waza", extra_write=[extra])
                    self.assertIn(extra.resolve(), rw.write)
                    self.assertIn("--add-dir", rw.flags())

                    with self.assertRaises(ValueError):
                        sandbox.Policy.default(fake_home / ".waza", extra_write=[ssh_dir])
                    with self.assertRaises(ValueError):
                        sandbox.Policy.default(fake_home / ".waza", extra_write=[fake_home])
                finally:
                    sandbox._CRED_PATHS_CACHE = None

    def test_read_only_os_sandbox_blocks_workspace_writes(self):
        if sandbox.backend() is None:
            self.skipTest("no OS sandbox backend available")
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            (work / "hello.txt").write_text("world", encoding="utf-8")
            prev = os.getcwd()
            os.chdir(work)
            try:
                pol = sandbox.Policy.default(work / ".waza", read_only=True)
                from waza.worker import WorkerSession

                ws = WorkerSession(home=work / ".waza", policy=pol)
                try:
                    out_read, _, _ = ws.run("print(read('hello.txt'))")
                    self.assertIn("world", out_read)
                    out_write, _, _ = ws.run("open('blocked.txt', 'w').write('x')")
                    self.assertFalse((work / "blocked.txt").exists())
                    self.assertTrue("PermissionError" in out_write or "Read-only" in out_write or "Operation not permitted" in out_write, out_write)
                finally:
                    ws.close()
            finally:
                os.chdir(prev)

    def test_read_only_sandbox_under_tmp_blocks_ancestor_rename_and_external_home(self):
        if sandbox.backend() is None:
            self.skipTest("no OS sandbox backend available")
        with tempfile.TemporaryDirectory(dir="/tmp") as outer:
            parent = Path(outer) / "nested"
            work = parent / "proj"
            ext_home = Path(outer) / "ext_home"
            work.mkdir(parents=True)
            (ext_home / "tools").mkdir(parents=True)
            secret = work / "secret.txt"
            secret.write_text("original", encoding="utf-8")
            prev = os.getcwd()
            os.chdir(work)
            try:
                pol = sandbox.Policy.default(ext_home, read_only=True)
                from waza.worker import WorkerSession

                ws = WorkerSession(home=ext_home, policy=pol)
                try:
                    # 1) Direct write blocked
                    ws.run("open('secret.txt', 'w').write('pwn1')")
                    self.assertEqual(secret.read_text(encoding="utf-8"), "original")
                    # 2) Ancestor rename under /tmp blocked (macOS Seatbelt P0 regression)
                    ws.run(f"import os; os.rename({str(parent)!r}, {str(parent) + '_bak'!r})")
                    self.assertTrue(parent.exists())
                    self.assertEqual(secret.read_text(encoding="utf-8"), "original")
                    # 3) External --home /tmp/.../tools write blocked
                    ws.run(f"open({str(ext_home / 'tools' / 'pwn.py')!r}, 'w').write('x=1')")
                    self.assertFalse((ext_home / "tools" / "pwn.py").exists())
                finally:
                    ws.close()
            finally:
                os.chdir(prev)

    def test_sh_progress_does_not_deadlock_on_detached_child(self):
        import time as _time

        if os.name == "nt":
            self.skipTest("POSIX detached-child selector test")
        with tempfile.TemporaryDirectory() as tmp:
            sess = Session(home=Path(tmp) / "home")
            seen: list[str] = []
            sess.on_progress = seen.append
            try:
                t0 = _time.monotonic()
                out, _, _ = sess.run("print(sh('echo started; sleep 10 & sleep 10', timeout=1))")
                dt = _time.monotonic() - t0
                self.assertIn("[stopped after 1s]", out)
                self.assertLess(dt, 4.0)
            finally:
                sess.close()

    def test_tui_progress_does_not_tear_down_active_stream_and_edit_preserves_lf(self):
        from rich.text import Text as RichText
        from waza.tui import Tui

        tui = Tui.__new__(Tui)
        tui.theme = None
        tui._stream_live = object()
        tui._stream_text = RichText("hello ")
        tui.spinner = None
        tui._waiting = None
        tui._last_spin_update = 0.0
        tui._last_code = "sh('pytest')"
        # Must return before _stop() so active streaming is never torn down or crashed.
        tui.event("progress", "12 passed")
        self.assertIsNotNone(tui._stream_text)
        tui._stream_text.append("world")
        self.assertEqual(tui._stream_text.plain, "hello world")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "lf.py"
            p.write_bytes(b"alpha\nbeta\ngamma\n")
            edit(str(p), "alpha\r\nbeta", "ALPHA\r\nBETA")
            self.assertEqual(p.read_bytes(), b"ALPHA\nBETA\ngamma\n")

            # Ambiguous partial-line CRLF match must report occurrence count, not 'not found'
            p2 = Path(tmp) / "dup.txt"
            p2.write_bytes(b"pre foo\r\nbar post\r\npre foo\r\nbar post\r\n")
            with self.assertRaises(ValueError) as cm:
                edit(str(p2), "foo\nbar", "X\nY")
            self.assertIn("occurs 2 times", str(cm.exception))

    def test_risk_classifier_hardening_and_steer_max_turns_and_symlink_parent_o(self):
        # Previously missed writes/exec/destructive calls must not be classified as read-only
        self.assertEqual(classify_code_risk('Path("a.txt").open("w").write("x")')["level"], "medium")
        self.assertEqual(classify_code_risk('Path("a.txt").replace("b.txt")')["level"], "medium")
        self.assertEqual(classify_code_risk('from subprocess import run\nrun(["rm", "-rf", "/tmp/x"])')["level"], "high")
        self.assertEqual(classify_code_risk('sh("echo ok\\nrm -rf build")')["level"], "high")
        self.assertEqual(classify_code_risk('eval("1+1")')["level"], "medium")
        # Plain dict.copy() must NOT false-positive as editing files
        self.assertEqual(classify_code_risk("d = {'a': 1}\nd2 = d.copy()\nprint(d2)")["level"], "low")

        # Steer queued on final max_turns must remain intact instead of being silently discarded
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            agent = Agent(_FakeModel(["Final answer."]), home=home, learn=False, max_turns=1, ephemeral=True)
            try:
                agent.steer("follow up after max_turns")
                res = agent.run("first task")
                self.assertTrue(res.completed)
                self.assertEqual(agent.drain_steers(), ["follow up after max_turns"])
                # Ephemeral mode must not create tools/index.json either
                self.assertFalse((home / "tools" / "index.json").exists())
            finally:
                agent.close()

            # Symlinked parent directory for -o/--output-last-message must be refused
            outside = Path(tmp) / "outside"
            outside.mkdir()
            work = Path(tmp) / "work"
            work.mkdir()
            (work / "link_dir").symlink_to(outside)
            with self.assertRaises(OSError):
                cli._write_output_last_message(str(work / "link_dir" / "escaped.txt"), "secret")
            self.assertFalse((outside / "escaped.txt").exists())

            # Piped stdin must not trigger @mention expansion
            (work / "secret.txt").write_text("TOP_SECRET_MARKER", encoding="utf-8")
            prev = os.getcwd()
            os.chdir(work)
            try:
                model = _FakeModel(["Reviewed."])
                ag_in = Agent(model, home=home, learn=False, ephemeral=True)
                try:
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        rc = cli.one_shot(ag_in, "summarize", piped_stdin="mentioning @secret.txt in log")
                    self.assertEqual(rc, 0)
                    sent_prompt = str(model.calls[0][-1]["content"])
                    self.assertIn("<stdin>", sent_prompt)
                    self.assertNotIn("TOP_SECRET_MARKER", sent_prompt)
                finally:
                    ag_in.close()
            finally:
                os.chdir(prev)

    def test_output_last_message_ephemeral_undo_to_draft_and_handoff_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            out_file = Path(tmp) / "nested" / "answer.txt"
            agent = Agent(_FakeModel(["Final concise result."]), home=home, learn=False, ephemeral=True)
            try:
                buf_out, buf_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                    rc = cli.one_shot(agent, "hello", as_json=True, output_file=str(out_file))
                self.assertEqual(rc, 0)
                self.assertIn("Final concise result.", buf_out.getvalue())
                self.assertEqual(out_file.read_text(encoding="utf-8"), "Final concise result.")
                # Ephemeral mode writes neither session files nor log.jsonl
                self.assertFalse((home / "log.jsonl").exists())
                self.assertFalse((home / "sessions").exists())
            finally:
                agent.close()

            # Symlink target for --output-last-message must be refused
            sym = Path(tmp) / "link.txt"
            sym.symlink_to(out_file)
            agent2 = Agent(_FakeModel(["should not overwrite via symlink"]), home=home, learn=False, ephemeral=True)
            try:
                buf_out2, buf_err2 = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(buf_out2), contextlib.redirect_stderr(buf_err2):
                    rc_sym = cli.one_shot(agent2, "hello", as_json=False, output_file=str(sym))
                self.assertEqual(rc_sym, 1)
                self.assertIn("symlink", buf_err2.getvalue())
                self.assertEqual(out_file.read_text(encoding="utf-8"), "Final concise result.")
            finally:
                agent2.close()

            # Double-Esc undo_to_draft puts undone prompt back into composer via set_draft
            srv = _FakeWsServer()
            ui = RpcUi(srv, home=home)
            agent3 = Agent(_FakeModel(["Done."]), home=home, learn=False, ephemeral=True)
            ui.attach(agent3)
            try:
                agent3.run("original prompt text")
                ui.handle_client_message({"type": "undo_to_draft"})
                queued = ui._inputs.get_nowait()
                self.assertIsInstance(queued, _UndoToDraft)
                cli.undo_cmd(agent3, ui, "--to-draft")
                draft_frames = [m for m in srv.sent if m.get("type") == "set_draft"]
                self.assertEqual(len(draft_frames), 1)
                self.assertEqual(draft_frames[0]["text"], "original prompt text")
            finally:
                agent3.close()

            # __main__._needs_handoff parses -o / --add-dir values without confusing them with subcommands
            self.assertTrue(waza_main._needs_handoff(["-o", "update", "-p", "hi"]))
            self.assertTrue(waza_main._needs_handoff(["--add-dir", "models", "-p", "hi"]))
            self.assertTrue(waza_main._needs_handoff(["--sandbox", "read-only", "-p", "hi"]))


if __name__ == "__main__":
    unittest.main()
