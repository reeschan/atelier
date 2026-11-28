"""Mutation (atelier/mutation.py), on temporary git repositories and reports written inside the tests.

fill_command puts the changed files and the report path into the command and leaves out a path a shell would read;
changed_files lists what changed since the base commit (tracked changes and unignored new files, without tests, the
run's records and the excluded files); read_report reads a mutation-testing-report-schema JSON into survivors;
survivor_items makes retrospective items that pass retro.validate_items; report_line is the report's line.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent
if str(SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(SKILLS_DIR))

from atelier import mutation, retro  # noqa: E402


def git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def write(root, rel, text="x = 1\n"):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def mutant(status="Survived", line=3, column=5, name="ArithmeticOperator", replacement="-", mid="1", location=True):
    out = {"id": mid, "mutatorName": name, "replacement": replacement, "status": status}
    if location:
        out["location"] = {"start": {"line": line, "column": column}, "end": {"line": line, "column": column + 1}}
    return out


class FillCommandTest(unittest.TestCase):
    def test_files_and_report_are_filled(self):
        out, left = mutation.fill_command("tool --mutate {files} --out {report}", ["a.py", "b/c.py"], "out/r.json")
        self.assertEqual(out, "tool --mutate a.py b/c.py --out out/r.json")
        self.assertEqual(left, [])

    def test_path_with_space_is_quoted(self):
        out, left = mutation.fill_command("t {files} {report}", ["my dir/a.py", "b.py"], "my report.json")
        self.assertEqual(out, 't "my dir/a.py" b.py "my report.json"')
        self.assertEqual(left, [])

    def test_unsafe_path_is_left_out_and_returned(self):
        out, left = mutation.fill_command("t {files}", ["a.py", "b;rm.py", "c$x.py"], "r.json")
        self.assertEqual(out, "t a.py")
        self.assertEqual(left, ["b;rm.py", "c$x.py"])

    def test_no_files_gives_empty(self):
        out, left = mutation.fill_command("t {files} -o {report}", [], "r.json")
        self.assertEqual(out, "t  -o r.json")
        self.assertEqual(left, [])


class ChangedFilesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        git(self.root, "init", "-q")
        write(self.root, "keep.py")
        write(self.root, "gone.py")
        write(self.root, "edit.py")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "base")
        self.base = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], stdout=subprocess.PIPE, check=True
        ).stdout.decode().strip()

    def test_changes_added_and_untracked_files_in_order(self):
        write(self.root, "edit.py", "x = 2\n")
        write(self.root, "added.py")
        git(self.root, "add", "added.py")
        write(self.root, "src/new.py")
        (self.root / "gone.py").unlink()
        files, reason = mutation.changed_files(self.root, self.base)
        self.assertEqual(reason, "")
        self.assertEqual(files, ["added.py", "edit.py", "src/new.py"])

    def test_committed_changes_since_base_count(self):
        write(self.root, "later.py")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "later")
        files, reason = mutation.changed_files(self.root, self.base)
        self.assertEqual((files, reason), (["later.py"], ""))

    def test_tests_records_excluded_and_ignored_are_left_out(self):
        write(self.root, ".gitignore", "ignored.py\n")
        write(self.root, "ignored.py")
        write(self.root, "tests/test_a.py")
        write(self.root, "b_test.go")
        write(self.root, "docs/pbi/results/r.json", "{}")
        write(self.root, "locked.py")
        write(self.root, "real.py")
        files, reason = mutation.changed_files(self.root, self.base, exclude=["./locked.py"])
        self.assertEqual(reason, "")
        self.assertNotIn("ignored.py", files)
        self.assertEqual(files, [".gitignore", "real.py"])

    def test_git_names_are_kept_as_git_gives_them(self):
        write(self.root, " app.py")
        write(self.root, "app.py")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "two names")
        base = subprocess.run(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"], stdout=subprocess.PIPE, check=True
        ).stdout.decode().strip()
        before = mutation.tree_snapshot(self.root)
        self.assertIn(" app.py", before)
        self.assertIn("app.py", before)
        write(self.root, " app.py", "x = 2\n")
        self.assertEqual(mutation.changed_files(self.root, base), ([" app.py"], ""))
        self.assertEqual(mutation.changed_since(self.root, before), ([" app.py"], ""))

    def test_no_base_commit(self):
        for base in (None, "", "  "):
            files, reason = mutation.changed_files(self.root, base)
            self.assertEqual(files, [])
            self.assertTrue(reason)

    def test_unknown_commit(self):
        files, reason = mutation.changed_files(self.root, "0" * 40)
        self.assertEqual(files, [])
        self.assertTrue(reason)

    def test_not_a_git_work_tree(self):
        with tempfile.TemporaryDirectory() as plain:
            files, reason = mutation.changed_files(plain, self.base)
        self.assertEqual(files, [])
        self.assertTrue(reason)


class ReadReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def report(self, files, name="r.json"):
        path = self.dir / name
        path.write_bytes(json.dumps({"schemaVersion": "1", "files": files}).encode("utf-8"))
        return path

    def test_survived_and_no_coverage_are_survivors(self):
        path = self.report({
            "src/a.py": {"language": "python", "mutants": [
                mutant("Survived", line=3, mid="1"),
                mutant("NoCoverage", line=7, column=2, name="Conditional", replacement="true", mid="2"),
                mutant("Killed", mid="3"),
                mutant("Timeout", mid="4"),
                mutant("CompileError", mid="5"),
                mutant("RuntimeError", mid="6"),
                mutant("Ignored", mid="7"),
            ]},
        })
        result = mutation.read_report(path)
        self.assertTrue(result["readable"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["count_only"], 0)
        self.assertEqual(result["survivors"][0], {
            "file": "src/a.py", "line": 3, "column": 5, "mutator": "ArithmeticOperator",
            "replacement": "-", "status": "Survived", "id": "1",
        })
        self.assertEqual(result["survivors"][1]["status"], "NoCoverage")
        self.assertEqual(result["survivors"][1]["line"], 7)

    def test_survivor_without_location_is_only_counted(self):
        path = self.report({"a.py": {"mutants": [mutant("Survived", location=False), mutant("Survived", mid="2")]}})
        result = mutation.read_report(path)
        self.assertTrue(result["readable"])
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["count_only"], 1)
        self.assertEqual(len(result["survivors"]), 1)

    def test_all_killed_has_no_survivors(self):
        result = mutation.read_report(self.report({"a.py": {"mutants": [mutant("Killed")]}}))
        self.assertTrue(result["readable"])
        self.assertEqual((result["count"], result["survivors"]), (0, []))

    def test_missing_file_not_json_and_no_files(self):
        missing = mutation.read_report(self.dir / "none.json")
        self.assertFalse(missing["readable"])
        self.assertTrue(missing["reason"])
        bad = self.dir / "bad.json"
        bad.write_bytes(b"not json")
        self.assertFalse(mutation.read_report(bad)["readable"])
        self.assertTrue(mutation.read_report(bad)["reason"])
        nofiles = self.dir / "nofiles.json"
        nofiles.write_bytes(b'{"schemaVersion": "1"}')
        result = mutation.read_report(nofiles)
        self.assertFalse(result["readable"])
        self.assertTrue(result["reason"])
        notobj = self.dir / "list.json"
        notobj.write_bytes(b"[]")
        self.assertFalse(mutation.read_report(notobj)["readable"])


class SurvivorItemsTest(unittest.TestCase):
    def run_state(self):
        return {"pbis": [
            {"id": "PBI-1", "targets": ["src/a.py", "tests/test_a.py"]},
            {"id": "PBI-2", "targets": ["src/b.py"]},
            {"id": "PBI-3", "kind": "fix", "targets": ["src/a.py"]},
        ]}

    def survivors(self):
        return [
            {"file": "src/a.py", "line": 3, "column": 5, "mutator": "ArithmeticOperator", "replacement": "-",
             "status": "Survived", "id": "1"},
            {"file": "src/b.py", "line": 9, "column": 1, "mutator": "Conditional", "replacement": "true",
             "status": "NoCoverage", "id": "2"},
        ]

    def test_items_have_the_shape(self):
        items = mutation.survivor_items(self.run_state(), self.survivors())
        self.assertEqual([i["id"] for i in items], ["MU-1", "MU-2"])
        first = items[0]
        self.assertEqual(first["kind"], "unit_gap")
        self.assertIs(first["survivor"], True)
        self.assertEqual((first["file"], first["line"]), ("src/a.py", 3))
        self.assertEqual((first["mutator"], first["replacement"]), ("ArithmeticOperator", "-"))
        self.assertIn("src/a.py", first["what"])
        self.assertIn("3", first["what"])
        self.assertIn("-", first["what"])
        self.assertEqual(first["affects"], {"pbis": ["PBI-1"], "files": ["src/a.py"]})
        self.assertEqual(items[1]["affects"]["pbis"], ["PBI-2"])
        self.assertEqual(
            first["options"], ["要件の穴として聞く", "ユニットの穴として直す", "等価として見送る"]
        )

    def test_numbering_starts_where_asked(self):
        items = mutation.survivor_items(self.run_state(), self.survivors(), start=5)
        self.assertEqual([i["id"] for i in items], ["MU-5", "MU-6"])

    def test_items_are_valid_retro_items(self):
        items = mutation.survivor_items(self.run_state(), self.survivors())
        self.assertEqual(retro.validate_items(items), [])
        self.assertEqual(retro.validate_items(mutation.survivor_items({}, [])), [])

    def test_file_no_pbi_owns_has_no_pbis(self):
        items = mutation.survivor_items(self.run_state(), [dict(self.survivors()[0], file="other.py")])
        self.assertEqual(items[0]["affects"]["pbis"], [])
        self.assertEqual(retro.validate_items(items), [])


class ReportLineTest(unittest.TestCase):
    def line(self, **record):
        return mutation.report_line({"mutation": record})

    def test_no_mutation_gives_nothing(self):
        self.assertEqual(mutation.report_line({}), [])
        self.assertEqual(mutation.report_line({"mutation": {}}), [])
        self.assertEqual(mutation.report_line({"mutation": None}), [])

    def test_survived(self):
        self.assertEqual(
            self.line(result="survived", survivors=3), ["- Mutation: 生き残り 3 件を振り返りの一覧に入れた"]
        )

    def test_survived_with_count_only_and_an_unreadable_report(self):
        record, _ = mutation.outcome([
            {"readable": True, "survivors": [{"file": "a.py", "line": 1}], "count_only": 2},
            {"readable": False, "reason": "JSON でない", "survivors": [], "count_only": 0},
        ])
        self.assertEqual(
            mutation.report_line({"mutation": record}),
            ["- Mutation: 生き残り 1 件を振り返りの一覧に入れた（ほかに位置の無い生き残り 2 件は数だけ。"
             "一部の結果を読めなかった: JSON でない）"],
        )

    def test_passed(self):
        self.assertEqual(self.line(result="passed", survivors=0), ["- Mutation: 生き残りは無かった"])

    def test_unreadable_with_count(self):
        self.assertEqual(
            self.line(result="unreadable", survivors=2, reason="JSON でない"),
            ["- Mutation: 結果を読めなかった（生き残りの数だけ: 2 件）"],
        )

    def test_unreadable_with_reason_only(self):
        self.assertEqual(
            self.line(result="unreadable", survivors=0, reason="結果のファイルが無い"),
            ["- Mutation: 結果を読めなかった（結果のファイルが無い）"],
        )

    def test_skipped(self):
        self.assertEqual(
            self.line(result="skipped", reason="mutation のコマンドが無いため流していない"),
            ["- Mutation: mutation のコマンドが無いため流していない"],
        )
        self.assertEqual(
            self.line(result="skipped"), ["- Mutation: mutation のコマンドが無いため流していない"]
        )
        self.assertEqual(
            self.line(result="skipped", reason="変えたファイルが無い"),
            ["- Mutation: 流していない（変えたファイルが無い）"],
        )


if __name__ == "__main__":
    unittest.main()
