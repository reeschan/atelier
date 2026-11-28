"""A worker that returns status blocked, driven through the CLI on a temporary git repository (Seam 1).

A blocked worker built nothing (its runner's sandbox refused the work, say), so its PBI is not built and does not go
to the wave's check. It goes back to pending and the user is asked as for a runner that could not run: try again,
try the route's next step, or stop. In a batch, only the blocked launch is held back. A blocked result that also
carries a stop goes the way of the stop.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

from atelier import state  # noqa: E402
from tests.test_conductor import run_cli, write_result_for  # noqa: E402
from tests.test_launch_batches import agent_batch_run, pbi  # noqa: E402

BLOCKED = {
    "status": "blocked",
    "reason": "the sandbox refused every write",
    "changed_files": [],
    "checks": [],
    "outside_edits": [],
    "carry_over": [],
    "open": ["could not write a.py"],
}
TWO_STEPS = {
    f"L{i}": [{"runner": "agent", "model": "haiku", "effort": None}, {"runner": "agent", "model": "sonnet", "effort": None}]
    for i in range(1, 6)
}


def done(root: Path, act: dict) -> dict:
    code, nxt = run_cli("done", "--root", str(root), "--launch-id", act["launch_id"])
    assert code == 0, nxt
    return nxt


def answer(root: Path, choice: str) -> dict:
    code, nxt = run_cli("answer", "--root", str(root), "--choice", choice)
    assert code == 0, nxt
    return nxt


class BlockedWorkerTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def statuses(self) -> dict[str, str]:
        return state.pbi_statuses(state.load_state(self.root))

    def test_a_blocked_worker_leaves_its_pbi_unbuilt_and_asks_before_the_check(self) -> None:
        act = agent_batch_run(self.root, [pbi("PBI-1", ["a.py"])], routes=TWO_STEPS)
        self.assertEqual(("launch", "PBI-1", "haiku"), (act["action"], act["pbi"], act["model"]))
        write_result_for(act, BLOCKED)
        ask = done(self.root, act)

        self.assertEqual(("ask", "guard"), (ask["action"], ask["kind"]))
        self.assertEqual(["retry", "next_step", "stop"], [c["id"] for c in ask["choices"]])
        run = state.load_state(self.root)
        self.assertEqual("asking_guard", run["state"])
        self.assertEqual("pending", state.get_pbi(run, "PBI-1")["status"])
        issue = run["guard_issue"]
        self.assertEqual(("PBI-1", []), (issue["pbi"], issue["violations"]))
        for text in ("blocked", BLOCKED["reason"], "could not write a.py"):
            self.assertIn(text, issue["unusable_reason"])
            self.assertIn(text, issue["detail"])
        self.assertIn(act["launch_id"], run["completed_launches"])

        # The route's next step builds the PBI again; only a result that is not blocked sends it to the check.
        again = answer(self.root, "next_step")
        self.assertEqual(("launch", "worker", "PBI-1", "sonnet"), (again["action"], again["role"], again["pbi"], again["model"]))
        write_result_for(again, {"status": "ok"})
        check = done(self.root, again)
        self.assertEqual("check", check["action"])
        self.assertEqual("built", self.statuses()["PBI-1"])

    def test_retry_launches_the_blocked_pbi_again_and_stop_reports(self) -> None:
        act = agent_batch_run(self.root, [pbi("PBI-1", ["a.py"])])
        write_result_for(act, {"status": "blocked"})
        ask = done(self.root, act)
        self.assertEqual("guard", ask["kind"])
        self.assertIn("no reason given", state.load_state(self.root)["guard_issue"]["unusable_reason"])

        again = answer(self.root, "retry")
        self.assertEqual(("launch", "PBI-1"), (again["action"], again["pbi"]))
        self.assertNotEqual(act["launch_id"], again["launch_id"])
        write_result_for(again, BLOCKED)
        self.assertEqual("guard", done(self.root, again)["kind"])
        answer(self.root, "stop")
        run = state.load_state(self.root)
        self.assertEqual("done", run["state"])
        self.assertEqual("pending", state.get_pbi(run, "PBI-1")["status"])

    def test_in_a_batch_only_the_blocked_launch_is_held_back(self) -> None:
        act = agent_batch_run(self.root, [pbi("PBI-1", ["a.py"]), pbi("PBI-2", ["b.py"])])
        self.assertEqual(("launches", ["PBI-1", "PBI-2"]), (act["action"], [m["pbi"] for m in act["launches"]]))
        (self.root / "b.py").write_text("two\n", encoding="utf-8")
        write_result_for(act["launches"][0], BLOCKED)
        write_result_for(act["launches"][1], {"status": "ok"})
        ask = done(self.root, act)

        self.assertEqual("guard", ask["kind"])
        self.assertEqual({"PBI-1": "pending", "PBI-2": "built"}, self.statuses())
        issue = state.load_state(self.root)["guard_issue"]
        self.assertEqual(["PBI-1"], [e["pbi"] for e in issue["launches"]])
        self.assertIn(BLOCKED["reason"], issue["detail"])

        again = answer(self.root, "retry")
        self.assertEqual(("launch", "PBI-1"), (again["action"], again["pbi"]))
        (self.root / "a.py").write_text("one\n", encoding="utf-8")
        write_result_for(again, {"status": "ok"})
        self.assertEqual("check", done(self.root, again)["action"])
        self.assertEqual({"PBI-1": "built", "PBI-2": "built"}, self.statuses())

    def test_a_blocked_result_with_a_stop_goes_the_way_of_the_stop(self) -> None:
        act = agent_batch_run(self.root, [pbi("PBI-1", ["a.py"])])
        write_result_for(act, {**BLOCKED, "stop": {"exception": 3, "reason": "no box driver"}})
        ask = done(self.root, act)
        self.assertEqual("plan_return", ask["kind"])
        run = state.load_state(self.root)
        self.assertEqual(("held", state.STOP_HOLD), (state.get_pbi(run, "PBI-1")["status"], state.get_pbi(run, "PBI-1")["held_reason"]))
        self.assertIsNone(run["guard_issue"])


if __name__ == "__main__":
    unittest.main()
