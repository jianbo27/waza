import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent
from waza.compact import budget, inventory, text_of, too_long
from waza.models import Mock


def code(src):
    return f"```python\n{src}\n```"


class CompactTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def agent(self, model, **kw):
        events = []
        a = Agent(
            Mock(model) if isinstance(model, list) else model,
            tools={},
            home=self.home,
            learn=False,
            on_event=lambda k, d: events.append((k, d)),
            **kw,
        )
        a.events = events
        return a

    def compactions(self, a):
        return [d for k, d in a.events if k == "compact"]

    def test_a_compacted_conversation_keeps_intent_namespace_and_history(self):
        a = self.agent(
            [
                code("rows = [{'id': i, 'amount': i * 10} for i in range(50)]\nimport json"),
                "Loaded 50 rows.",
                "NOTE: the user is totalling order amounts.",
                code("submit(sum(r['amount'] for r in rows))"),
            ]
        )
        a.run("load the orders")
        self.assertEqual(a.compact("the totals")["how"], "summary")

        _, asked = a.model.requests[2]  # the note is asked for at the end of the same conversation
        self.assertEqual(asked[0]["content"], "load the orders")
        self.assertIn("Give the most room to: the totals", asked[-1]["content"])

        self.assertEqual(len(a.messages), 1)
        handoff = a.messages[0]["content"]
        self.assertIn("NOTE: the user is totalling order amounts.", handoff)
        self.assertIn("- load the orders", handoff)
        self.assertIn("- rows: list, 50 items = [{", handoff)
        self.assertIn("Imported: json", handoff)
        self.assertNotIn("Carry on", handoff)
        self.assertEqual([m["role"] for m in a.transcript], ["user", "assistant", "user", "assistant"])
        self.assertIs(a.session.repl.ns["transcript"], a.transcript)

        log = [json.loads(line) for line in (self.home / "log.jsonl").read_text().splitlines()]
        self.assertEqual([("task" in row, row.get("compact")) for row in log], [(True, None), (False, "summary")])

        r = a.run("total them")  # the next task joins the handoff in one user turn, and the variables still work
        self.assertEqual(r.answer, sum(i * 10 for i in range(50)))
        _, asked = a.model.requests[3]
        self.assertEqual(len(asked), 1)
        self.assertTrue(asked[0]["content"].endswith("total them"))

    def test_a_long_task_is_compacted_midway_and_carries_on(self):
        a = self.agent([code("print('x' * 8000)"), "NOTE: printed a long line.", "done"])
        a.budget = int((a.used + 1000) / 0.85)  # the 8000-character output crosses the mid-task line
        r = a.run("print a long line")
        self.assertEqual(r.answer, "done")
        self.assertEqual([c["how"] for c in self.compactions(a)], ["summary"])
        kinds = [k for k, _ in a.events]
        self.assertLess(kinds.index("compacting"), kinds.index("compact"))
        _, asked = a.model.requests[-1]
        self.assertEqual(len(asked), 1)
        handoff = asked[0]["content"]
        self.assertIn("The task in progress:\nprint a long line", handoff)
        self.assertIn("The latest message:\nOutput:\nxxx", handoff)
        self.assertIn("chars clipped", handoff)
        self.assertTrue(handoff.endswith("Carry on with the task."))

    def test_old_outputs_are_trimmed_first_without_a_model_call(self):
        a = self.agent([code("print('y' * 8000)")] * 6 + ["six done", "next done"])
        a.run("print six times")
        a.budget = int(a.used / 0.65)  # past the line for compacting between tasks; trimming three outputs is enough
        asked = len(a.model.requests)
        a.run("next")
        self.assertEqual(len(a.model.requests), asked + 1)
        self.assertEqual([c["how"] for c in self.compactions(a)], ["trimmed"])
        outputs = [m["content"] for m in a.messages if m["role"] == "user"][1:7]
        self.assertEqual([("moved to transcript[" in o) for o in outputs], [True] * 3 + [False] * 3)
        self.assertIn("moved to transcript[0]", outputs[0])
        self.assertTrue(a.transcript[0]["text"].startswith("Output:\nyyyy"))

    def test_a_request_too_long_for_the_window_is_compacted_and_sent_again(self):
        calls = []

        def model(messages):
            calls.append(messages)
            if len(calls) == 1:
                return code("print('z' * 3000)")
            if len(calls) == 2:
                raise RuntimeError("prompt is too long: 1200000 tokens > 1000000 maximum")
            return "NOTE: printed z." if "Context is running out" in messages[-1]["content"] else "done"

        a = self.agent(model)
        self.assertEqual(a.run("print z").answer, "done")
        self.assertEqual(a.compactions, 1)
        self.assertIn("The task in progress:\nprint z", calls[-1][-1]["content"])

    def test_without_a_note_the_namespace_list_still_goes_in(self):
        def model(messages):
            if "Context is running out" in messages[-1]["content"]:
                raise RuntimeError("overloaded")
            return code("n = 7") if len(messages) == 2 else "ok"

        a = self.agent(model)
        a.run("set n")
        self.assertEqual(a.compact()["how"], "list")
        self.assertIn("There is no note", a.messages[0]["content"])
        self.assertIn("- n: int = 7", a.messages[0]["content"])

    def test_nothing_to_compact_before_the_first_task(self):
        self.assertIsNone(self.agent([]).compact())

    def test_clear_moves_the_conversation_to_transcript(self):
        a = self.agent(["hi"])
        a.run("hello")
        a.clear()
        self.assertEqual(a.messages, [])
        self.assertEqual([m["text"] for m in a.transcript], ["hello", "hi"])

    def test_inventory(self):
        import json as j

        def f(a, b=2):
            pass

        class C:
            pass

        from pathlib import Path as P

        f.__module__ = C.__module__ = "__waza__"
        ns = {
            "__name__": "__waza__",
            "_hidden": 1,
            "n": 42,
            "name": "abc",
            "rows": list(range(100)),
            "j": j,
            "sh": print,
            "f": f,
            "C": C,
            "P": P,
        }
        text = inventory(ns, skip={"sh"})
        self.assertIn("- n: int = 42", text)
        self.assertIn("- name: str, 3 chars = 'abc'", text)
        self.assertIn("- rows: list, 100 items = [0, 1, 2, 3, ...]", text)
        self.assertIn("Defined: f(a, b=2), class C", text)
        self.assertIn("Imported: j, P", text)
        self.assertNotIn("_hidden", text)
        self.assertNotIn("- sh", text)
        many = inventory({f"v{i}": i for i in range(70)}, limit=60)
        self.assertIn("10 older values not shown", many)
        self.assertTrue(many.endswith("- v69: int = 69"))
        big_dict_set = inventory({"d": {f"k{i}": i for i in range(500)}, "s": set(range(500)), "fs": frozenset(range(500))})
        self.assertIn("dict, 500 items =", big_dict_set)
        self.assertIn("...", big_dict_set)
        self.assertIn("set, 500 items =", big_dict_set)
        self.assertIn("frozenset, 500 items =", big_dict_set)

    def test_helpers(self):
        self.assertTrue(too_long(Exception("prompt is too long: 210000 tokens > 200000 maximum")))
        self.assertTrue(too_long(Exception("This model's maximum context length is 128000 tokens")))
        self.assertFalse(too_long(Exception("rate limit exceeded")))
        blocks = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "a"}, SimpleNamespace(type="text", text="b")]
        self.assertEqual(text_of(blocks), "a\nb")
        self.assertEqual(budget(SimpleNamespace(window=1_000_000)), 200_000)
        self.assertEqual(budget(SimpleNamespace(), 5000), 5000)
        self.assertEqual(budget(SimpleNamespace()), 128_000)
        self.assertEqual(json.loads(json.dumps(text_of("plain"))), "plain")


if __name__ == "__main__":
    unittest.main()
