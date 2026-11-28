"""Regressions for review findings on stage 3: the final check's mutation run and the hidden send-backs."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

import conductor  # noqa: E402
from atelier import actions  # noqa: E402

MUTATION = "mutate --report mutation.json app.py"
UNIT = "python -m unittest"


class FinalMutationExitCodeTests(unittest.TestCase):
    """A failed mutation command does not stand for an ordinary command that has no row of its own."""

    def test_the_unlocked_result_drops_a_failed_mutation_runs_exit_code(self) -> None:
        run = {"final_mutation": {"commands": [MUTATION]}}
        result = {"exit_code": 1, "commands": [{"command": MUTATION, "exit_code": 1}]}
        cleaned = actions.ordinary_final_result(run, result, [UNIT, MUTATION])
        self.assertEqual((0, []), (cleaned["exit_code"], cleaned["commands"]))

    def test_the_check_exit_code_still_stands_for_an_ordinary_command_when_mutation_passed(self) -> None:
        run = {"final_mutation": {"commands": [MUTATION]}}
        result = {"exit_code": 4, "commands": [{"command": MUTATION, "exit_code": 0}]}
        self.assertEqual(4, actions.ordinary_final_result(run, result, [UNIT, MUTATION])["exit_code"])
        # Without the mutation run (or once it is settled), the result is as it was.
        self.assertIs(result, actions.ordinary_final_result({}, result, [UNIT]))

    def test_the_locked_judgement_drops_a_failed_mutation_runs_exit_code(self) -> None:
        run = {"final_mutation": {"commands": [MUTATION]}}
        pending = {"final": {"groups": [], "unrun": [], "cases": {}}, "commands": [UNIT, MUTATION]}
        result = {"exit_code": 1, "commands": [{"command": MUTATION, "exit_code": 1}]}
        judged = actions.judge_final(Path("."), run, pending, result)
        self.assertEqual((0, True, []), (judged["exit_code"], judged["commands_passed"], judged["rules"]))


class FinalMutationWithUnrunCasesTests(unittest.TestCase):
    def test_mutation_runs_when_the_locked_cases_cannot_and_the_cases_are_still_missing(self) -> None:
        final = {"groups": [], "unrun": ["要件 R1: 受け入れテストのファイルが無い"], "cases": {"R1-1": ["CO-1"]}}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            run = {"counters": {"launch_seq": 0}, "final_mutation": {"commands": [MUTATION]}}
            with mock.patch.object(actions, "check_commands", return_value=[]), \
                    mock.patch.object(actions, "locked_wave", return_value=True), \
                    mock.patch.object(actions, "final_case_plan", return_value=final), \
                    mock.patch.object(actions, "_final_mutation", return_value=[MUTATION]), \
                    mock.patch.object(actions, "finish_final_check") as finished:
                act = actions._make_final_check(root, run)
            finished.assert_not_called()
            self.assertEqual(("check", [MUTATION], final), (act["action"], act["commands"], act["final"]))
            self.assertIn("final_mutation", run)
            with mock.patch.object(actions.locks, "locked_cases", return_value={"R1-1": "R1"}):
                judged = actions.judge_final(root, run, act, {"exit_code": 1, "commands": [{"command": MUTATION, "exit_code": 1}]})
        self.assertEqual("missing", judged["cases"]["R1-1"]["end"])
        self.assertEqual((1, True), (judged["exit_code"], judged["commands_passed"]))


class HiddenSendBackPerRequirementTests(unittest.TestCase):
    """A fix PBI is held for its hidden cases only when the same requirement sent a PBI back before."""

    @staticmethod
    def run_with_fix() -> dict:
        # PBI-3 was sent back for R1's hidden cases; PBI-4 failed an ordinary check. Both are on CO-1.
        return {
            "pbis": [
                {"id": "PBI-3", "status": "carried", "depends_on": []},
                {"id": "PBI-4", "status": "carried", "depends_on": []},
                {"id": "CO-1-FIX", "kind": "fix", "status": "failed", "carry_over": "CO-1", "depends_on": []},
            ],
            "carry_overs": [{
                "id": "CO-1", "pbis": ["PBI-3", "PBI-4"], "fix_pbi": "CO-1-FIX", "status": "open", "commands": [], "tries": 1,
            }],
            "hidden_sent_back": ["PBI-3"],
            "hidden_sent_back_requirements": ["R1"],
        }

    def test_a_first_hidden_failure_of_another_requirement_is_not_held(self) -> None:
        run = self.run_with_fix()
        conductor._hold_hidden_again(run, {"CO-1-FIX": ["R2"]})
        self.assertEqual("open", run["carry_overs"][0]["status"])
        self.assertEqual([], run.get("unresolved") or [])

    def test_the_same_requirement_failing_again_is_held(self) -> None:
        run = self.run_with_fix()
        conductor._hold_hidden_again(run, {"CO-1-FIX": ["R1"]})
        self.assertEqual("unresolved", run["carry_overs"][0]["status"])
        (item,) = run["unresolved"]
        self.assertIn(actions.HIDDEN_AGAIN, item["reason"])

    def test_a_send_back_keeps_its_requirements(self) -> None:
        run = self.run_with_fix()
        run["pbis"][2]["status"] = "pending"
        self.assertEqual({"CO-1-FIX"}, conductor._note_hidden_send_backs(run, {"CO-1-FIX": ["R2", "R2"]}))
        self.assertEqual(["R1", "R2"], run["hidden_sent_back_requirements"])
        self.assertEqual(["PBI-3", "PBI-4"], run["hidden_sent_back"])


if __name__ == "__main__":
    unittest.main()
