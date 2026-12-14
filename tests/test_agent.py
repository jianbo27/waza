import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent, Reply
from waza.agent import REFLECT, extract, make_swarm
from waza.models import Mock

ORDERS = [
    {"id": 1, "amount": 100, "status": "paid"},
    {"id": 2, "amount": 50, "status": "paid"},
    {"id": 3, "amount": 70, "status": "void"},
]


def get_orders():
    """All orders."""
    return [dict(o) for o in ORDERS]


def code(src):
    return f"```python\n{src}\n```"


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def agent(self, replies, **kw):
        return Agent(Mock(replies), tools={"get_orders": get_orders}, home=self.home, **kw)

    WORK = [  # the code of one kind of work: paid totals, with a mean on the side
        code("import statistics\norders = get_orders()\nlen(orders)"),
        code(
            'def paid_total(orders):\n    """Sum of paid order amounts."""\n'
            "    return sum(o['amount'] for o in orders if o['status'] == 'paid')\n"
            "paid_total(orders), statistics.mean(o['amount'] for o in orders)"
        ),
    ]
    KEEP = code(
        "make_tool(paid_total, \"assert paid_total([{'amount': 5, 'status': 'paid'}, {'amount': 7, 'status': 'void'}]) == 5\")"
    )

    def test_it_gets_better_with_use(self):
        # Session 1: two code actions. The first time this kind of work comes up, waza only remembers it.
        first = self.agent([*self.WORK, "The paid total is 150."])
        r1 = first.run("What is the total of paid orders?")
        self.assertEqual((r1.answer, r1.turns, r1.actions, r1.made), ("The paid total is 150.", 3, 2, []))
        self.assertEqual(len(first.model.requests), 3)  # no question about tools

        # Session 2: the same kind of work again. Now waza asks, naming the earlier task, and the model keeps a tool.
        second = self.agent([*self.WORK, "Still 150.", self.KEEP, "Kept it."])
        r2 = second.run("Paid total for the report?")
        self.assertEqual(r2.made, ["paid_total"])
        asked = REFLECT.format(earlier="What is the total of paid orders?")
        self.assertIn({"role": "user", "content": asked}, second.model.requests[-1][1])

        # Session 3: a fresh agent sees the tool in its prompt and finishes in one action, with no question.
        third = self.agent([code("submit(paid_total(get_orders()))")])
        self.assertIn("- paid_total(orders): Sum of paid order amounts.  [made, new]", third.system)
        r3 = third.run("Total of paid orders again, please.")
        self.assertEqual((r3.answer, r3.turns, r3.actions), (150, 1, 1))
        self.assertEqual(r3.used, ["paid_total"])
        self.assertEqual(len(third.model.requests), 1)
        stats = json.loads((self.home / "tools" / "index.json").read_text())
        self.assertEqual((stats["paid_total"]["uses"], stats["_tasks"]), (1, 3))

        log = [json.loads(line) for line in (self.home / "log.jsonl").read_text().splitlines()]
        self.assertEqual([row["actions"] for row in log], [2, 2, 1])
        self.assertEqual(log[2]["used"], ["paid_total"])

    def test_a_tool_like_one_already_made_is_turned_away(self):
        define = code(
            'def paid_total(orders):\n    """Sum of paid order amounts."""\n'
            "    return sum(o['amount'] for o in orders if o['status'] == 'paid')"
        )
        self.agent([define, self.KEEP, "Made."], learn=False).run("make it")
        same = code(
            'def total_paid(orders):\n    """Sum of the paid order amounts."""\n'
            "    return sum(o['amount'] for o in orders if o['status'] == 'paid')\n"
            'make_tool(total_paid, "assert total_paid([]) == 0")'
        )
        a = self.agent([same, "ok"], learn=False)
        a.run("again")
        said = a.model.requests[1][1][-1]["content"]
        self.assertIn("total_paid was not kept: paid_total(orders): Sum of paid order amounts. looks like the same thing", said)
        self.assertEqual(a.session.toolbox.names(), ["paid_total"])
        b = self.agent(
            [same.replace('"assert total_paid([]) == 0"', '"assert total_paid([]) == 0", new=True'), "ok"], learn=False
        )
        b.run("it is different")
        self.assertEqual(b.session.toolbox.names(), ["paid_total", "total_paid"])

    def test_output_goes_back_to_the_model(self):
        a = self.agent([code("print(len(get_orders()))"), "3 orders."])
        a.run("How many orders?")
        _, messages = a.model.requests[1]
        self.assertEqual(messages[-1], {"role": "user", "content": "Output:\n3"})

    def test_errors_go_back_and_the_model_can_recover(self):
        a = self.agent([code("get_orders()[10]"), code("submit(len(get_orders()))")], learn=False)
        r = a.run("count")
        self.assertEqual(r.answer, 3)
        self.assertIn("IndexError", a.model.requests[1][1][-1]["content"])

    def test_a_reply_without_code_is_the_answer(self):
        r = self.agent(["Hello."]).run("hi")
        self.assertEqual((r.answer, r.turns, r.actions, r.completed), ("Hello.", 1, 0, True))

    def test_namespace_and_conversation_persist_across_tasks(self):
        a = self.agent([code("n = 41"), "set.", code("submit(n + 1)")], learn=False)
        a.run("set n")
        self.assertEqual(a.run("n + 1?").answer, 42)
        roles = [m["role"] for m in a.messages]
        self.assertTrue(all(x != y for x, y in zip(roles, roles[1:], strict=False)), roles)

    def test_turn_cap(self):
        a = self.agent([code("1")] * 5 + ["ok"], max_turns=3, learn=False)
        r = a.run("loop")
        self.assertFalse(r.completed)
        self.assertEqual(r.turns, 3)
        a.run("next")  # the next task merges into the pending user turn instead of adding a second one
        roles = [m["role"] for m in a.messages]
        self.assertTrue(all(x != y for x, y in zip(roles, roles[1:], strict=False)), roles)

    def test_declined_blocks_do_not_run(self):
        ran = []
        a = Agent(Mock([code("record(1)"), "fine"]), tools={"record": ran.append}, home=self.home, confirm=lambda c: False)
        a.run("try")
        self.assertEqual(ran, [])
        self.assertIn("declined", a.model.requests[1][1][-1]["content"])

    def test_make_tool_needs_a_def(self):
        a = self.agent([code("f = lambda x: x\nmake_tool(f, 'assert f(1) == 1')"), "ok"], learn=False)
        a.run("try")
        self.assertIn("no source", a.model.requests[1][1][-1]["content"])
        self.assertEqual(a.session.toolbox.names(), [])

    def test_one_long_block_counts_as_work_too(self):
        long_block = code("import json\nimport math\nimport statistics\n" + "\n".join(f"v{i} = math.sqrt({i})" for i in range(9)))
        a = self.agent([long_block, "done"])
        r = a.run("long")
        self.assertEqual((r.actions, r.lines), (1, 12))
        self.assertEqual(len(a.model.requests), 2)  # the first time, no question
        b = self.agent([long_block, "done", "no"])
        b.run("long again")
        self.assertEqual(b.model.requests[-1][1][-1]["content"], REFLECT.format(earlier="long"))

    def test_work_that_doesn_t_recur_brings_no_question(self):
        self.agent([*self.WORK, "150."]).run("paid total")
        other = [
            code("import re\nimport csv\nimport difflib\nrows = list(csv.reader(['a,b']))"),
            code("re.findall('a', 'aa')"),
            "done",
        ]
        a = self.agent(other)
        a.run("something else")
        self.assertEqual(len(a.model.requests), 3)

    def test_no_question_after_one_short_block(self):
        a = self.agent([code("x = 1"), "done"])
        a.run("short")
        self.assertEqual(len(a.model.requests), 2)

    def test_no_reflection_when_learning_is_off_or_a_tool_was_made(self):
        a = self.agent([code("x = 1"), code("y = 2"), "done"], learn=False)
        a.run("two steps")
        self.assertEqual(len(a.model.requests), 3)

    def test_any_callable_is_a_model(self):
        seen = []

        def model(messages):
            seen.append(messages)
            return Reply("done") if len(seen) > 1 else code("2 + 2")

        r = Agent(model, tools={}, home=self.home).run("add")
        self.assertEqual(r.answer, "done")
        self.assertEqual(seen[0][0]["role"], "system")
        self.assertEqual(seen[1][-1]["content"], "Output:\n4")

    def test_an_empty_reply_is_retried_not_taken_as_the_answer(self):
        r = self.agent(["", "  ", "here"], learn=False).run("hi")
        self.assertEqual((r.answer, r.completed, r.turns), ("here", True, 3))
        r = self.agent([""] * 3, learn=False).run("hi")
        self.assertFalse(r.completed)

    def test_swarm_runs_sub_agents_in_parallel(self):
        script = self.home / "child.jsonl"
        script.write_text(json.dumps("child answer") + "\n" + json.dumps("done") + "\n")
        swarm = make_swarm(lambda: f"mock/{script}", lambda: self.home)
        self.assertEqual(swarm(["one", "two"]), ["child answer", "child answer"])
        with self.assertRaises(ValueError):
            swarm("one task as a string")
        with self.assertRaises(RuntimeError):
            make_swarm(lambda: None, lambda: self.home)(["x"])
        with mock.patch.dict(os.environ, {"WAZA_SWARM": "1"}), self.assertRaises(RuntimeError):
            swarm(["nested"])

    def test_extract_joins_python_blocks_only(self):
        text = "a\n```python\nx = 1\n```\nb\n```text\nnot code\n```\n```py\ny = 2\n```"
        self.assertEqual(extract(text), "x = 1\n\ny = 2")

    def test_a_failing_follow_up_keeps_the_answer(self):
        calls = []

        def model(messages):
            calls.append(1)
            if len(calls) == 1:
                return code("a = 1")
            if len(calls) == 2:
                return code("b = 2")
            if len(calls) == 3:
                return "the answer"
            raise RuntimeError("529 overloaded")

        r = Agent(model, tools={}, home=self.home).run("two steps")
        self.assertEqual((r.answer, r.completed), ("the answer", True))

    def test_a_cut_off_code_block_is_sent_again(self):
        a = self.agent([code("x = 1")[:-3] + "\nmore", code("submit(2)")], learn=False)
        r = a.run("go")
        self.assertEqual(r.answer, 2)
        self.assertIn("no closing fence", a.model.requests[1][1][-1]["content"])

    def test_waza_s_own_names_cannot_be_made_into_tools(self):
        a = self.agent(
            [code('def submit(x):\n    """No."""\n    return x\nmake_tool(submit, "assert submit(1) == 1")'), "ok"], learn=False
        )
        a.run("try")
        self.assertIn("one of waza's own names", a.model.requests[1][1][-1]["content"])

    def test_submitted_values_are_clipped_in_the_output(self):
        r = self.agent([code("submit(list(range(100000)))")], learn=False)
        events = []
        r.emit = lambda kind, data: events.append((kind, data))
        r.run("big")
        shown = [d for k, d in events if k == "output"][0]
        self.assertLess(len(shown), 11000)

    def test_sh_survives_odd_bytes_and_timeouts(self):
        from waza.agent import sh

        self.assertIn("\ufffd", sh("printf '\\377ok'"))
        self.assertIn("[stopped after 1s]", sh("echo started; sleep 5", timeout=1))

    def test_a_project_home_keeps_personal_files_out_of_git(self):
        project = self.home / "project" / ".waza"
        project.mkdir(parents=True)
        Agent(Mock([]), tools={}, home=project)
        self.assertIn("log.jsonl", (project / ".gitignore").read_text())


    def test_project_instructions_from_the_git_root_down(self):
        from waza.agent import project_instructions

        root = self.home / "repo"
        (root / ".git").mkdir(parents=True)
        (root / "AGENTS.md").write_text("Use tabs.")
        (root / "pkg").mkdir()
        (root / "pkg" / "CLAUDE.md").write_text("Tests live in t/.")
        (root / "pkg" / "AGENTS.md").write_text("Run make check.")
        text = project_instructions(root / "pkg")
        self.assertLess(text.index("Use tabs."), text.index("Run make check."))
        self.assertNotIn("Tests live in t/.", text)  # AGENTS.md wins over CLAUDE.md in the same directory
        a = Agent(Mock([]), tools={}, home=self.home, instructions=text)
        self.assertIn("Project instructions\n", a.system)
        self.assertIn("Run make check.", a.system)
        self.assertNotIn("Project instructions", Agent(Mock([]), tools={}, home=self.home).system)

    def test_the_prompt_states_the_block_time_limit(self):
        self.assertIn("A block stops after 42 seconds.", Agent(Mock([]), tools={}, home=self.home, timeout=42).system)

    def test_read_numbers_lines_and_edit_refuses_a_missing_or_ambiguous_match(self):
        from waza.agent import edit, read

        f = self.home / "a.py"
        f.write_text("x = 1\ny = 2\nx = 1\n")
        self.assertEqual(read(f), "1  x = 1\n2  y = 2\n3  x = 1")
        self.assertIn("[1 more lines; read(", read(f, 1, 2))
        with self.assertRaisesRegex(ValueError, "not found"):
            edit(f, "z = 3", "z = 4")
        with self.assertRaisesRegex(ValueError, "occurs 2 times, not 1"):
            edit(f, "x = 1", "x = 9")
        self.assertIn("the first on line 2", edit(f, "y = 2", "y = 3"))
        crlf = self.home / "w.txt"
        crlf.write_bytes(b"a = 1\r\nb = 2\r\nb = 2x\r\n")
        self.assertIn("the first on line 3", edit(crlf, "b = 2x", "b = 3"))
        self.assertEqual(crlf.read_bytes(), b"a = 1\r\nb = 2\r\nb = 3\r\n")
        self.assertEqual(read(crlf), "1  a = 1\n2  b = 2\n3  b = 3")
        self.assertIn("replaced 2", edit(f, "x = 1", "x = 0", count=0))
        self.assertEqual(f.read_text(), "x = 0\ny = 3\nx = 0\n")

    def test_read_handles_edge_cases_and_large_offsets(self):
        from waza.agent import read

        empty = self.home / "empty.txt"
        empty.write_bytes(b"")
        self.assertEqual(read(empty), "")

        no_nl = self.home / "no_nl.txt"
        no_nl.write_bytes(b"alpha\r\nbeta\x80gamma\nlast")
        self.assertEqual(read(no_nl), "1  alpha\n2  beta\ufffdgamma\n3  last")
        self.assertEqual(read(no_nl, start=2, lines=1), f"2  beta\ufffdgamma\n[1 more lines; read({no_nl!r}, 3) for the next ones]")
        self.assertEqual(read(no_nl, start=10, lines=5), "")
        self.assertEqual(read(no_nl, start=1, lines=0), f"\n[3 more lines; read({no_nl!r}, 1) for the next ones]")

        # Spans past the 1 MiB chunk boundary
        big = self.home / "big.txt"
        big.write_bytes(b"".join(f"row-{i:06d}-{'x' * 50}\n".encode() for i in range(25_000)))
        mid = read(big, start=20_000, lines=2)
        self.assertIn("20000  row-019999-", mid)
        self.assertIn("20001  row-020000-", mid)
        self.assertIn("[4999 more lines;", mid)

    def test_only_the_first_block_runs_and_the_rest_is_dropped(self):
        reply = code("x = 1") + "\nOutput:\nmade up\n" + code("x = 2")
        a = self.agent([reply, "set."], learn=False)
        a.run("set x")
        self.assertEqual(a.session.repl.ns["x"], 1)
        self.assertEqual(a.messages[1]["content"], code("x = 1"))
        self.assertIn("Only your first ```python block ran", a.messages[2]["content"])

    def test_a_tool_call_in_another_format_is_not_the_answer(self):
        a = self.agent(['<\uff5cDSML\uff5c invoke name="sh">ls</\uff5cDSML\uff5c>', code("submit(3)")], learn=False)
        self.assertEqual(a.run("count").answer, 3)
        self.assertIn("That tool call didn't run", a.model.requests[1][1][-1]["content"])

    def test_a_headless_run_asks_once_whether_a_reply_without_code_ends_the_task(self):
        replies = [code("x = 1"), "Next I'll set y.", code("y = 2"), "x and y are set.", "done"]
        a = Agent(Mock(replies), tools={}, home=self.home, learn=False, check_done=True)
        r = a.run("set x and y")
        self.assertEqual((r.answer, a.session.repl.ns["y"]), ("x and y are set.", 2))
        asked = [m["content"] for m in a.messages if m["role"] == "user"]
        self.assertEqual(sum("Is the task finished" in m for m in asked), 2)
        b = Agent(Mock(["I'll start by looking around.", code("submit('looked')")]), tools={}, home=self.home, check_done=True)
        self.assertEqual(b.run("look around").answer, "looked")  # a first reply that only announces work isn't the end
        c = Agent(Mock(["Hello.", "done"]), tools={}, home=self.home, learn=False, check_done=True)
        self.assertEqual(c.run("hi").answer, "Hello.")

    def test_native_tool_calls_run_as_python_calls(self):
        from waza.agent import translate_call

        names = {"sh", "read"}
        dsml = '<\uff5c\u200dDSML\uff5c invoke name="sh">\n<\uff5c\u200dDSML\uff5c parameter name="cmd" string="true">ls -la</\uff5c\u200dDSML\uff5c parameter>\n</\uff5c\u200dDSML\uff5c invoke>'
        self.assertEqual(translate_call(dsml, names), "sh(cmd='ls -la')")
        qwen = "<tool_call>\n<function=read>\n<parameter=path>\na.py\n</parameter>\n<parameter=start>\n10\n</parameter>\n</function>\n</tool_call>"
        self.assertEqual(translate_call(qwen, names), "read(path='a.py', start=10)")
        json_call = '<tool_call>{"name": "sh", "arguments": {"cmd": "pwd", "timeout": 30}}</tool_call>'
        self.assertEqual(translate_call(json_call, names), "sh(cmd='pwd', timeout=30)")
        self.assertIsNone(translate_call('<tool_call>{"name": "bash", "arguments": {"cmd": "pwd"}}</tool_call>', names))

        a = Agent(Mock([dsml.replace("ls -la", "echo hi"), "said hi"]), home=self.home, learn=False)
        self.assertEqual(a.run("say hi").answer, "said hi")
        seen = a.model.requests[1][1][-1]["content"]
        self.assertTrue(seen.startswith("Output:\nhi"))
        self.assertIn("ran as the Python call sh(cmd='echo hi')", seen)

    def test_a_checked_answer_survives_verification_and_a_wordy_done(self):
        replies = [code("x = 42"), "42", code("assert x == 42"), "Yes, done."]
        r = Agent(Mock(replies), tools={}, home=self.home, learn=False, check_done=True).run("x?")
        self.assertEqual(r.answer, "42")
        capped = Agent(Mock([code("x = 1"), "1"]), tools={}, home=self.home, learn=False, check_done=True, max_turns=2)
        self.assertEqual((capped.run("x?").answer, True), ("1", True))  # out of turns while confirming

    def test_markup_inside_a_fence_or_mid_line_is_not_a_tool_call(self):
        from waza.agent import foreign_call

        self.assertFalse(foreign_call('Use this:\n```json\n{"tool_calls": []}\n<invoke name="x">\n```'))
        self.assertFalse(foreign_call("Wrap calls in an <invoke> tag."))
        self.assertTrue(foreign_call('<invoke name="sh">'))
        r = self.agent(["The format is:\n```xml\n<invoke name=\"sh\"></invoke>\n```\nThat's all."], learn=False).run("format?")
        self.assertTrue(r.answer.startswith("The format is:"))

    def test_dropped_blocks_leave_provider_content_too(self):
        two = code("x = 1") + "\nOutput:\nmade up\n" + code("x = 2")
        blocks = [{"type": "thinking", "thinking": "hm", "signature": "s"}, {"type": "text", "text": two}]
        replies = [Reply(two, blocks), Reply("ok", "ok")]
        a = Agent(lambda messages: replies.pop(0), tools={}, home=self.home, learn=False)
        a.run("go")
        self.assertEqual(a.messages[1]["content"], [blocks[0], {"type": "text", "text": code("x = 1")}])

    def test_an_interrupted_task_is_still_logged(self):
        def model(messages):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            Agent(model, tools={}, home=self.home).run("stop me")
        row = json.loads((self.home / "log.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["task"], row["completed"]), ("stop me", False))

    def test_interactive_preamble_only_reply_auto_continues(self):
        from waza.agent import is_preamble

        # Chinese & English "about to act" commentary without code blocks should auto-continue.
        zh_preamble = (
            "我先核对会议城市与官方议程，再按“通用但值得专程聊”的标准筛第一版：优先选有新问题/新方法、"
            "现场能讨论出东西、且不只靠名气的热门 poster；同时避开时间冲突。"
        )
        self.assertTrue(is_preamble(zh_preamble))
        self.assertTrue(is_preamble("I'll first check the schedule and pull the poster list."))
        self.assertTrue(is_preamble("Let me inspect the repository layout."))
        # Clarifying questions, user prompts, sandbox hints, and real answers must NOT trigger nudging.
        self.assertFalse(is_preamble("你也可以顺手告诉我你的方向；没有的话，我先给你一版通用 shortlist。"))
        self.assertFalse(is_preamble("你想看哪个方向的论文？"))
        self.assertFalse(is_preamble("I'll check that — which file should I edit?"))
        self.assertFalse(is_preamble("Here is the shortlist:\n- Poster A\n- Poster B"))
        self.assertFalse(is_preamble("我目前在沙盒中没有网络权限，请运行 /sandbox net 开启联网。"))
        self.assertFalse(is_preamble("42"))

        events = []
        a = Agent(
            Mock([zh_preamble, code("print('ok')"), "这是最终整理的 poster 清单。"]),
            tools={},
            home=self.home,
            learn=False,
            on_event=lambda k, d: events.append((k, d)),
        )
        r = a.run("通用")
        self.assertEqual(r.answer, "这是最终整理的 poster 清单。")
        self.assertEqual(r.actions, 1)
        self.assertIn(("note", zh_preamble), events)
        self.assertIn("no ```python block", a.model.requests[1][1][-1]["content"])

        # Bounded: even if a model repeats preambles endlessly, it stops after 2 nudges instead of looping forever.
        stubborn = Agent(
            Mock(["I'll check now.", "Let me check again.", "Checking one more time."]),
            tools={},
            home=self.home,
            learn=False,
        )
        r2 = stubborn.run("go")
        self.assertEqual((r2.completed, r2.turns, r2.answer), (True, 3, "Checking one more time."))

if __name__ == "__main__":
    unittest.main()
