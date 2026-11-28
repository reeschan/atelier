"""The final check's one mutation run, driven through the conductor CLI in a temporary git repository.

At the start of the fix stage the run keeps a copy of the work tree (each file's sha256, run["fix_tree"]). With mutation
on and a mutation command, the final check runs the command once on the files the fix stage changed since (no tests, no
file that did not change), last among its commands. The command's exit code does not fail the final check. The
survivors of its JSON report that the mutation stage had not found (compared by file, line, replacement and mutator)
become leftovers of kind mutation_survivor, which the report and the backlog show, and the run is reported unfinished.
Nothing is built or run again after the final check.

The fake mutation command is a small Python script outside the work tree. Its first call (the mutation stage) reports
one survivor on each given file; its later calls (the final check) report that survivor again and one more.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

from atelier import actions, backlog, mutation, state  # noqa: E402
from tests.test_conductor import run_cli, write_result_for  # noqa: E402
from tests.test_mutation_stage import MutationStageTests  # noqa: E402

SCRIPT = """import json, sys
from pathlib import Path

sys.dont_write_bytecode = True
mode, report, files = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
calls = Path(__file__).with_name("calls.jsonl")
number = len(calls.read_text(encoding="utf-8").splitlines()) + 1 if calls.is_file() else 1
with calls.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(files) + "\\n")
report.parent.mkdir(parents=True, exist_ok=True)
if mode == "garbage" and number > 1:
    report.write_text("{not json", encoding="utf-8")
    raise SystemExit(1)


def mutant(mid, line, mutator, replacement):
    return {
        "id": mid, "mutatorName": mutator, "replacement": replacement, "status": "Survived",
        "location": {"start": {"line": line, "column": 1}, "end": {"line": line, "column": 5}},
    }


def mutants():
    found = [mutant("1", 2, "ArithmeticOperator", "a - b"), {"id": "9", "mutatorName": "X", "status": "Killed"}]
    if number > 1:
        found.append(mutant("2", 20, "StringLiteral", "''"))
    return found


body = {"schemaVersion": "1", "files": {name: {"language": "python", "mutants": mutants()} for name in files}}
report.write_text(json.dumps(body), encoding="utf-8")
# A mutation tool may exit non-zero when mutants survive; the final check does not go by it.
raise SystemExit(1)
"""
FIXED = "def add(a, b):\n    return b + a\n"
HELPER = "def helper():\n    return 1\n"
TEST_FILE = "def test_add():\n    pass\n"
PLAN_CHECK = "python -m unittest"
BASE = ["python run_tests.py", PLAN_CHECK]  # the final check's commands without Mutation


class FinalMutationTests(unittest.TestCase):
    setUp = MutationStageTests.setUp
    command = MutationStageTests.command
    calls = MutationStageTests.calls
    saved = MutationStageTests.saved
    to_plan_approval = MutationStageTests.to_plan_approval
    to_mutation = MutationStageTests.to_mutation
    drive = MutationStageTests.drive
    report = MutationStageTests.report

    def to_fix_approval(self, mode: str = "survive") -> dict:
        """Run the mutation stage (one survivor in app.py), triage it as a fix and return the fix approval question."""
        self.script.write_text(SCRIPT, encoding="utf-8")
        act = self.to_mutation([self.command(mode)])
        self.assertEqual("mutation", act.get("stage"), act)
        planner = self.drive()
        self.assertEqual(("launch", "planner"), (planner["action"], planner.get("role")), planner)
        write_result_for(planner, {
            "schema": "atelier.triage/1",
            "items": [{"id": "MU-1", "decision": "fix", "reason": "test it", "gap": "unit_gap"}],
        })
        code, ask = run_cli("done", "--root", str(self.root), "--launch-id", planner["launch_id"])
        self.assertEqual((0, "fix_approval"), (code, ask.get("kind")), ask)
        return ask

    def fix_stage(self, edits: dict[str, str], *, before: dict[str, str] | None = None) -> dict:
        """Write the files in before (they are there when the fix stage starts), approve the fix list, write the files
        in edits as the fix worker's changes (a file other than app.py is an edit outside its group, which it reports)
        and return the next action."""
        for name, text in (before or {}).items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "approve")
        self.assertEqual((0, "worker"), (code, act.get("role")), act)
        for name, text in edits.items():
            (self.root / name).write_text(text, encoding="utf-8")
        outside = [{"file": name, "why": "the fix needs it"} for name in edits if name != "app.py"]
        write_result_for(act, {"status": "ok", "outside_edits": outside})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "check"), (code, act.get("action")), act)
        return act

    def run_final(self, act: dict, plan_exit: int = 0) -> dict:
        """Run the final check's commands as the conductor's check runner would, and report each one's exit code."""
        rows = []
        for command in act["commands"]:
            if command in BASE:
                rows.append({"command": command, "exit_code": plan_exit if command == PLAN_CHECK else 0})
                continue
            proc = subprocess.run(command, shell=True, cwd=str(self.root), capture_output=True)
            rows.append({"command": command, "exit_code": proc.returncode})
        write_result_for(act, {"exit_code": next((r["exit_code"] for r in rows if r["exit_code"]), 0), "commands": rows})
        code, out = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "done"), (code, out.get("action")), out)
        return out

    # --- The copy at the start of the fix stage ------------------------------------------------------------------

    def test_the_copy_of_the_work_tree_is_kept_once_before_the_first_fix_launch(self) -> None:
        self.to_fix_approval()
        self.assertNotIn("fix_tree", self.saved())
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "approve")
        self.assertEqual((0, "worker"), (code, act.get("role")), act)
        run = self.saved()
        self.assertEqual("fixing", run["state"])
        # run.json keeps only the path of the copy; the copy is a file outside the work tree.
        where = run["fix_tree"]
        self.assertIsInstance(where, str)
        tree = actions._read_fix_tree(run)
        self.assertEqual({"app.py"}, set(tree))
        self.assertEqual(64, len(tree["app.py"]))
        # It is not taken again.
        (self.root / "app.py").write_text(FIXED, encoding="utf-8")
        actions.snapshot_fix_tree(self.root, run)
        self.assertEqual(where, run["fix_tree"])
        self.assertEqual(tree, actions._read_fix_tree(run))

    # --- The final check -------------------------------------------------------------------------------------------

    def test_the_final_check_runs_mutation_once_on_the_files_the_fix_stage_changed(self) -> None:
        self.to_fix_approval()
        # util.py and the test file are there when the fix stage starts, and notes.py is never changed.
        act = self.fix_stage(
            {"app.py": FIXED, "util.py": HELPER, "tests/test_app.py": TEST_FILE},
            before={"util.py": "x = 0\n", "tests/test_app.py": "x = 0\n", "notes.py": "x = 1\n"},
        )
        self.assertEqual("final", act["launch_id"].split("-")[0], act)
        *others, mutating = act["commands"]
        self.assertEqual(BASE, others)
        self.assertIn("fake_mutation.py", mutating)
        run = self.saved()
        report_path = run["final_mutation"]["reports"][0]
        self.assertIn(report_path, mutating)
        self.assertTrue(report_path.startswith(f"docs/pbi/results/{act['launch_id']}/"), report_path)
        self.assertEqual(["app.py", "util.py"], run["final_mutation"]["files"])
        self.assertEqual(1, len(self.calls()))

        self.run_final(act)
        # Only the files the fix stage changed were given; the changed test and the untouched file were not.
        self.assertEqual([["app.py", "util.py"]], self.calls()[1:])
        run = self.saved()
        # The mutation command's non-zero exit code did not fail the final check.
        self.assertEqual("passed", run["final_check"]["result"])
        self.assertEqual([], run["final_check"]["failed"])
        # app.py:2 (ArithmeticOperator, "a - b") was found by the mutation stage; the others are new.
        self.assertEqual(
            [("mutation_survivor", "app.py", 20), ("mutation_survivor", "util.py", 2), ("mutation_survivor", "util.py", 20)],
            [(lo["kind"], lo["file"], lo["line"]) for lo in run["leftovers"]],
        )
        self.assertEqual(("survived", 3), (run["final_mutation"]["result"], run["final_mutation"]["new"]))
        # Neither the fix stage nor Mutation was entered again.
        entered = [h["to"] for h in run["history"]]
        self.assertEqual((1, 1, 1), (entered.count("fixing"), entered.count("final_checking"), entered.count("running_mutation")))
        self.assertEqual(2, len(self.calls()))

        text = self.report()
        self.assertIn("未完了", text)
        self.assertIn("Mutation の生き残り", text)
        self.assertIn("- 最後の検査: 通った", text)
        self.assertIn("- 最後の検査の Mutation: 新しい生き残り 3 件を残りにした", text)
        self.assertIn("util.py:20", text)
        entries = backlog.read(backlog.location(self.root))
        survivors = [e for e in entries if e["kind"] == "mutation_survivor"]
        self.assertEqual(3, len(survivors))
        self.assertEqual(backlog.TRIED["mutation_survivor"], survivors[0]["tried"])
        self.assertEqual(["app.py"], survivors[0]["affects"]["files"])

    def fix_records(self) -> list[dict]:
        path = self.root / "docs" / "pbi" / "record.jsonl"
        lines = [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        return [e for e in lines if e.get("type") == "check" and e.get("stage") == "fix"]

    def test_the_final_checks_record_goes_by_the_ordinary_commands_not_mutation(self) -> None:
        self.to_fix_approval()
        act = self.fix_stage({"app.py": FIXED})
        # The mutation command exits non-zero for its survivors, and the check's own exit code is its.
        self.run_final(act)
        self.assertEqual("passed", self.saved()["final_check"]["result"])
        (entry,) = self.fix_records()
        self.assertEqual(("pass", []), (entry["result"], entry["rules"]))

    def test_a_result_that_cannot_tell_the_ordinary_commands_outcome_is_refused(self) -> None:
        self.to_fix_approval()
        act = self.fix_stage({"app.py": FIXED})
        *ordinary, mutating = act["commands"]
        proc = subprocess.run(mutating, shell=True, cwd=str(self.root), capture_output=True)
        self.assertEqual(1, proc.returncode)
        # The check's exit code may be the mutation command's or an ordinary command's: with only the mutation row,
        # or no row at all, nothing tells which, so the result is neither a pass nor a failure.
        for label, given in (
            ("only the mutation row", {"exit_code": 1, "commands": [{"command": mutating, "exit_code": 1}]}),
            ("no rows", {"exit_code": 1}),
        ):
            with self.subTest(label):
                write_result_for(act, given)
                code, out = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
                self.assertEqual(2, code, out)
                self.assertIn("must give each command its own exit_code", out["error"])
                run = self.saved()
                self.assertEqual("final_checking", run["state"])
                self.assertIsNone(run.get("final_check"))
                self.assertEqual("final-", run["pending_action"]["launch_id"][:6])
                self.assertEqual([], self.fix_records())
        # With a row for each command, the failed mutation run does not fail the ordinary commands.
        rows = [{"command": c, "exit_code": 0} for c in ordinary] + [{"command": mutating, "exit_code": 1}]
        write_result_for(act, {"exit_code": 1, "commands": rows})
        code, out = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "done"), (code, out.get("action")), out)
        run = self.saved()
        self.assertEqual(("passed", 0), (run["final_check"]["result"], run["final_check"]["exit_code"]))
        self.assertNotIn("check_failure", [lo["kind"] for lo in run["leftovers"]])
        self.assertEqual("pass", self.fix_records()[0]["result"])

    def test_a_failing_plan_check_is_still_the_final_checks_failure(self) -> None:
        self.to_fix_approval()
        act = self.fix_stage({"app.py": FIXED})
        self.run_final(act, plan_exit=3)
        run = self.saved()
        self.assertEqual("failed", run["final_check"]["result"])
        self.assertEqual([{"command": PLAN_CHECK, "exit_code": 3}], run["final_check"]["failed"])
        self.assertEqual(("fail", ["G9"]), (self.fix_records()[0]["result"], self.fix_records()[0]["rules"]))
        self.assertEqual(["check_failure", "mutation_survivor"], [lo["kind"] for lo in run["leftovers"]])
        self.assertIn("落ちた（1 件を残りにした。作り直していない）", self.report())

    def test_no_changed_file_means_no_mutation_command_in_the_final_check(self) -> None:
        self.to_fix_approval()
        act = self.fix_stage({})
        self.assertEqual(BASE, act["commands"])
        self.run_final(act)
        run = self.saved()
        self.assertNotIn("final_mutation", run)
        self.assertEqual([], run["leftovers"])
        self.assertEqual(1, len(self.calls()))
        self.assertNotIn("最後の検査の Mutation", self.report())

    def test_a_changed_test_file_alone_runs_nothing(self) -> None:
        self.to_fix_approval()
        act = self.fix_stage({"tests/test_app.py": TEST_FILE}, before={"tests/test_app.py": "x = 0\n"})
        self.assertEqual(BASE, act["commands"])

    def test_an_unreadable_result_makes_no_leftover_and_the_report_says_so(self) -> None:
        self.to_fix_approval("garbage")
        act = self.fix_stage({"app.py": FIXED})
        self.assertEqual(len(BASE) + 1, len(act["commands"]), act)
        self.run_final(act)
        run = self.saved()
        self.assertEqual("passed", run["final_check"]["result"])
        self.assertEqual([], run["leftovers"])
        self.assertEqual("unreadable", run["final_mutation"]["result"])
        text = self.report()
        self.assertIn("- 最後の検査の Mutation: 結果を読めなかった（mutation の結果のファイルを JSON として読めない）。残りは作っていない", text)
        self.assertNotIn("未完了", text)

    def test_with_mutation_off_nothing_is_added_to_the_final_check(self) -> None:
        act = self.to_mutation([])
        self.assertEqual("done", act["action"], act)
        run = self.saved()
        self.assertEqual([], actions._final_mutation(self.root, run, "docs/pbi/results/final-0001"))
        self.assertNotIn("final_mutation", run)


class LeftoverKindTests(unittest.TestCase):
    def test_the_kind_is_known_and_has_its_names_and_what_was_tried(self) -> None:
        self.assertIn("mutation_survivor", state.LEFTOVER_KINDS)
        self.assertEqual("Mutation の生き残り", backlog.KIND_LABELS["mutation_survivor"])
        self.assertEqual("修正の段の後の最後の検査で Mutation の生き残りが残った", backlog.TRIED["mutation_survivor"])
        run: dict = {}
        state.add_leftover(run, "mutation_survivor", "util.py:20 を変えると落ちない", file="util.py")
        self.assertIn("- LO-1 Mutation の生き残り: util.py:20 を変えると落ちない", actions.leftover_lines(run))

    def test_a_survivor_is_new_by_file_line_replacement_and_mutator(self) -> None:
        run = {"mutation": {"found": [{"file": "a.py", "line": 2, "mutator": "M", "replacement": "x"}]}}
        base = {"file": "a.py", "line": 2, "mutator": "M", "replacement": "x"}
        fresh = mutation.new_survivors(run, [
            base,
            {**base, "line": 3},
            {**base, "mutator": "N"},
            {**base, "replacement": "y"},
            {**base, "file": "b.py"},
            {**base, "line": 3},
        ])
        self.assertEqual([("a.py", 3), ("a.py", 2), ("a.py", 2), ("b.py", 2)], [(s["file"], s["line"]) for s in fresh])


if __name__ == "__main__":
    unittest.main()
