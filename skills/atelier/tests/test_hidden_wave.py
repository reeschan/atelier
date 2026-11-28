"""Hidden cases in the conductor, driven through the CLI in temporary git repositories.

After the survey the run decides hidden_cases; the planner is told where to write the hidden case types (outside the
work tree) and its plan is refused while they are wrong. In a locked run's wave check, after steps (0) to (3), the
requirements the passed PBIs hold get their hidden cases (step (4)): values drawn with a new seed, a copy of the locked
acceptance test file with the hidden rows in place of the shown rows, run, then removed. A PBI that fails only its
hidden cases is carried over once, with a note that names neither the values nor the types; failing them again leaves
the carry-over unresolved without a fix PBI one level up.

The fake acceptance runner reads the acceptance test file (one case per line: ["<id>", a, b, sum]) and runs app.add on
each line, so a build that hard-codes the shown rows passes them and fails the hidden ones. It copies every hidden file
it runs to HIDDEN_SPY, and leaves a stray file in the locked folder when HIDDEN_STRAY is set.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

from atelier import actions, hidden, locks, state  # noqa: E402
from tests.test_acceptance_red import GHERKIN, drive, pass_review, pbis_of, saved  # noqa: E402
from tests.test_acceptance_toggle import UNIT, template_file  # noqa: E402
from tests.test_conductor import VALID_FACTS, init_workspace, run_cli, write_result_for  # noqa: E402
from tests.test_flow_rules import init_git_repo  # noqa: E402
from tests.test_integration import make_pbi, make_plan  # noqa: E402
from tests.test_worker_checks import ticket_of  # noqa: E402

RUNNER = """import json, os, shutil, sys
from pathlib import Path
from xml.sax.saxutils import quoteattr

sys.dont_write_bytecode = True
file, junit = Path(sys.argv[1]), Path(sys.argv[2])
if "_hidden" in file.name:
    spy = os.environ.get("HIDDEN_SPY")
    if spy:
        Path(spy).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, Path(spy) / ("%d-%s" % (len(os.listdir(spy)), file.name)))
    if os.environ.get("HIDDEN_STRAY"):
        (file.parent / "stray.txt").write_text("left behind", encoding="utf-8")
import app
rows, failed = [], False
for line in file.read_text(encoding="utf-8").splitlines():
    line = line.strip().rstrip(",")
    if not line.startswith("["):
        continue
    cid, a, b, total = json.loads(line)
    try:
        got = app.add(a, b)
        inner = "" if got == total else '<failure type="AssertionError" message=%s/>' % quoteattr("assert %r == %r" % (got, total))
    except NotImplementedError:
        inner = '<failure type="NotImplementedError" message="NotImplementedError"/>'
    except Exception as exc:
        inner = "<error type=%s message=%s/>" % (quoteattr(type(exc).__name__), quoteattr(repr(exc)))
    failed = failed or bool(inner)
    rows.append('<testcase classname="acc" name=%s>%s</testcase>' % (quoteattr("test_R1[%s]" % cid), inner))
junit.parent.mkdir(parents=True, exist_ok=True)
junit.write_text('<?xml version="1.0"?><testsuites><testsuite name="acc">' + "".join(rows) + "</testsuite></testsuites>", encoding="utf-8")
raise SystemExit(1 if failed else 0)
"""
COMMAND = f'"{sys.executable}" fake_hidden.py {{file}} {{junit}}'
ACCEPTANCE = {"id": "c1", "text": "run one acceptance file", "source": "Makefile:3", "kind": "acceptance", "command": COMMAND}
PBI_CHECK = f'"{sys.executable}" ok.py'
TEST_FILE = "acceptance/r1.cases"
HIDDEN_FILE = "acceptance/r1_hidden.cases"
SHOWN = [("R1-1", 1, 2, 3), ("R1-2", 2, 2, 4), ("R1-3", 3, 2, 5)]
TEST_TEXT = "# R1: add a and b\n" + "".join(json.dumps(list(row)) + "\n" for row in SHOWN)
STUB = "def add(a, b):\n    raise NotImplementedError\n"
BUILT = "def add(a, b):\n    return a + b\n"
# Passes the shown rows only.
HARDCODED = "def add(a, b):\n    return {(1, 2): 3, (2, 2): 4, (3, 2): 5}[(a, b)]\n"
# The texts are this test's own (the planner's prompt has its own examples).
TYPE = {"a": "int -47..43", "b": "int 1..8", "sum": "=b+a"}
TYPE_TEXTS = ("int -47..43", "int 1..8", "=b+a")


def types_file(*kinds: dict) -> dict:
    return {"schema": hidden.SCHEMA, "requirements": {"R1": list(kinds)}}


def hidden_plan(spare: int = 1, shared: bool = False) -> dict:
    """Acceptance PBI-1 writes R1's tests and stub PBI-2 places app.add. Build PBI-3 holds every case of R1; build
    PBI-4 holds none and needs nothing; build PBI-5 needs PBI-3. With shared, PBI-4 holds R1's last case."""
    acc = {**make_pbi("PBI-1", targets=[TEST_FILE]), "kind": "acceptance", "checks": [PBI_CHECK]}
    stub = {**make_pbi("PBI-2", targets=["app.py"]), "kind": "stub", "checks": [PBI_CHECK]}
    build = {**make_pbi("PBI-3", depends_on=["PBI-1", "PBI-2"], targets=["app.py"]), "checks": [PBI_CHECK]}
    other = {**make_pbi("PBI-4", targets=["other.py"]), "checks": [PBI_CHECK]}
    after = {**make_pbi("PBI-5", depends_on=["PBI-3"], targets=["more.py"]), "checks": [PBI_CHECK]}
    obj = make_plan([acc, stub, build, other, after])
    obj["checks"] = [PBI_CHECK]
    obj["interfaces"] = [{"module": "app", "name": "add"}]
    obj["scenarios"] = [{
        "id": "R1",
        "text": "要件 R1",
        "mode": "normal",
        "gherkin": GHERKIN,
        "cases": [
            {"id": cid, "values": {"a": a, "b": b, "sum": s}, "pbi": "PBI-4" if shared and cid == SHOWN[-1][0] else "PBI-3", "needs": []}
            for cid, a, b, s in SHOWN
        ],
        "spare_count": spare,
    }]
    return obj


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return proc.stdout.decode("utf-8").rstrip()


def types_line(act: dict) -> str:
    prompt = Path(act["prompt"]).read_text(encoding="utf-8")
    field = "Hidden case types: "
    return next(ln for ln in prompt.splitlines() if ln.startswith(field))[len(field):]


class HiddenWaveTests(unittest.TestCase):
    def setUp(self) -> None:
        dirs = []
        for _ in range(4):
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            dirs.append(Path(tmp.name).resolve())
        self.root, self.locks_home, self.hidden_home, self.spy = dirs
        env = patch.dict(os.environ, {locks.HOME_ENV: str(self.locks_home), hidden.HOME_ENV: str(self.hidden_home), "HIDDEN_SPY": str(self.spy)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HIDDEN_STRAY", None)

    # --- Helpers -------------------------------------------------------------------------------------------------

    def to_planner(self, tmpl: bool | None = None) -> dict:
        """Start a run with the fake runner, answer the survey and skip the interview; give back the planner's launch."""
        init_git_repo(self.root)
        (self.root / "fake_hidden.py").write_text(RUNNER, encoding="utf-8")
        (self.root / "ok.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        _, goal, spec = init_workspace(self.root)
        args = ["start", "--root", str(self.root), "--goal-file", str(goal), "--spec", str(spec)]
        if tmpl is not None:
            args += ["--template", str(template_file(self.root, hidden_cases=tmpl))]
        code, out = run_cli(*args)
        self.assertEqual(0, code, out)
        _, act = run_cli("next", "--root", str(self.root))
        write_result_for(act, {**VALID_FACTS, "commands": [UNIT, ACCEPTANCE]})
        code, act = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual(0, code, act)
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "skip")
        self.assertEqual((0, "planner"), (code, act.get("role")), act)
        return act

    def return_plan(self, act: dict, obj: dict, types: dict | None) -> tuple[int, dict]:
        """The planner writes its types file (when given) where the prompt says, and returns its plan."""
        if types is not None:
            Path(types_line(act)).write_text(json.dumps(types), encoding="utf-8")
        write_result_for(act, obj)
        return run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])

    def lock_and_launch(self, *, tmpl: bool | None = None, types: dict | None = None, shared: bool = False) -> dict:
        """Approve the plan (spare_count 0 when hidden cases are off), build the acceptance stage, pass the Red check
        and the review, lock, and give back the launch of the first build wave (PBI-3 and PBI-4)."""
        act = self.to_planner(tmpl)
        obj = hidden_plan(spare=0 if tmpl is False else 1, shared=shared)
        code, ask = self.return_plan(act, obj, types if types is not None else (None if tmpl is False else types_file(TYPE)))
        self.assertEqual((0, "plan_approval"), (code, ask.get("kind")), ask)
        code, act = run_cli("answer", "--root", str(self.root), "--choice", "approve")
        self.assertEqual(0, code, act)
        (self.root / ".git" / "info").mkdir(parents=True, exist_ok=True)
        (self.root / ".git" / "info" / "attributes").write_bytes(b"*.cases text eol=lf\n")
        (self.root / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.root / TEST_FILE).write_bytes(TEST_TEXT.encode("utf-8"))
        (self.root / "app.py").write_bytes(STUB.encode("utf-8"))
        for launch in act["launches"] if act["action"] == "launches" else [act]:
            write_result_for(launch, {"status": "ok", "acceptance_files": {"R1": TEST_FILE}} if launch["pbi"] == "PBI-1" else {"status": "ok"})
        code, check = run_cli("done", "--root", str(self.root), "--launch-id", act["launch_id"])
        self.assertEqual((0, "check"), (code, check.get("action")), check)
        launch = pass_review(self.root, drive(self.root))
        self.assertTrue(saved(self.root)["lock"])
        self.assertEqual({"PBI-3", "PBI-4"}, set(pbis_of(launch)))
        return launch

    def build(self, launch: dict, source: str) -> dict:
        """The fake workers: app.py as given (PBI-3 or its fix PBI), other.py and more.py for the others."""
        (self.root / "app.py").write_bytes(source.encode("utf-8"))
        for pid, name in (("PBI-4", "other.py"), ("PBI-5", "more.py")):
            if pid in pbis_of(launch):
                (self.root / name).write_bytes(b"y = 1\n")
        write_result_for(launch, {"status": "ok"})
        code, nxt = run_cli("done", "--root", str(self.root), "--launch-id", launch["launch_id"])
        self.assertEqual(0, code, nxt)
        return nxt

    def base(self) -> Path:
        return hidden.base_dir(self.root, saved(self.root)["run_id"])

    def records(self) -> list[dict]:
        return hidden.read_records(self.base(), saved(self.root)["run_id"])

    def values_files(self) -> list[dict]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.base().glob("hidden-*.json"))]

    def spied(self) -> list[str]:
        return [p.read_text(encoding="utf-8") for p in sorted(self.spy.iterdir())]

    def assert_hidden_file_gone(self) -> None:
        run = saved(self.root)
        self.assertFalse((self.root / HIDDEN_FILE).exists())
        self.assertEqual("", git(self.root, "status", "--porcelain", "--untracked-files=all", "--", "acceptance"))
        locked_blob = git(self.root, "rev-parse", f"{run['lock']['commit']}:{TEST_FILE}")
        self.assertEqual(locked_blob, git(self.root, "hash-object", "--", TEST_FILE))

    def assert_nothing_leaked(self) -> None:
        """No hidden case id, seed or type is in run.json, docs/pbi/results, docs/pbi/prompts, record.jsonl or REPORT.md."""
        secrets = list(TYPE_TEXTS)
        for kept in self.values_files():
            secrets.append(str(kept["seed"]))
            secrets += [case["id"] for cases in kept["rows"].values() for case in cases]
        self.assertGreater(len(secrets), len(TYPE_TEXTS))
        docs = self.root / "docs" / "pbi"
        files = [p for p in docs.rglob("*") if p.is_file()]
        self.assertTrue(any(p.name == "run.json" for p in files) and any(p.name == "REPORT.md" for p in files))
        for path in files:
            text = path.read_bytes().decode("utf-8", "replace")
            for secret in secrets:
                self.assertNotIn(secret, text, f"{secret!r} in {path}")

    # --- The planner and the plan's form ------------------------------------------------------------------------

    def test_the_planner_is_told_where_to_write_the_types_and_wrong_types_are_refused(self) -> None:
        act = self.to_planner()
        run = saved(self.root)
        self.assertEqual((True, None), (run["hidden_cases"], run["hidden_reason"]))
        path = Path(types_line(act))
        self.assertEqual(hidden.types_path(self.root, run["run_id"]).resolve(), path)
        self.assertTrue(path.is_absolute())
        self.assertFalse(path.is_relative_to(self.root))
        for label, types, needle in (
            ("no file", None, "控えの型のファイルがありません"),
            ("division", types_file({**TYPE, "sum": "=b/a"}), "式に + - *"),
            ("a call", types_file({**TYPE, "sum": "=abs(b)"}), "式に + - *"),
            ("an undefined name", types_file({**TYPE, "sum": "=b+c"}), "未定義の変数"),
            ("too many types", types_file(TYPE, TYPE), "数（2）が spare_count（1）と違います"),
        ):
            with self.subTest(label):
                if path.exists():
                    path.unlink()
                code, out = self.return_plan(act, hidden_plan(), types)
                self.assertEqual(2, code, out)
                self.assertIn(needle, out["error"])
                self.assertEqual("planning", saved(self.root)["state"])
        code, ask = self.return_plan(act, hidden_plan(), types_file(TYPE))
        self.assertEqual((0, "plan_approval"), (code, ask.get("kind")), ask)
        page = Path(ask["draft"]).read_text(encoding="utf-8")
        self.assertIn("| 控え (hidden_cases) | 入り | なし |", page)
        self.assertIn("控え: 1 件", page)
        # The types are only in their file outside the work tree.
        docs = self.root / "docs" / "pbi"
        for file in [p for p in docs.rglob("*") if p.is_file()]:
            text = file.read_bytes().decode("utf-8", "replace")
            for secret in TYPE_TEXTS:
                self.assertNotIn(secret, text, f"{secret!r} in {file}")

    def test_a_run_with_hidden_cases_off_tells_the_planner_so_and_checks_its_waves_as_before(self) -> None:
        act = self.to_planner(tmpl=False)
        run = saved(self.root)
        self.assertEqual((False, "テンプレートで切った"), (run["hidden_cases"], run["hidden_reason"]))
        self.assertEqual("off", types_line(act))
        # The planner is told to set every spare_count to 0, so a positive one is refused (no types file is asked for).
        code, out = self.return_plan(act, hidden_plan(spare=1), None)
        self.assertEqual(2, code, out)
        self.assertIn("要件 R1 の spare_count が 1 です", out["error"])
        self.assertNotIn("控えの型のファイルがありません", out["error"])
        self.assertEqual("planning", saved(self.root)["state"])
        # The planner's types are not read when hidden cases are off, so the plan goes on without a types file.
        code, ask = self.return_plan(act, hidden_plan(spare=0), None)
        self.assertEqual((0, "plan_approval"), (code, ask.get("kind")), ask)
        self.assertIn("| 控え (hidden_cases) | 切り | テンプレートで切った |", Path(ask["draft"]).read_text(encoding="utf-8"))

    def test_a_saved_run_without_the_field_has_hidden_cases_off(self) -> None:
        self.assertFalse(actions.hidden_on({"acceptance_first": True}))
        self.assertFalse(actions.hidden_on({"acceptance_first": False, "hidden_cases": True}))
        self.assertTrue(actions.hidden_on({"acceptance_first": True, "hidden_cases": True}))

    # --- The wave check -----------------------------------------------------------------------------------------

    def test_a_correct_build_passes_its_hidden_cases_and_the_hidden_file_is_removed(self) -> None:
        check = self.build(self.lock_and_launch(), BUILT)
        self.assertEqual(("check", "wave"), (check["action"], check.get("stage")))
        nxt = drive(self.root)
        run = saved(self.root)
        self.assertEqual({"PBI-3": "passed", "PBI-4": "passed"}, {p["id"]: p["status"] for p in run["pbis"] if p["id"] in ("PBI-3", "PBI-4")})
        self.assertEqual(["PBI-5"], pbis_of(nxt))
        self.assertEqual([], run.get("carry_overs") or [])
        self.assertNotIn("hidden_check", run)
        (line,) = self.records()
        self.assertEqual(
            {"run": run["run_id"], "wave": 1, "pbi": "PBI-3", "shown": 3, "hidden": 1, "hidden_failed": 0, "sent_back": False, "hardcoded": None},
            line,
        )
        self.assert_hidden_file_gone()

        # The hidden file ran in the locked file's folder with new rows only, drawn from the type.
        (ran,) = self.spied()
        shown = {tuple(row[1:]) for row in SHOWN}
        rows = [json.loads(ln) for ln in ran.splitlines() if ln.startswith("[")]
        self.assertEqual(1, len(rows))
        for cid, a, b, total in rows:
            self.assertNotIn((a, b, total), shown)
            self.assertNotIn(cid, [row[0] for row in SHOWN])
            self.assertTrue(-47 <= a <= 43 and 1 <= b <= 8 and total == a + b)
        for cid, *_ in SHOWN:
            self.assertNotIn(cid, ran)
        (kept,) = self.values_files()
        self.assertEqual([{"id": cid, "values": {"a": a, "b": b, "sum": total}} for cid, a, b, total in rows], kept["rows"]["R1"])
        # The check's result and JUnit XML are outside the work tree, under the hidden cases' folder.
        hidden_check = next(h for h in run["hidden_runs"])
        self.assertTrue((self.base() / hidden_check["check"] / "result.json").is_file())
        self.assertTrue((self.base() / hidden_check["check"] / "1.xml").is_file())
        self.assertFalse((self.root / "docs" / "pbi" / "results" / hidden_check["check"]).exists())

    def test_a_hardcoded_build_is_sent_back_once_by_its_hidden_cases_and_left_unresolved_the_second_time(self) -> None:
        check = self.build(self.lock_and_launch(), HARDCODED)
        self.assertEqual("wave", check.get("stage"))
        fix = drive(self.root)
        run = saved(self.root)
        # PBI-3 passed every shown case and failed its hidden case: it is carried over; PBI-4 passed.
        self.assertEqual(("carried", "passed"), (state.get_pbi(run, "PBI-3")["status"], state.get_pbi(run, "PBI-4")["status"]))
        (co,) = run["carry_overs"]
        note = f"{actions.HIDDEN_HEADER}\n- PBI-3: {actions.HIDDEN_NOTE}"
        self.assertEqual((["PBI-3"], note, 1), (co["pbis"], co["output"], co["tries"]))
        self.assertEqual([actions.HIDDEN_RULE], run["last_failed_rules"])
        self.assertEqual(["CO-1-FIX"], pbis_of(fix))
        ticket = ticket_of(fix)
        self.assertEqual(note, ticket["carry_over"]["output"])
        self.assertEqual(["PBI-3"], run["hidden_sent_back"])
        self.assert_hidden_file_gone()
        first = self.records()
        self.assertEqual([("PBI-3", 1, 1, True, None)], [(r["pbi"], r["hidden"], r["hidden_failed"], r["sent_back"], r["hardcoded"]) for r in first])

        # The fix worker keeps the hard-coded rows: the hidden case fails again, and the carry-over is left unresolved
        # without a fix PBI one level up. PBI-5, which needs PBI-3, is held with it; PBI-4 had passed.
        level = state.get_pbi(run, "CO-1-FIX")["level"]
        self.assertEqual("wave", self.build(fix, HARDCODED).get("stage"))
        drive(self.root)
        run = saved(self.root)
        statuses = {p["id"]: p["status"] for p in run["pbis"]}
        self.assertEqual({"PBI-3": "held", "CO-1-FIX": "held", "PBI-5": "held", "PBI-4": "passed"}, {k: statuses[k] for k in ("PBI-3", "CO-1-FIX", "PBI-5", "PBI-4")})
        (co,) = run["carry_overs"]
        self.assertEqual(("unresolved", 1), (co["status"], co["tries"]))
        self.assertEqual(level, state.get_pbi(run, "CO-1-FIX")["level"])
        (item,) = run["unresolved"]
        self.assertEqual(("carry_over", "CO-1", ["CO-1-FIX", "PBI-3", "PBI-5"]), (item["kind"], item["carry_over"], sorted(item["held_pbis"])))
        self.assertIn(actions.HIDDEN_AGAIN, item["reason"])
        self.assertEqual("reviewing", run["state"])
        self.assertEqual(
            [("PBI-3", 1, True), ("CO-1-FIX", 1, False)], [(r["pbi"], r["hidden_failed"], r["sent_back"]) for r in self.records()]
        )
        self.assertEqual([1, 2], [r["wave"] for r in self.records()])
        # Each wave check drew its values with a new seed, kept outside the work tree only.
        seeds = [kept["seed"] for kept in self.values_files()]
        self.assertEqual(2, len(set(seeds)))
        self.assert_hidden_file_gone()

        report = actions._write_report(self.root, run).read_text(encoding="utf-8")
        self.assertIn(hidden.report_lines(self.records())[0], report)
        self.assertIn("差し戻し 1 回", report)
        self.assert_nothing_leaked()

    def test_a_file_left_in_the_locked_folder_stops_the_check_and_asks_the_user(self) -> None:
        self.build(self.lock_and_launch(), BUILT)
        os.environ["HIDDEN_STRAY"] = "1"
        ask = drive(self.root)
        os.environ.pop("HIDDEN_STRAY")
        run = saved(self.root)
        self.assertEqual(("asking_guard", "guard", "checking"), (run["state"], ask.get("kind"), run["return_state"]))
        self.assertEqual(actions.HIDDEN_FAULT_RULE, run["guard_issue"]["rule"])
        self.assertIn(actions.HIDDEN_STOP, run["guard_issue"]["detail"])
        self.assertIn("acceptance/stray.txt", run["guard_issue"]["detail"])
        # No worker is sent back for it, and the wave waits for its hidden cases.
        self.assertEqual("built", state.get_pbi(run, "PBI-3")["status"])
        self.assertEqual([], run.get("carry_overs") or [])
        self.assertEqual([], self.records())
        self.assertFalse((self.root / HIDDEN_FILE).exists())

        # A retry while the stray file is still there is refused: the next check's baseline would take it in.
        self.assertEqual(["acceptance/stray.txt"], run["guard_issue"]["leftover_files"])
        code, out = run_cli("answer", "--root", str(self.root), "--choice", "retry")
        self.assertEqual(2, code, out)
        self.assertIn("acceptance/stray.txt", out["error"])
        self.assertEqual("asking_guard", saved(self.root)["state"])

        # Once the stray file is gone, a retry makes the hidden cases anew and the wave goes on.
        (self.root / "acceptance" / "stray.txt").unlink()
        code, check = run_cli("answer", "--root", str(self.root), "--choice", "retry")
        self.assertEqual((0, "check", "hidden"), (code, check.get("action"), check.get("stage")), check)
        nxt = drive(self.root)
        self.assertEqual(["PBI-5"], pbis_of(nxt))
        self.assertEqual("passed", state.get_pbi(saved(self.root), "PBI-3")["status"])
        self.assertEqual([("PBI-3", 0)], [(r["pbi"], r["hidden_failed"]) for r in self.records()])
        self.assertEqual(2, len(self.spied()))
        self.assert_hidden_file_gone()

    def test_a_failed_attempt_to_make_the_hidden_check_takes_its_hidden_copy_away(self) -> None:
        self.build(self.lock_and_launch(), BUILT)
        with patch.object(hidden, "write_values", side_effect=OSError("disk full")):
            code, out = run_cli("drive", "--root", str(self.root))
        self.assertEqual(2, code, out)
        self.assertIn("hidden: disk full", out["error"])
        # The copy this attempt wrote is gone, so the next attempt makes it anew and runs it.
        self.assert_hidden_file_gone()
        nxt = drive(self.root)
        self.assertEqual(["PBI-5"], pbis_of(nxt))
        self.assertEqual([("PBI-3", 1, 0)], [(r["pbi"], r["hidden"], r["hidden_failed"]) for r in self.records()])
        self.assertEqual(1, len(self.spied()))
        self.assert_hidden_file_gone()

    def test_a_copy_left_partly_written_by_a_failed_write_is_taken_away(self) -> None:
        self.build(self.lock_and_launch(), BUILT)
        real = hidden.write_case_groups

        def partly(root, locked_file, groups):
            (Path(root) / hidden.hidden_name(locked_file)).write_bytes(b'["half')
            raise OSError("disk full")

        with patch.object(hidden, "write_case_groups", side_effect=partly):
            code, out = run_cli("drive", "--root", str(self.root))
        self.assertEqual(2, code, out)
        self.assertIn("hidden: disk full", out["error"])
        self.assert_hidden_file_gone()
        self.assertIs(real, hidden.write_case_groups)
        nxt = drive(self.root)
        self.assertEqual(["PBI-5"], pbis_of(nxt))
        self.assertEqual([("PBI-3", 1, 0)], [(r["pbi"], r["hidden"], r["hidden_failed"]) for r in self.records()])
        self.assert_hidden_file_gone()

    def test_a_failed_hidden_record_write_does_not_write_the_wave_records_twice(self) -> None:
        self.build(self.lock_and_launch(), HARDCODED)
        with patch.object(hidden, "append_record", side_effect=OSError("disk full")):
            code, out = run_cli("drive", "--root", str(self.root))
        self.assertEqual(2, code, out)
        self.assertIn("hidden: disk full", out["error"])
        pending = saved(self.root)["pending_action"]
        self.assertEqual("hidden", pending.get("stage"))
        # Once storage is back, done reads the same result again and settles the wave once.
        code, nxt = run_cli("done", "--root", str(self.root), "--launch-id", pending["launch_id"])
        self.assertEqual(0, code, nxt)
        self.assertEqual(["CO-1-FIX"], pbis_of(nxt))
        lines = (self.root / "docs" / "pbi" / "record.jsonl").read_text(encoding="utf-8").splitlines()
        wave = [e for e in map(json.loads, lines) if e.get("type") == "check" and e.get("stage") == "build" and e.get("pbi") in ("PBI-3", "PBI-4")]
        self.assertEqual([("PBI-3", "fail"), ("PBI-4", "pass")], sorted((e["pbi"], e["result"]) for e in wave))
        self.assertEqual([("PBI-3", 1, True)], [(r["pbi"], r["hidden_failed"], r["sent_back"]) for r in self.records()])
        self.assert_hidden_file_gone()

    def test_a_first_hidden_failure_after_the_fix_limit_is_still_sent_back_once(self) -> None:
        # PBI-3 fails its shown cases, and so does its fix PBI: the fix limit is used up on ordinary failures.
        check =self.build(self.lock_and_launch(), STUB)
        self.assertEqual("wave", check.get("stage"))
        fix = drive(self.root)
        self.assertEqual(["CO-1-FIX"], pbis_of(fix))
        self.build(fix, STUB)
        fix = drive(self.root)
        self.assertEqual(["CO-1-FIX"], pbis_of(fix))
        (co,) = saved(self.root)["carry_overs"]
        self.assertEqual(state.FIX_PBI_TRIES, co["tries"])
        # The last fix passes the shown cases and fails R1's hidden cases for the first time: it is sent back.
        self.build(fix, HARDCODED)
        fix = drive(self.root)
        run = saved(self.root)
        self.assertEqual(["CO-1-FIX"], pbis_of(fix))
        (co,) = run["carry_overs"]
        self.assertEqual(("open", state.FIX_PBI_TRIES + 1), (co["status"], co["tries"]))
        self.assertEqual([], run.get("unresolved") or [])
        self.assertEqual([("CO-1-FIX", 1, True)], [(r["pbi"], r["hidden_failed"], r["sent_back"]) for r in self.records()])
        # Failing R1's hidden cases again is held as unresolved.
        self.build(fix, HARDCODED)
        drive(self.root)
        run = saved(self.root)
        (co,) = run["carry_overs"]
        self.assertEqual("unresolved", co["status"])
        (item,) = run["unresolved"]
        self.assertIn(actions.HIDDEN_AGAIN, item["reason"])
        self.assert_hidden_file_gone()

    def test_a_requirement_shared_by_two_pbis_counts_its_hidden_cases_once_and_fails_both(self) -> None:
        check = self.build(self.lock_and_launch(shared=True), HARDCODED)
        self.assertEqual("wave", check.get("stage"))
        drive(self.root)
        run = saved(self.root)
        # R1's one hidden case ran once: its counts are on the line of one of its PBIs only (the first in the wave), and
        # both PBIs that hold R1 failed with it.
        lines = self.records()
        self.assertEqual({"PBI-3", "PBI-4"}, {r["pbi"] for r in lines})
        self.assertEqual(
            [(3, 1, 1, True), (3, 0, 0, True)],
            [(r["shown"], r["hidden"], r["hidden_failed"], r["sent_back"]) for r in lines],
        )
        self.assertEqual(("carried", "carried"), (state.get_pbi(run, "PBI-3")["status"], state.get_pbi(run, "PBI-4")["status"]))
        self.assertEqual(["R1"], run["hidden_sent_back_requirements"])
        self.assertIn("控えのケース 1 件、控えで落ちた 1 件、差し戻し 2 回", hidden.report_lines(self.records())[0])
        self.assert_hidden_file_gone()

    def test_without_hidden_cases_a_hardcoded_build_passes_the_wave_as_before(self) -> None:
        check = self.build(self.lock_and_launch(tmpl=False), HARDCODED)
        nxt = drive(self.root)
        run = saved(self.root)
        self.assertEqual("check", check["action"])
        self.assertEqual("passed", state.get_pbi(run, "PBI-3")["status"])
        self.assertEqual(["PBI-5"], pbis_of(nxt))
        self.assertEqual(([], [], []), (self.spied(), run.get("hidden_runs") or [], self.records()))


class HiddenTargetTests(unittest.TestCase):
    """Which requirements a wave check runs the hidden cases of."""

    def run_with(self, scenarios: list[dict], **extra: object) -> dict:
        return {
            "acceptance_first": True,
            "hidden_cases": True,
            "lock": {"commit": "0" * 40},
            "scenarios": scenarios,
            "pbis": [{"id": "PBI-3", "status": "built"}, {"id": "PBI-4", "status": "built"}],
            "wave_cases": [{"check": "check-0009", "passed": ["R1-1", "R1-2", "R2-1", "R3-1", "R4-1", "R5-1", "R6-1"]}],
            **extra,
        }

    @staticmethod
    def scenario(rid: str, mode: str = "normal", spare: int = 1, pbi: str = "PBI-3", cases: int = 1, **extra: object) -> dict:
        return {"id": rid, "mode": mode, "spare_count": spare, "cases": [{"id": f"{rid}-{n}", "pbi": pbi} for n in range(1, cases + 1)], **extra}

    def test_only_normal_locked_resolved_requirements_with_spares_whose_shown_cases_passed(self) -> None:
        scenarios = [
            self.scenario("R1", cases=2),
            self.scenario("R2", mode="light"),
            self.scenario("R3", mode="light-no-red"),
            self.scenario("R4", spare=0),
            self.scenario("R5", no_lock=True),
            self.scenario("R6", pbi="PBI-4"),
            self.scenario("R7"),
        ]
        run = self.run_with(scenarios, red={"R6": {"status": "passed"}})
        groups = [{"file": f"acceptance/{sc['id']}.cases", "requirements": [sc["id"]]} for sc in scenarios if sc["id"] != "R5"]
        pending = {"launch_id": "check-0009", "wave": {"pbis": ["PBI-3", "PBI-4"], "groups": groups}}
        # R7's shown case did not pass; PBI-4 failed steps (0) to (3), so R6 has no passed PBI.
        self.assertEqual(
            [{"requirement": "R1", "file": "acceptance/R1.cases", "pbis": ["PBI-3"]}],
            actions.hidden_targets(run, pending, ["PBI-3"]),
        )
        self.assertEqual(["R1", "R6"], [t["requirement"] for t in actions.hidden_targets(run, pending, ["PBI-3", "PBI-4"])])
        run["red"] = {"R1": {"status": "unresolved"}}
        self.assertEqual(["R6"], [t["requirement"] for t in actions.hidden_targets(run, pending, ["PBI-3", "PBI-4"])])
        for off in ({"hidden_cases": False}, {"acceptance_first": False}, {"hidden_cases": None}):
            with self.subTest(off=off):
                self.assertEqual([], actions.hidden_targets({**run, **off}, pending, ["PBI-3", "PBI-4"]))


if __name__ == "__main__":
    unittest.main()
