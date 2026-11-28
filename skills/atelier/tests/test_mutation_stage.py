"""The mutation stage (running_mutation) in the conductor, driven through the CLI in temporary git repositories.

After the survey the run decides whether mutation runs (survey.decide_mutation). After E2E, with mutation on and a
mutation command, the run goes to running_mutation once: the mutation command runs on the files the run changed, with
{report} under docs/pbi/results/<check id>/, and the survivors of its JSON report (mutation-testing-report-schema)
join the retrospective list as unit_gap items with survivor true. The triage gives each survivor a gap, which becomes
its kind. Mutation off, no mutation command, no changed file or an unreadable report skip it, and the report says so.

The fake mutation command is a small Python script outside the work tree. It writes a report for the files it is
given (the mode, the first argument, says which), and keeps each call's files in calls.jsonl beside it.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

from atelier import actions, flow, mutation, retro, state  # noqa: E402
from tests.test_acceptance_toggle import template_file  # noqa: E402
from tests.test_conductor import VALID_FACTS, init_workspace, make_valid_plan, run_cli, write_result_for  # noqa: E402
from tests.test_flow_rules import init_git_repo  # noqa: E402

SCRIPT = """import json, sys
from pathlib import Path

sys.dont_write_bytecode = True
mode, report, files = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
with Path(__file__).with_name("calls.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(files) + "\\n")
report.parent.mkdir(parents=True, exist_ok=True)
if mode == "garbage":
    report.write_text("{not json", encoding="utf-8")
    raise SystemExit(0)


def mutant(mid, status, mutator, replacement, line):
    item = {"id": mid, "mutatorName": mutator, "replacement": replacement, "status": status}
    if mode != "noloc":
        item["location"] = {"start": {"line": line, "column": 5}, "end": {"line": line, "column": 9}}
    return item


mutants = [
    mutant("1", "Survived", "ArithmeticOperator", "a - b", 2),
    mutant("2", "Killed", "BooleanLiteral", "False", 2),
    mutant("3", "NoCoverage", "ReturnValue", "None", 1),
    mutant("4", "Survived", "StringLiteral", "''", 3),
    mutant("5", "Timeout", "BlockStatement", "{}", 1),
]
body = {
    "schemaVersion": "1",
    "thresholds": {"high": 80, "low": 60},
    "files": {name: {"language": "python", "source": "", "mutants": mutants} for name in files},
}
report.write_text(json.dumps(body), encoding="utf-8")
# Some tools exit non-zero when mutants survive; the stage goes by the report, not the exit code.
raise SystemExit(1 if mode == "survive" else 0)
"""
BUILT = "def add(a, b):\n    return a + b\n"
PLAN_CHECK = "python -m unittest"


def facts_with(*commands: dict) -> dict:
    return {**VALID_FACTS, "commands": list(commands)}


class MutationStageTests(unittest.TestCase):
    def setUp(self) -> None:
        dirs = []
        for _ in range(3):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            dirs.append(Path(tmp.name).resolve())
        # The work tree, the run's inputs (goal, spec, template) and the fake tool live in separate folders.
        self.root, self.inputs, self.tool = dirs
        self.script = self.tool / "fake_mutation.py"
        self.script.write_text(SCRIPT, encoding="utf-8")

    # --- Helpers -------------------------------------------------------------------------------------------------

    def command(self, mode: str) -> dict:
        text = f'"{sys.executable}" "{self.script}" {mode} {{report}} {{files}}'
        return {"id": "mu1", "text": "mutation testing", "source": "Makefile:9", "kind": "mutation", "command": text}

    def calls(self) -> list[list[str]]:
        path = self.tool / "calls.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def saved(self) -> dict:
        return state.load_state(self.root)

    def to_plan_approval(self, commands: list[dict], *, tmpl: Path | None = None) -> dict:
        """Start a run in a git repository, answer the survey with these commands, skip the interview and return the
        plan approval question for a one-PBI plan without E2E commands."""
        init_git_repo(self.root)
        _, goal, spec = init_workspace(self.inputs)
        args = ["start", "--root", str(self.root), "--goal-file", str(goal), "--spec", str(spec)]
        if tmpl is not None:
            args += ["--template", str(tmpl)]
        code, out = run_cli(*args)
        self.assertEqual(0, code, out)
        _, act = run_cli("next", "--root", str(self.root))
        self.assertEqual("surveyor", act.get("role"), act)
        write_result_for(act, facts_with(*commands))
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual(0, code, act)
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "skip")
        self.assertEqual((0, "planner"), (code, act.get("role")), act)
        obj = make_valid_plan([{"id": "PBI-1", "title": "add", "targets": ["app.py"]}])
        obj["checks"] = [PLAN_CHECK]
        obj["e2e"] = []
        write_result_for(act, obj)
        code, ask = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "plan_approval"), (code, ask.get("kind")), ask)
        return ask

    def to_mutation(self, commands: list[dict], *, change: bool = True, tmpl: Path | None = None) -> dict:
        """Approve the plan, build PBI-1 (changing app.py unless change is False), pass the wave check and the final
        review with no findings; E2E has no commands. Return the next action."""
        self.to_plan_approval(commands, tmpl=tmpl)
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "approve")
        self.assertEqual((0, "worker"), (code, act.get("role")), act)
        if change:
            (self.root / "app.py").write_bytes(BUILT.encode("utf-8"))
        write_result_for(act, {"status": "ok"})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "check"), (code, act.get("action")), act)
        write_result_for(act, {"exit_code": 0})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "reviewer"), (code, act.get("role")), act)
        write_result_for(act, {"schema": "atelier.findings/1", "findings": []})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual(0, code, act)
        return act

    def drive(self) -> dict:
        code, out = run_cli("drive", "--root", str(self.root))
        self.assertEqual(0, code, out)
        return out["next"]

    def report(self) -> str:
        return (self.root / "docs" / "pbi" / "REPORT.md").read_text(encoding="utf-8")

    # --- The survey's decision and the plan page ------------------------------------------------------------------

    def test_the_survey_decides_mutation_and_the_plan_page_shows_it(self) -> None:
        ask = self.to_plan_approval([self.command("survive")])
        run = self.saved()
        self.assertTrue(run["mutation_enabled"])
        self.assertIsNone(run["mutation_reason"])
        self.assertEqual([self.command("survive")["command"]], run["mutation_commands"])
        page = Path(ask["draft"]).read_text(encoding="utf-8")
        mutation_row = next(line for line in page.splitlines() if line.startswith("| Mutation (mutation)"))
        self.assertIn("入り", mutation_row)
        checks_row = next(line for line in page.splitlines() if line.startswith("| Mutation |"))
        self.assertIn("fake_mutation.py", checks_row)
        self.assertIn("E2E → Mutation → 振り返り", page)

    def test_template_off_turns_mutation_off_and_the_report_says_so(self) -> None:
        tmpl = template_file(self.inputs, mutation=False)
        act = self.to_mutation([self.command("survive")], tmpl=tmpl)
        run = self.saved()
        self.assertFalse(run["mutation_enabled"])
        self.assertEqual("テンプレートで切った", run["mutation_reason"])
        self.assertEqual("done", act["action"], act)
        self.assertNotIn("running_mutation", [h["to"] for h in run["history"]])
        self.assertEqual({"from": "running_e2e", "event": "e2e_done", "to": flow.AFTER_E2E}, next(
            h for h in run["history"] if h["from"] == "running_e2e"
        ))
        self.assertEqual("skipped", run["mutation"]["result"])
        self.assertEqual([], self.calls())
        report = self.report()
        self.assertIn("- Mutation: 流していない（テンプレートで切った）", report)
        self.assertIn("- 飛ばした機械の検査: E2E（コマンドが無い）\n", report)
        page = (self.root / "docs" / "pbi" / "questions" / "plan_approval.md").read_text(encoding="utf-8")
        self.assertIn("テンプレートで切った", next(ln for ln in page.splitlines() if ln.startswith("| Mutation (mutation)")))

    def test_no_mutation_command_skips_the_stage_and_lists_it_as_skipped(self) -> None:
        act = self.to_mutation([])
        run = self.saved()
        self.assertFalse(run["mutation_enabled"])
        self.assertEqual("done", act["action"], act)
        self.assertEqual({"result": "skipped", "survivors": 0, "reason": mutation.NO_COMMAND_TEXT, "cause": "no_command"}, run["mutation"])
        report = self.report()
        self.assertIn(f"- Mutation: {mutation.NO_COMMAND_TEXT}", report)
        self.assertIn("- 飛ばした機械の検査: E2E（コマンドが無い）、Mutation（コマンドが無い）", report)

    # --- The stage ----------------------------------------------------------------------------------------------

    def test_survivors_join_the_list_and_the_triage_gap_becomes_their_kind(self) -> None:
        act = self.to_mutation([self.command("survive")])
        self.assertEqual(("check", "mutation"), (act["action"], act.get("stage")), act)
        run = self.saved()
        self.assertEqual("running_mutation", run["state"])
        (command,) = act["commands"]
        report_path = act["mutation"]["reports"][0]
        self.assertTrue(report_path.startswith(f"docs/pbi/results/{act['launch_id']}/"), report_path)
        self.assertTrue(report_path.endswith(".json"))
        self.assertIn(report_path, command)
        self.assertNotIn("{files}", command)
        self.assertEqual(["app.py"], act["mutation"]["files"])

        planner = self.drive()
        self.assertEqual(("launch", "planner"), (planner["action"], planner.get("role")), planner)
        self.assertEqual([["app.py"]], self.calls())
        run = self.saved()
        self.assertEqual("triaging", run["state"])
        self.assertIn({"from": "running_mutation", "event": "mutation_done", "to": "triaging"}, run["history"])
        self.assertEqual("survived", run["mutation"]["result"])
        self.assertEqual(3, run["mutation"]["survivors"])
        self.assertEqual(1, run["mutation"]["exit_code"])
        items = retro.load_items(run)
        self.assertEqual(["MU-1", "MU-2", "MU-3"], [i["id"] for i in items])
        for item in items:
            self.assertEqual(("unit_gap", True, "app.py"), (item["kind"], item["survivor"], item["file"]))
            self.assertEqual(["PBI-1"], item["affects"]["pbis"])
        self.assertEqual([2, 1, 3], [i["line"] for i in items])
        self.assertEqual({"unit_gap": 3}, run["retro"]["kinds"])

        # A survivor without a gap is refused.
        write_result_for(planner, {
            "schema": "atelier.triage/1",
            "items": [{"id": f"MU-{n}", "decision": "fix", "reason": "test it"} for n in (1, 2, 3)],
        })
        code, err = run_cli("done", "--root", str(self.root), "--launch-id", planner["launch_id"])
        self.assertEqual(2, code, err)
        self.assertIn("gap", err["error"])
        # A gap against its rule (an equivalent one that is fixed) is refused too.
        write_result_for(planner, {
            "schema": "atelier.triage/1",
            "items": [
                {"id": "MU-1", "decision": "fix", "reason": "test it", "gap": "unit_gap"},
                {"id": "MU-2", "decision": "ask", "reason": "the spec says nothing", "gap": "requirement_gap"},
                {"id": "MU-3", "decision": "fix", "reason": "same output", "gap": "equivalent"},
            ],
        })
        code, err = run_cli("done", "--root", str(self.root), "--launch-id", planner["launch_id"])
        self.assertEqual(2, code, err)
        self.assertIn("equivalent", err["error"])

        write_result_for(planner, {
            "schema": "atelier.triage/1",
            "items": [
                {"id": "MU-1", "decision": "fix", "reason": "test it", "gap": "unit_gap"},
                {"id": "MU-2", "decision": "ask", "reason": "the spec says nothing", "gap": "requirement_gap"},
                {"id": "MU-3", "decision": "skip", "reason": "same output", "gap": "equivalent"},
            ],
        })
        code, ask = run_cli("done", "--root", str(self.root), "--launch-id", planner["launch_id"])
        self.assertEqual((0, "fix_approval"), (code, ask.get("kind")), ask)
        run = self.saved()
        fixed = {i["id"]: i for i in run["fix_list"]}
        self.assertEqual(("unit_gap", "unit_gap"), (fixed["MU-1"]["kind"], fixed["MU-1"]["gap"]))
        self.assertEqual([("MU-2", "requirement_gap")], [(i["id"], i["kind"]) for i in run["triage_ask_items"]])
        self.assertEqual([("MU-3", "unit_gap", "equivalent")], [(i["id"], i["kind"], i["gap"]) for i in run["triage_skipped"]])
        page = Path(ask["draft"]).read_text(encoding="utf-8")
        self.assertIn("| 種類 | ユニットの穴 |", page)
        self.assertIn("| 種類 | 要件の穴 |", page)
        self.assertIn("等価", page)

        # The fix stage and the final check run once; Mutation is not run again.
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "approve")
        self.assertEqual((0, "worker"), (code, act.get("role")), act)
        write_result_for(act, {"status": "ok"})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "check"), (code, act.get("action")), act)
        self.assertNotIn("fake_mutation.py", " ".join(act["commands"]))
        write_result_for(act, {"exit_code": 0})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "done"), (code, act.get("action")), act)
        run = self.saved()
        self.assertEqual(1, [h["to"] for h in run["history"]].count("running_mutation"))
        self.assertEqual(1, len(self.calls()))
        self.assertIn("- Mutation: 生き残り 3 件を振り返りの一覧に入れた", self.report())

    def test_an_unreadable_report_adds_no_item_and_the_report_says_so(self) -> None:
        act = self.to_mutation([self.command("garbage")])
        self.assertEqual("mutation", act.get("stage"), act)
        done = self.drive()
        self.assertEqual("done", done["action"], done)
        run = self.saved()
        self.assertEqual("unreadable", run["mutation"]["result"])
        self.assertIsNone(run["mutation"]["survivors"])
        self.assertEqual(0, run["retro"]["count"])
        self.assertEqual(1, len(self.calls()))
        self.assertIn("- Mutation: 結果を読めなかった（mutation の結果のファイルを JSON として読めない）", self.report())

    def test_survivors_without_a_location_are_only_counted(self) -> None:
        self.to_mutation([self.command("noloc")])
        done = self.drive()
        self.assertEqual("done", done["action"], done)
        run = self.saved()
        self.assertEqual(("unreadable", 3), (run["mutation"]["result"], run["mutation"]["survivors"]))
        self.assertEqual(0, run["retro"]["count"])
        self.assertIn("- Mutation: 結果を読めなかった（生き残りの数だけ: 3 件）", self.report())

    def test_no_changed_file_skips_the_check(self) -> None:
        act = self.to_mutation([self.command("survive")], change=False)
        self.assertEqual("done", act["action"], act)
        run = self.saved()
        self.assertIn({"from": "running_e2e", "event": "e2e_done", "to": "running_mutation"}, run["history"])
        self.assertIn({"from": "running_mutation", "event": "mutation_done", "to": "triaging"}, run["history"])
        self.assertEqual(("skipped", mutation.NO_FILES_TEXT), (run["mutation"]["result"], run["mutation"]["reason"]))
        self.assertEqual([], self.calls())
        self.assertIn(f"- Mutation: {mutation.NO_FILES_TEXT}", self.report())


class MutationRulesTests(unittest.TestCase):
    def run_state(self, root: Path) -> dict:
        run = state.new_run_state(root, root / "goal.md", None)
        run["approvals"].update({"spec": True, "plan": True})
        return run

    def test_entering_the_mutation_stage_twice_is_refused(self) -> None:
        run = self.run_state(Path("."))
        run.update({"state": "running_e2e", "mutation_enabled": True, "mutation_commands": ["mut {files} {report}"]})
        flow.apply_event(run, "e2e_done")
        flow.apply_event(run, "mutation_done")
        run["state"] = "running_e2e"
        with self.assertRaises(flow.InvariantError):
            flow.apply_event(run, "e2e_done")
        # Nothing goes from the mutation stage back to the fix stage or E2E.
        self.assertEqual(
            [], [t for t in flow.TRANSITIONS if t.source == "running_mutation" and t.target in ("fixing", "running_e2e")]
        )

    def test_a_resume_after_a_question_is_not_a_second_entry(self) -> None:
        run = self.run_state(Path("."))
        run.update({"state": "running_e2e", "mutation_enabled": True, "mutation_commands": ["mut {files} {report}"]})
        flow.apply_event(run, "e2e_done")
        flow.apply_event(run, "budget_exceeded")
        self.assertEqual("running_mutation", flow.apply_event(run, "resume"))

    def test_a_saved_run_without_the_fields_has_mutation_off(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = self.run_state(root)
            run.update({"state": "running_e2e", "acceptance_first": False})
            actions.finish_e2e(root, run, None)
            self.assertEqual("reporting", run["state"])
            self.assertNotIn("mutation", run)
            self.assertEqual([], mutation.report_line(run))
            self.assertEqual("E2E（コマンドが無い）", actions.skipped_check_text(run))
            presentation, _ = actions._build_presentation({**run, "active_template": {"name": "t"}}, "plan")
            self.assertIs(False, presentation["mutation_enabled"])

    def test_survivor_ids_pass_the_ids_already_on_the_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run = self.run_state(root)
            taken = retro.make_item("review", "MU-1", what="a.py:1 の指摘", why="why", affects_files=["a.py"])
            retro.write(root, run, [taken], [])
            survivors = [{"file": "a.py", "line": 3, "mutator": "ArithmeticOperator", "replacement": "a - b", "status": "Survived"}]
            added = retro.add_survivors(root, run, lambda start: mutation.survivor_items(run, survivors, start))
            self.assertEqual(["MU-2"], [i["id"] for i in added])
            self.assertEqual(["MU-1", "MU-2"], [i["id"] for i in retro.load_items(run)])
            self.assertEqual(["MU-2"], retro.survivor_ids(retro.load_items(run)))


if __name__ == "__main__":
    unittest.main()
