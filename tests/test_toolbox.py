import tempfile
import unittest
from pathlib import Path

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza.toolbox import CORE, DORMANT, PROBATION, RETIRE_AFTER, Toolbox, split

DOUBLE = 'def double(x):\n    """Twice x."""\n    return x * 2'


class ToolboxTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tb = Toolbox(Path(self.dir.name) / "tools")

    def tearDown(self):
        self.dir.cleanup()

    def test_keeps_a_tool_whose_test_passes(self):
        kept, msg = self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.assertTrue(kept, msg)
        self.assertEqual(self.tb.names(), ["double"])
        source, test = split(self.tb.path("double").read_text(), "double")
        self.assertEqual(source, DOUBLE)
        self.assertEqual(test, "assert double(2) == 4")
        self.assertEqual(self.tb.stats()["double"]["version"], 1)

    def test_rejects_a_failing_test(self):
        kept, msg = self.tb.make("double", DOUBLE, "assert double(2) == 5")
        self.assertFalse(kept)
        self.assertIn("AssertionError", msg)
        self.assertEqual(self.tb.names(), [])

    def test_rejects_tests_without_assert_or_without_a_call(self):
        self.assertFalse(self.tb.make("double", DOUBLE, "double(2)")[0])
        kept, msg = self.tb.make("double", DOUBLE, "assert True")
        self.assertFalse(kept)
        self.assertIn("never calls double()", msg)

    def test_rejects_hidden_dependencies_on_session_state(self):
        source = "def scaled(x):\n    return x * factor"  # factor only exists in the session that wrote it
        kept, msg = self.tb.make("scaled", source, "assert scaled(2) == 6")
        self.assertFalse(kept)
        self.assertIn("NameError", msg)

    def test_rejects_bad_names(self):
        self.assertFalse(self.tb.make("test_x", DOUBLE, "assert test_x(1)")[0])
        self.assertFalse(self.tb.make("not a name", DOUBLE, "assert 1")[0])

    def test_remaking_keeps_earlier_tests_as_regressions(self):
        self.tb.make("double", DOUBLE, "assert double(3) == 6")
        broken = "def double(x):\n    return x + 2"  # passes its own new test, breaks the old one
        kept, msg = self.tb.make("double", broken, "assert double(0) == 2")
        self.assertFalse(kept)
        self.assertIn("assert double(3) == 6", msg)
        fixed = 'def double(x):\n    """Twice x, for strings too."""\n    return x * 2'
        kept, msg = self.tb.make("double", fixed, "assert double('a') == 'aa'")
        self.assertTrue(kept, msg)
        test = split(self.tb.path("double").read_text(), "double")[1]
        self.assertIn("assert double(3) == 6", test)
        self.assertIn("assert double('a') == 'aa'", test)
        self.assertEqual(self.tb.stats()["double"]["version"], 2)

    def test_force_drops_earlier_tests(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        kept, _ = self.tb.make("double", "def double(x):\n    return x * 3", "assert double(2) == 6", force=True)
        self.assertTrue(kept)

    def test_tools_can_use_host_tools_and_each_other(self):
        tb = Toolbox(self.tb.root, host={"fetch": lambda: [1, 2, 3]})
        self.assertTrue(tb.make("total", "def total():\n    return sum(fetch())", "assert total() == 6")[0])
        self.assertTrue(tb.make("twice_total", "def twice_total():\n    return 2 * total()", "assert twice_total() == 12")[0])

    def test_load_tracks_use_and_failure(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        ns = {}
        loaded = self.tb.load(ns)
        self.assertEqual(list(loaded), ["double"])
        self.assertEqual(ns["double"](3), 6)
        self.assertEqual(ns["double"].__doc__, "Twice x.")
        self.assertNotIn("test_double", ns)
        with self.assertRaises(TypeError):
            ns["double"](None)
        self.assertEqual(self.tb.end_task(), [])
        self.assertEqual(self.tb.stats()["double"]["uses"], 1)
        self.assertEqual(self.tb.stats()["double"]["fails"], 1)
        self.assertEqual(self.tb.end_task(), [])  # nothing used since: no change
        self.assertEqual(self.tb.stats()["double"]["uses"], 1)

    def test_unreliable_tools_are_retired(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        ns = {}
        self.tb.load(ns)
        for _ in range(RETIRE_AFTER):
            with self.assertRaises(TypeError):
                ns["double"](None)
            retired = self.tb.end_task()
        self.assertEqual(retired, ["double"])
        self.assertEqual(self.tb.names(), [])
        self.assertEqual(len(list((self.tb.root / "retired").glob("double.*.py"))), 1)

    def test_reliable_tools_survive_occasional_failures(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        ns = {}
        self.tb.load(ns)
        for i in range(10):
            if i % 3 == 0:
                with self.assertRaises(TypeError):
                    ns["double"](None)
            else:
                ns["double"](1)
            self.tb.end_task()
        self.assertEqual(self.tb.names(), ["double"])

    def test_ranked_listing_and_search(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb.make("halve", 'def halve(x):\n    """Half of x."""\n    return x / 2', "assert halve(4) == 2")
        ns = {}
        loaded = self.tb.load(ns)
        ns["halve"](2)
        self.tb.end_task()
        self.assertEqual(self.tb.ranked(loaded), ["halve", "double"])
        listing = self.tb.listing(loaded)
        self.assertTrue(listing.startswith("- halve(x): Half of x.  [made, used in 1 tasks]"))
        self.assertIn("- double(x): Twice x.  [made, new]", listing)
        self.assertIn("1 more", self.tb.listing(loaded, limit=1))
        self.assertEqual(self.tb.find(loaded, "twice"), "double(x): Twice x.")
        self.assertEqual(self.tb.find(loaded, "nothing"), "no matching tools")

    def test_new_tools_no_task_uses_are_retired(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb.make("halve", 'def halve(x):\n    """Half of x."""\n    return x / 2', "assert halve(4) == 2")
        ns = {}
        self.tb.load(ns)
        retired = []
        for i in range(PROBATION):
            if i == 3:
                ns["halve"](2)
            retired += self.tb.end_task()
        self.assertEqual((retired, self.tb.names()), (["double"], ["halve"]))  # halve earned its place

    def test_long_unused_tools_leave_the_list_but_stay_findable(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb.make("halve", 'def halve(x):\n    """Half of x."""\n    return x / 2', "assert halve(4) == 2")
        ns = {}
        loaded = self.tb.load(ns)
        for _ in range(CORE):
            ns["double"](1)
            ns["halve"](1)
            self.tb.end_task()
        self.assertEqual(self.tb.tier(self.tb.stats()["double"], CORE), "core")
        for _ in range(DORMANT):
            ns["halve"](1)
            self.tb.end_task()
        listing = self.tb.listing(loaded)
        self.assertNotIn("double", listing)
        self.assertIn("1 not used for a while: find_tools(query) finds them too", listing)
        self.assertEqual(self.tb.find(loaded, "twice"), "double(x): Twice x.")

    def test_work_is_remembered_to_notice_when_it_comes_back(self):
        work = {"csv", "reader", "mean", "statistics"}
        self.assertIsNone(self.tb.recurs(work, "first"))
        self.assertIsNone(self.tb.recurs({"re", "findall", "difflib"}, "other"))
        self.assertEqual(self.tb.recurs(work | {"writer"}, "again"), "first")

    def test_a_broken_file_is_skipped_on_load(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb.path("broken").write_text("def broken(:\n")
        self.assertEqual(list(self.tb.load({})), ["double"])

    def test_a_tool_made_again_after_retirement_starts_fresh(self):
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb._update(lambda s: s["double"].update(uses=3, fails=3))
        self.assertTrue(self.tb.retire("double"))
        self.assertNotIn("double", self.tb.stats())
        self.tb.make("double", DOUBLE, "assert double(2) == 4")
        self.tb.used.add("double")
        self.assertEqual(self.tb.end_task(), [])
        self.assertEqual(self.tb.stats()["double"]["uses"], 1)

    def test_rejects_a_test_that_indenting_would_change(self):
        lines = 'def lines(t):\n    """Lines of t."""\n    return t.splitlines()'
        kept, msg = self.tb.make("lines", lines, 'assert lines("""a\nb""") == ["a", "b"]')
        self.assertFalse(kept)
        self.assertIn("multi-line string", msg)

    def test_check_resolves_transitive_and_dynamic_tool_dependencies(self):
        self.tb.make("leaf", 'def leaf(x):\n    """Base helper."""\n    return x + 1', "assert leaf(1) == 2")
        self.tb.make("mid", 'def mid(x):\n    """Calls leaf."""\n    return leaf(x) * 2', "assert mid(2) == 6")
        kept, msg = self.tb.make("top", 'def top(x):\n    """Calls mid transitively."""\n    return mid(x) + 1', "assert top(2) == 7")
        self.assertTrue(kept, msg)
        kept2, msg2 = self.tb.make(
            "dyn",
            'def dyn(x):\n    """Calls leaf dynamically."""\n    return globals()["leaf"](x)',
            "assert dyn(5) == 6",
        )
        self.assertTrue(kept2, msg2)


if __name__ == "__main__":
    unittest.main()
