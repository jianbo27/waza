import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, config, themes
from waza.cli import chat
from waza.models import Mock
from waza.tui import History, Picker, Tui, Waiting, code_preview, format_elapsed, masked, shimmer_text


def code(src):
    return f"```python\n{src}\n```"


class TuiTest(unittest.TestCase):
    def test_a_session_through_the_terminal_ui(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home, screen = Path(d), io.StringIO()
            ui = Tui(home, input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            agent = Agent(
                Mock([code("print(6 * 7)"), "It is **42**.", "NOTE"]),
                tools={},
                home=home,
                learn=False,
                confirm=ui.confirm,
                on_event=ui.event,
            )
            try:
                ui.attach(agent)
                keys.send_text("what is 6 * 7?\r")
                keys.send_text("y\r")  # run this block? [Y/n/a]
                keys.send_text("/compact\r/permission auto\r/clear\r")
                keys.send_text("\x04")  # Ctrl-D
                self.assertEqual(chat(agent, ui), 0)
            finally:
                agent.close()
            out = screen.getvalue()
            self.assertIn("print(6 * 7)", out)
            self.assertIn("⎿ 42", out)
            self.assertIn("It is 42.", out)
            self.assertIn("compacted the conversation", out)
            self.assertIn("permission: auto", out)
            self.assertEqual(out.count("Esc Enter new line"), 2)  # /clear: the banner again, on a clean screen
            self.assertIn("new conversation; variables and tools stay", out)
            bar = "".join(text for _, text in ui.toolbar())
            self.assertIn("context ", bar)
            self.assertTrue(bar.endswith("· auto"))
            self.assertIn("› what is 6 * 7?", out)  # what was typed, echoed on its band
            self.assertTrue((home / "history").exists())

    def test_the_model_sees_what_a_block_prints_after_making_a_tool(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home = Path(d)
            console = Console(file=io.StringIO(), force_terminal=True, width=100)  # spinners only run on a terminal
            ui = Tui(home, input=keys, output=DummyOutput(), console=console)
            make = 'def inc(x):\n    """x plus one."""\n    return x + 1\nmake_tool(inc, "assert inc(1) == 2")\nprint("after")'
            agent = Agent(Mock([code(make), "done"]), tools={}, home=home, learn=False, on_event=ui.event)
            try:
                ui.attach(agent)
                agent.run("make inc")
                seen = agent.model.requests[1][1][-1]["content"]
                self.assertIn("kept inc as a tool", seen)
                self.assertIn("after", seen)
                self.assertIs(sys.stdout, sys.__stdout__)
            finally:
                agent.close()

    def test_shift_tab_cycles_permission_modes(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            ui = Tui(Path(d), input=keys, output=DummyOutput(), console=Console(file=io.StringIO()))
            self.assertEqual(ui.permission, "ask")
            self.assertFalse(ui.always)
            keys.send_text("\x1b[Zgo\r")  # Shift+Tab: ask -> auto
            self.assertEqual(ui.read(), "go")
            self.assertEqual(ui.permission, "auto")
            self.assertTrue(ui.always)
            keys.send_text("\x1b[Znext\r")  # Shift+Tab: auto -> bypass
            self.assertEqual(ui.read(), "next")
            self.assertEqual(ui.permission, "bypass")
            self.assertTrue(ui.always)
            keys.send_text("\x1b[Zback\r")  # Shift+Tab: bypass -> ask
            self.assertEqual(ui.read(), "back")
            self.assertEqual(ui.permission, "ask")
            self.assertFalse(ui.always)

    def test_permission_bypass_picker_and_sandbox_toggle(self):
        from waza.sandbox import Policy, backend

        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home, screen = Path(d), io.StringIO()
            ui = Tui(home, input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            policy = Policy.default(home) if backend() else None
            agent = Agent(
                Mock([code("print(123)"), "123"]),
                tools={},
                home=home,
                learn=False,
                sandbox=policy,
                confirm=ui.confirm,
                on_event=ui.event,
            )
            ui.attach(agent)
            # Use interactive /permission picker to pick bypass, run a block without confirmation, then restore ask
            keys.send_text("/permission\rbypass\rrun it\r/permission ask\r\x04")
            self.assertEqual(chat(agent, ui), 0)
            out = screen.getvalue()
            self.assertIn("permission: bypass", out)
            self.assertIn("⎿ 123", out)
            self.assertIn("permission: ask", out)
            self.assertEqual(ui.permission, "ask")
            self.assertEqual(agent.policy, policy)  # sandbox restored cleanly when leaving bypass
            # Check toolbar renders bypass with alert style
            ui.permission = "bypass"
            bar_items = ui.toolbar()
            self.assertEqual(bar_items[-1], ("class:bar.alert", "bypass"))
            agent.close()

    def test_keys_typed_by_mistake_are_not_echoed(self):
        self.assertEqual(masked("/connect deepseek sk-ds-0123456789"), "/connect deepseek ••••••")
        self.assertEqual(masked("/connect sk-ant-api03-xyz"), "/connect ••••••")
        self.assertEqual(masked("/connect myllm http://127.0.0.1:9/v1"), "/connect myllm http://127.0.0.1:9/v1")
        self.assertEqual(masked("/model deepseek/x high"), "/model deepseek/x high")
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            ui = Tui(Path(d), input=keys, output=DummyOutput(), console=Console(file=io.StringIO()))
            keys.send_text("sk-hidden-0123456789\r")
            self.assertEqual(ui.secret("key › "), "sk-hidden-0123456789")
            self.assertNotIn("sk-hidden-0123456789", list(ui.ask.history.get_strings()))

    def test_key_lines_stay_out_of_the_history_file(self):
        with tempfile.TemporaryDirectory() as d:
            history = History(str(Path(d) / "history"))
            history.store_string("/connect deepseek sk-typed-by-mistake")
            history.store_string("hello")
            saved = (Path(d) / "history").read_text()
            self.assertIn("hello", saved)
            self.assertNotIn("sk-typed", saved)

    def test_python_code_blocks_fold_by_default_and_expand_on_demand(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home, screen = Path(d), io.StringIO()
            ui = Tui(home, input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            multi = "x = 1\ny = 2\nz = x + y\nprint(z)"
            agent = Agent(
                Mock([code(multi), "Result is 3."]),
                tools={},
                home=home,
                learn=False,
                confirm=ui.confirm,
                on_event=ui.event,
            )
            try:
                ui.attach(agent)
                # In ask mode, 'v' expands the collapsed block before confirming 'y', then /code commands toggle & inspect.
                keys.send_text("compute\r")
                keys.send_text("v\ry\r")
                keys.send_text("/code 1\r/code expand\r/code fold\r\x04")
                self.assertEqual(chat(agent, ui), 0)
            finally:
                agent.close()
            out = screen.getvalue()
            # Folded summary was shown first, then expanded panel showed the hidden inner line
            self.assertIn("▸ python #1 · x = 1", out)
            self.assertIn("4 lines · Ctrl-O expand", out)
            self.assertIn("▾ python #1 (4 lines)", out)
            self.assertIn("z = x + y", out)
            self.assertIn("code blocks: expanded", out)
            self.assertIn("code blocks: folded", out)
            self.assertTrue(ui.fold)

    def test_folded_multi_line_block_hides_body_until_expanded(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home, screen = Path(d), io.StringIO()
            ui = Tui(home, input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            multi = "def helper():\n    secret_body_line = 999\n    return secret_body_line\nprint(helper())"
            ui.event("action", code(multi))
            out = screen.getvalue()
            self.assertIn("▸ python #1 · def helper():", out)
            self.assertNotIn("secret_body_line", out)
            ui.show_code(1)
            self.assertIn("secret_body_line = 999", screen.getvalue())

    def test_ctrl_o_expands_without_duplicating_or_disabling_default_fold(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            screen = io.StringIO()
            ui = Tui(Path(d), input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
            self.assertTrue(ui.fold)
            ui.event("action", code("print('block_one')"))
            ui.event("action", code("print('block_two')"))
            # Default stays folded; neither body is printed yet
            self.assertNotIn("▾ python #2", screen.getvalue())
            # Press Ctrl-O once: expands #2, keeps default ui.fold == True
            keys.send_text("\x0fgo\r")
            self.assertEqual(ui.read(), "go")
            self.assertTrue(ui.fold)
            self.assertEqual(screen.getvalue().count("▾ python #2"), 1)
            # Press Ctrl-O again: expands #1 (not a duplicate of #2!)
            keys.send_text("\x0fagain\r")
            self.assertEqual(ui.read(), "again")
            self.assertEqual(screen.getvalue().count("▾ python #2"), 1)
            self.assertEqual(screen.getvalue().count("▾ python #1"), 1)
            # Press Ctrl-O a third time: informs user instead of duplicating
            keys.send_text("\x0fdone\r")
            self.assertEqual(ui.read(), "done")
            self.assertEqual(screen.getvalue().count("▾ python #2"), 1)
            self.assertIn("already expanded", screen.getvalue())
            # Ctrl-O also works right inside confirm() [Y/n/a/v]
            ui.permission = "ask"
            ui.event("action", code("print('confirm_me')"))
            keys.send_text("\x0fn\r")
            self.assertFalse(ui.confirm("print('confirm_me')"))
            self.assertIn("print('confirm_me')", screen.getvalue())

    def test_running_shimmer_renders_command_and_working_timer(self):
        buf = io.StringIO()
        c = Console(file=buf, width=100, color_system="truecolor", force_terminal=True)
        w = Waiting("Running", "python3 - print(6 * 7)", start=0.0, color_system="truecolor")
        c.print(w)
        rendered = buf.getvalue()
        self.assertIn("python3 - print(6 * 7)", rendered)
        self.assertIn("Working · ", rendered)
        self.assertIn("\x1b[", rendered)  # ANSI shimmer styles applied
        self.assertEqual(shimmer_text("Running", 0.5, None).plain, "Running")
        self.assertEqual(shimmer_text("Running", 0.5, "256").plain, "Running")
        self.assertEqual(shimmer_text("Running", 0.5, "standard").plain, "Running")
        self.assertEqual(format_elapsed(5), "5s")
        self.assertEqual(format_elapsed(65), "1m 5s")
        self.assertEqual(code_preview("# comment\n   print(  1 + 2  )\nnext_line()"), "print( 1 + 2 )")

    def test_all_curated_themes_render_cleanly(self):
        from rich.syntax import Syntax

        self.assertGreaterEqual(len(themes.THEMES), 8)
        for name, th in themes.THEMES.items():
            self.assertIsNotNone(th.pt_style())
            buf = io.StringIO()
            c = Console(file=buf, width=80, color_system="truecolor", force_terminal=True)
            c.print(Syntax("def f(x):\n    return x + 1", "python", theme=th.syntax, background_color="default"))
            c.print(Waiting("Running", "python3 - f(1)", start=0.0, color_system="truecolor", theme=th))
            self.assertIn("def", buf.getvalue(), name)
            self.assertEqual(shimmer_text("Running", 0.3, "256", theme=th).plain, "Running")

    def test_theme_command_picker_and_persistence(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as keys:
            home = Path(d)
            me = home / "me"
            me.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(me)}, clear=False):
                os.environ.pop("WAZA_THEME", None)
                config._CACHE = None
                screen = io.StringIO()
                ui = Tui(home, input=keys, output=DummyOutput(), console=Console(file=screen, width=100, color_system=None))
                agent = Agent(Mock(["ok"]), tools={}, home=home, learn=False, on_event=ui.event)
                ui.attach(agent)
                # Pick tokyo-night via interactive /theme picker, then switch directly to paper, then test unknown theme
                keys.send_text("/theme\rtokyo\r/theme paper\r/theme nope\r\x04")
                self.assertEqual(chat(agent, ui), 0)
                out = screen.getvalue()
                self.assertIn("theme: Tokyo Night (tokyo-night, dark)", out)
                self.assertIn("theme: Paper Light (paper, light)", out)
                self.assertIn("unknown theme 'nope'", out)
                self.assertEqual(ui.theme.name, "paper")
                saved = json.loads((me / ".config" / "waza" / "config.json").read_text())
                self.assertEqual(saved["theme"], "paper")
                # WAZA_THEME overrides saved config; invalid WAZA_THEME falls back safely to default
                with mock.patch.dict(os.environ, {"WAZA_THEME": "nord"}):
                    self.assertEqual(themes.chosen_name(), "nord")
                with mock.patch.dict(os.environ, {"WAZA_THEME": "nonexistent"}):
                    self.assertEqual(themes.chosen_name(), "default")
                agent.close()

    def test_input_latency_tuning_and_slash_completion_gating(self):
        from prompt_toolkit.completion import CompleteEvent
        from prompt_toolkit.document import Document

        with tempfile.TemporaryDirectory() as d, create_pipe_input() as pipe:
            ui = Tui(Path(d), input=pipe, output=DummyOutput(), console=Console(file=io.StringIO(), width=100, color_system=None))
            self.assertLessEqual(ui.prompt.app.ttimeoutlen, 0.1)
            self.assertLessEqual(ui.prompt.app.timeoutlen, 0.7)
            self.assertLessEqual(ui.prompt.app.max_render_postpone_time, 0.005)
            self.assertGreaterEqual(ui.prompt.reserve_space_for_menu, 4)
            self.assertFalse(ui._warmed)
            slash = ui.prompt.completer
            assert slash is not None
            self.assertEqual(list(slash.get_completions(Document("hello world"), CompleteEvent())), [])
            sb_comps = [c.text for c in slash.get_completions(Document("/sandbox "), CompleteEvent())]
            self.assertIn("net on", sb_comps)
            self.assertFalse(ui._warmed)

    def test_next_sentence_prediction_applies_on_tab_and_prefix(self):
        with tempfile.TemporaryDirectory() as d, create_pipe_input() as pipe:
            home = Path(d)
            ui = Tui(home, input=pipe, output=DummyOutput(), console=Console(file=io.StringIO(), width=80, color_system=None))
            # 1) Full prediction applied with Tab on empty prompt
            ui.set_prediction("帮我把结果整理成表格并保存")
            ph = ui._placeholder()
            self.assertIn("帮我把结果整理成表格并保存", ph[0][1])
            self.assertIn("Tab", ph[1][1])
            pipe.send_text("\t\r")
            got = ui.read()
            self.assertEqual(got, "帮我把结果整理成表格并保存")
            self.assertEqual(ui._prediction, "")

            # 2) Partial prefix typed, Tab completes the rest of the predicted sentence
            ui.set_prediction("run the full test suite")
            pipe.send_text("run the\t\r")
            got2 = ui.read()
            self.assertEqual(got2, "run the full test suite")

            # 3) Async start_predict populates prediction via custom predictor and clears stale seq
            done = __import__("threading").Event()

            def fake_predict(model, task, answer):
                done.set()
                return "继续帮我按领域分类"

            ui.predictor = fake_predict
            agent = Agent(Mock(["ok"]), tools={}, home=home, learn=False)
            ui.start_predict(agent, "通用", "这是第一版清单")
            self.assertTrue(done.wait(timeout=2.0))
            for _ in range(50):
                if ui._prediction:
                    break
                __import__("time").sleep(0.01)
            self.assertEqual(ui._prediction, "继续帮我按领域分类")
            agent.close()


class PickerTest(unittest.TestCase):
    OPTIONS = [
        {
            "title": "claude-opus-5-5",
            "value": "a/claude-opus-5-5",
            "group": "a",
            "levels": ["low", "high", "max"],
            "level": "high",
        },
        {"title": "qwen3.8-27b", "value": "b/qwen3.8-27b", "group": "b", "levels": None},
        {"title": "glm-5.3", "value": "b/glm-5.3", "group": "b", "levels": ["low", "high"], "level": "low"},
    ]

    def pick(self, typed, **kwargs):
        options = [dict(o) for o in self.OPTIONS]
        with create_pipe_input() as pipe:
            pipe.send_text(typed)
            return Picker("model", options, **kwargs).run(pipe, DummyOutput())

    def test_typing_filters_and_enter_takes(self):
        action, option = self.pick("qwen\r")
        self.assertEqual((action, option["value"]), ("take", "b/qwen3.8-27b"))

    def test_arrows_move_and_set_the_level(self):
        action, option = self.pick("\x1b[B\x1b[B\x1b[C\r")  # down twice, then one level up
        self.assertEqual((option["value"], option["level"]), ("b/glm-5.3", "high"))
        _, option = self.pick("\x1b[C\x1b[C\x1b[C\r", current="a/claude-opus-5-5")  # stops at the last level
        self.assertEqual(option["level"], "max")

    def test_more_keys_and_leaving(self):
        action, option = self.pick("\x18", keys={"c-x": "off"})
        self.assertEqual((action, option["value"]), ("off", "a/claude-opus-5-5"))
        self.assertIsNone(self.pick("\x03"))  # Ctrl-C leaves, as Esc does

    def test_rows_are_grouped_until_something_is_typed(self):
        picker = Picker("model", [dict(o) for o in self.OPTIONS])
        self.assertEqual([kind for kind, _ in picker.rows], ["group", "item", "group", "item", "item"])
        picker.search.text = "glm"
        self.assertEqual([o["value"] for o in picker.items], ["b/glm-5.3"])


if __name__ == "__main__":
    unittest.main()
