import unittest

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza.repl import Repl, Submit, Text


class ReplTest(unittest.TestCase):
    def test_echoes_last_expression_and_prints(self):
        r = Repl()
        self.assertEqual(r.run("x = 2\nprint('hi')\nx * 21"), "hi\n42")

    def test_namespace_persists_between_blocks(self):
        r = Repl()
        r.run("orders = [1, 2, 3]")
        self.assertEqual(r.run("sum(orders)"), "6")

    def test_no_output(self):
        self.assertEqual(Repl().run("y = 1"), "(no output)")

    def test_error_shows_the_failing_line(self):
        r = Repl()
        out = r.run("a = 1\nb = a / 0")
        self.assertIn("ZeroDivisionError", out)
        self.assertIn("b = a / 0", out)
        self.assertIsInstance(r.error, ZeroDivisionError)
        self.assertNotIn("repl.py", out)  # waza's own frames are hidden

    def test_output_before_an_error_is_kept(self):
        out = Repl().run("print('step 1')\nraise ValueError('nope')")
        self.assertIn("step 1", out)
        self.assertIn("ValueError: nope", out)

    def test_syntax_error(self):
        r = Repl()
        self.assertIn("SyntaxError", r.run("def f(:"))
        self.assertIsNotNone(r.error)

    def test_submit_ends_with_a_value(self):
        with self.assertRaises(Submit) as cm:
            Repl().run("submit({'total': 3})")
        self.assertEqual(cm.exception.value, {"total": 3})

    def test_submit_is_not_swallowed_by_except_exception(self):
        with self.assertRaises(Submit):
            Repl().run("try:\n    submit(1)\nexcept Exception:\n    pass")

    def test_timeout(self):
        r = Repl(timeout=0.2)
        out = r.run("while True:\n    pass")
        self.assertIn("Timeout", out)
        self.assertEqual(r.run("1 + 1"), "2")  # still usable afterwards

    def test_long_output_is_clipped_head_and_tail(self):
        out = Repl(limit=100).run("print('a' * 500 + 'END')")
        self.assertLess(len(out), 200)
        self.assertTrue(out.endswith("END"))
        self.assertIn("clipped", out)

    def test_remembers_source_of_definitions(self):
        r = Repl()
        r.run("import functools\n@functools.lru_cache\ndef f(x):\n    return x + 1\n\ny = 3")
        self.assertEqual(r.sources["f"], "@functools.lru_cache\ndef f(x):\n    return x + 1")
        r.run("def f(x):\n    return x + 2")
        self.assertEqual(r.sources["f"], "def f(x):\n    return x + 2")  # the latest definition wins

    def test_text_echoes_without_quotes(self):
        r = Repl({"t": Text("line 1\nline 2")})
        self.assertEqual(r.run("t"), "line 1\nline 2")

    def test_exit_ends_the_block_not_the_process(self):
        r = Repl()
        out = r.run("print('before')\nexit(3)")
        self.assertIn("before", out)
        self.assertIn("SystemExit: 3", out)
        self.assertEqual(r.run("1 + 1"), "2")

    def test_a_bare_except_does_not_end_the_time_limit(self):
        r = Repl(timeout=0.5)
        out = r.run("import time\ntry:\n    time.sleep(5)\nexcept:\n    pass\ntime.sleep(5)\n'not reached'")
        self.assertIn("Timeout", out)

    def test_an_inner_deadline_keeps_the_outer_one(self):
        outer, inner = Repl(timeout=1), Repl(timeout=300)
        outer.ns["inner"] = inner
        out = outer.run("inner.run('1')\nimport time\ntime.sleep(3)\n'not reached'")
        self.assertIn("Timeout", out)


if __name__ == "__main__":
    unittest.main()
