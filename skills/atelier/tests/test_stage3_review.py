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
from atelier import actions, hidden, state  # noqa: E402
from tests.test_hidden import git, init_repo  # noqa: E402

MUTATION = "mutate --report mutation.json app.py"
UNIT = "python -m unittest"


class FinalMutationExitCodeTests(unittest.TestCase):
    """The check's exit code stands for an ordinary command with no row only when no mutation command may have set it."""

    RUN = {"final_mutation": {"commands": [MUTATION]}}
    PENDING = {"final": {"groups": [], "unrun": [], "cases": {}}, "commands": [UNIT, MUTATION]}
    # The check's exit code may be the mutation run's or the ordinary command's: nothing tells which.
    UNKNOWN = (
        {"exit_code": 1, "commands": [{"command": MUTATION, "exit_code": 1}]},
        {"exit_code": 1, "commands": []},
        {"exit_code": 1},
    )

    def test_the_unlocked_result_is_refused_when_the_exit_code_may_be_the_mutation_runs(self) -> None:
        for result in self.UNKNOWN:
            with self.subTest(result=result), self.assertRaises(state.StateError):
                actions.ordinary_final_result(self.RUN, result, [UNIT, MUTATION])

    def test_the_locked_judgement_is_refused_when_the_exit_code_may_be_the_mutation_runs(self) -> None:
        for result in self.UNKNOWN:
            with self.subTest(result=result), self.assertRaises(state.StateError):
                actions.judge_final(Path("."), self.RUN, self.PENDING, result)

    def test_rows_for_each_command_decide_and_a_failed_mutation_row_counts_for_nothing(self) -> None:
        rows = [{"command": UNIT, "exit_code": 0}, {"command": MUTATION, "exit_code": 1}]
        cleaned = actions.ordinary_final_result(self.RUN, {"exit_code": 1, "commands": rows}, [UNIT, MUTATION])
        self.assertEqual((0, [rows[0]]), (cleaned["exit_code"], cleaned["commands"]))
        judged = actions.judge_final(Path("."), self.RUN, self.PENDING, {"exit_code": 1, "commands": rows})
        self.assertEqual((0, True, []), (judged["exit_code"], judged["commands_passed"], judged["rules"]))
        failing = [{"command": UNIT, "exit_code": 3}, {"command": MUTATION, "exit_code": 1}]
        self.assertEqual(3, actions.ordinary_final_result(self.RUN, {"exit_code": 3, "commands": failing}, [UNIT, MUTATION])["exit_code"])
        judged = actions.judge_final(Path("."), self.RUN, self.PENDING, {"exit_code": 3, "commands": failing})
        self.assertEqual((3, False), (judged["exit_code"], judged["commands_passed"]))

    def test_the_check_exit_code_still_stands_for_an_ordinary_command_when_it_can(self) -> None:
        # The mutation run passed in its own row, so the check's exit code is the ordinary command's.
        result = {"exit_code": 4, "commands": [{"command": MUTATION, "exit_code": 0}]}
        cleaned = actions.ordinary_final_result(self.RUN, result, [UNIT, MUTATION])
        self.assertEqual(4, cleaned["exit_code"])
        # Cleaning a cleaned result again keeps it (finish_final_check reads the result the record went by).
        self.assertEqual(4, actions.ordinary_final_result(self.RUN, cleaned, [UNIT, MUTATION])["exit_code"])
        judged = actions.judge_final(Path("."), self.RUN, self.PENDING, result)
        self.assertEqual((4, False), (judged["exit_code"], judged["commands_passed"]))
        # A check that passed passed every command; without the mutation run, the result is as it was.
        self.assertEqual(0, actions.ordinary_final_result(self.RUN, {"exit_code": 0}, [UNIT, MUTATION])["exit_code"])
        self.assertEqual(0, actions.judge_final(Path("."), self.RUN, self.PENDING, {"exit_code": 0})["exit_code"])
        self.assertIs(result, actions.ordinary_final_result({}, result, [UNIT]))
        self.assertEqual(1, actions.judge_final(Path("."), {}, {**self.PENDING, "commands": [UNIT]}, {"exit_code": 1})["exit_code"])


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


    def test_a_first_hidden_failure_past_the_fix_limit_gets_its_send_back(self) -> None:
        # CO-1-FIX used its tries on ordinary failures, then passed them and failed R2's hidden cases for the first time.
        run = self.run_with_fix()
        run["carry_overs"][0]["tries"] = state.FIX_PBI_TRIES
        run["pbis"].append({"id": "PBI-9", "status": "pending", "depends_on": []})
        run["pbis"][2].update({"checks": [UNIT], "level": "L2"})
        with mock.patch.object(conductor, "_reroute"):
            self.assertEqual("carried_next", conductor._carry_failed_check(run, [], {"CO-1-FIX"}))
        fix = run["pbis"][2]
        self.assertEqual(("pending", "open"), (fix["status"], run["carry_overs"][0]["status"]))
        self.assertEqual(state.FIX_PBI_TRIES + 1, run["carry_overs"][0]["tries"])
        self.assertEqual("L3", fix["level"])
        self.assertEqual([], run.get("unresolved") or [])

    def test_an_ordinary_failure_past_the_fix_limit_is_still_held(self) -> None:
        run = self.run_with_fix()
        run["carry_overs"][0]["tries"] = state.FIX_PBI_TRIES
        run["pbis"].append({"id": "PBI-9", "status": "pending", "depends_on": []})
        conductor._carry_failed_check(run, [], set())
        self.assertEqual("unresolved", run["carry_overs"][0]["status"])
        (item,) = run["unresolved"]
        self.assertEqual("CO-1", item["carry_over"])


class HiddenLeftoversTests(unittest.TestCase):
    """The files a hidden check leaves are compared once every copy is removed."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        init_repo(self.root)
        folder = self.root / "acceptance"
        folder.mkdir()
        for name in ("test_a.py", "test_b.py"):
            (folder / name).write_text("x = 1\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "lock")

    def judge(self) -> dict:
        groups = [
            {"file": f"acceptance/test_{n}_hidden.py", "junit": str(self.root / f"{n}.xml"), "requirements": [], "before": self.before}
            for n in ("a", "b")
        ]
        return actions.judge_hidden(self.root, {}, {"hidden": {"groups": groups, "targets": []}})

    def make_copies(self) -> None:
        self.before = hidden.files_before(self.root, "acceptance")
        for n in ("a", "b"):
            (self.root / "acceptance" / f"test_{n}_hidden.py").write_text("x = 2\n", encoding="utf-8")

    def test_two_copies_in_one_folder_are_not_each_others_leftovers(self) -> None:
        self.make_copies()
        verdict = self.judge()
        self.assertEqual(([], []), (verdict["fault"], verdict["leftovers"]))
        self.assertEqual("", git(self.root, "status", "--porcelain", "--untracked-files=all"))

    def test_a_stray_file_still_stops_the_check(self) -> None:
        self.make_copies()
        (self.root / "acceptance" / "stray.txt").write_text("left\n", encoding="utf-8")
        verdict = self.judge()
        self.assertEqual(["acceptance/stray.txt"], verdict["leftovers"])
        (fault,) = verdict["fault"]
        self.assertIn("acceptance/stray.txt", fault)
        self.assertNotIn("_hidden", fault)


if __name__ == "__main__":
    unittest.main()
