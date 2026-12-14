import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import Agent
from waza.models import Mock


def code(src):
    return f"```python\n{src}\n```"


class GoalTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def agent(self, replies):
        events = []
        a = Agent(Mock(replies), tools={}, home=self.home, learn=False, on_event=lambda k, d: events.append((k, d)))
        a.events = events
        return a

    def test_rounds_run_until_a_check_shows_the_goal_is_met(self):
        a = self.agent(
            [
                code("part_a = 1"),
                "Did part A.",
                code("'part_b' in globals()"),
                "NOT MET: part B is missing.",
                code("part_b = 2"),
                "Did part B.",
                code("part_a + part_b"),
                "GOAL MET: part_a + part_b == 3, checked above.",
            ]
        )
        g = a.pursue("build parts A and B")
        self.assertTrue(g.met)
        self.assertEqual((g.rounds, g.evidence), (2, "part_a + part_b == 3, checked above."))
        self.assertEqual(len(g.results), 2)
        tasks = [r for r in a.tasks]
        self.assertIn("build parts A and B", tasks[0])
        self.assertIn("Check the goal against the actual state", tasks[1])
        self.assertIn("part B is missing.", tasks[2])
        statuses = [d["status"] for k, d in a.events if k == "goal"]
        self.assertEqual(statuses, ["working", "checking", "not met", "working", "checking", "met"])

    def test_a_goal_not_met_stops_after_its_rounds_and_can_carry_on(self):
        a = self.agent(["tried", "NOT MET: still failing", "tried again", "NOT MET: still failing", "fixed", "GOAL MET: green"])
        g = a.pursue("make it pass", rounds=2)
        self.assertEqual((g.met, g.rounds, g.left), (False, 2, "still failing"))
        g = a.pursue(rounds=3)
        self.assertEqual((g.met, g.rounds, g.evidence), (True, 3, "green"))
        self.assertEqual(a.pursue(rounds=3).rounds, 3)  # a met goal doesn't run again

    def test_a_check_without_a_verdict_is_asked_once_for_one(self):
        a = self.agent(["did it", "Looks fine to me.", "**Goal met**: the file exists."])
        g = a.pursue("do it", rounds=1)
        self.assertEqual((g.met, g.evidence), (True, "the file exists."))
        self.assertIn("Which is it?", a.tasks[-1])
        a = self.agent(["did it", "Looks fine to me.", "Still not sure."])
        g = a.pursue("do it", rounds=1)
        self.assertEqual((g.met, g.left), (False, "Still not sure."))

    def test_the_verdict_is_read_from_the_first_line(self):
        a = self.agent(["did it", "I ran the tests.\n- Goal met for the parser.\nNOT MET: the CLI", "GOAL MET \u2014 tests pass"])
        g = a.pursue("do it", rounds=1)
        self.assertEqual((g.met, g.evidence), (True, "tests pass"))  # the buried verdicts don't count; asked once
        b = self.agent(["did it", "Goal not met: the CLI is missing"])
        self.assertEqual(b.pursue("do it", rounds=1).left, "the CLI is missing")

    def test_each_round_restates_the_goal(self):
        a = self.agent(["did A", "NOT MET: B is missing", "did B", "GOAL MET: both"])
        a.pursue("build A and B", rounds=2)
        self.assertIn("build A and B", a.tasks[2])

    def test_the_goal_survives_compaction(self):
        a = self.agent(["working", "NOT MET: more to do", "NOTE: halfway"])
        a.pursue("ship the feature", rounds=1)
        a.compact()
        self.assertIn("The goal you are working toward:\nship the feature", a.messages[0]["content"])

    def test_pursuing_nothing_is_an_error(self):
        with self.assertRaises(ValueError):
            self.agent([]).pursue()


class GoalCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def waza(self, *args, replies, stdin=""):
        script = self.home / "script.jsonl"
        script.write_text("".join(json.dumps(r) + "\n" for r in replies))
        env = dict(os.environ, WAZA_HOME=str(self.home))
        cmd = [sys.executable, "-m", "waza", *args, "-m", f"mock/{script}", "--no-learn"]
        return subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=env, timeout=60)

    def test_goal_flag_prints_the_evidence(self):
        p = self.waza("--goal", "say hi", replies=["hi", "GOAL MET: said hi"])
        self.assertEqual((p.returncode, p.stdout), (0, "said hi\n"), p.stderr)
        self.assertIn("goal met in round 1", p.stderr)

    def test_goal_flag_fails_when_not_met(self):
        p = self.waza("--goal", "say hi", "--rounds", "1", replies=["hmm", "NOT MET: no hi yet"])
        self.assertEqual(p.returncode, 1)
        self.assertIn("left: no hi yet", p.stderr)

    def test_goal_command_in_line_mode(self):
        p = self.waza(replies=["hi", "GOAL MET: said hi"], stdin="/goal\n/goal say hi\n/goal\n/goal clear\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no goal yet", p.stdout)
        self.assertIn("goal met in round 1", p.stdout)
        self.assertIn("said hi", p.stdout)
        self.assertIn("goal cleared", p.stdout)


if __name__ == "__main__":
    unittest.main()
