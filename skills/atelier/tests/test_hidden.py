"""Hidden cases (atelier/hidden.py), on temporary folders and temporary git repositories.

The types file is checked against the plan's scenarios (validate_types: the schema, the requirements, the number of
types, the light modes, the columns, the int ranges and the expressions, read with ast and never evaluated). The
hidden rows drawn from the types (generate) are none of the shown rows, keep to their ranges, expressions, fresh
strings and fixed values, and are the same for the same seed. The hidden file (write_case_file) is a copy of the
locked file in the same folder with the shown rows of a Gherkin Examples table or a pytest parametrize list replaced
by the hidden rows, and the locked file keeps every byte. remove_case_file deletes it and what came from its name, and
names the other new files of the folder. The seed, the values and the record are kept under ATELIER_HIDDEN_HOME,
outside the work tree, and the report's line has neither values nor types.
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

from atelier import acceptance, hidden, locks, state  # noqa: E402


def scenario(rid="R1", mode="normal", spare=1, cases=None):
    cases = cases if cases is not None else [
        {"id": f"{rid}-1", "values": {"a": 1, "b": 2, "sum": 3}, "pbi": "PBI-2"},
        {"id": f"{rid}-2", "values": {"a": 2, "b": 2, "sum": 4}, "pbi": "PBI-2"},
    ]
    return {"id": rid, "text": "add", "mode": mode, "spare_count": spare, "cases": cases}


def types_file(requirements):
    return {"schema": hidden.SCHEMA, "requirements": requirements}


GOOD_TYPE = {"a": "int -9..9", "b": "int 1..5", "sum": "=a+b"}


def git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    return proc.stdout.decode("utf-8")


def init_repo(root: Path) -> None:
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")


class ValidateTypesTests(unittest.TestCase):
    def test_a_right_file_has_no_errors(self):
        scs = [scenario("R1", spare=2), scenario("R2", spare=0), scenario("R3", mode="light", spare=0)]
        obj = types_file(
            {
                "R1": [GOOD_TYPE, {"a": "int 3..3", "b": {"value": 7}, "sum": "=-(a - 2) * 3"}],
            }
        )
        self.assertEqual(hidden.validate_types(obj, scs), [])

    def test_fixed_values_and_fresh_are_right(self):
        cases = [{"id": "R1-1", "values": {"name": "ann", "n": 1, "ok": True}, "pbi": "PBI-2"}]
        obj = types_file({"R1": [{"name": "fresh", "n": "int 1..3", "ok": False}]})
        self.assertEqual(hidden.validate_types(obj, [scenario(cases=cases)]), [])

    def assertRejected(self, obj, scs=None):
        errors = hidden.validate_types(obj, scs if scs is not None else [scenario()])
        self.assertTrue(errors, obj)
        self.assertTrue(all(isinstance(e, str) and e for e in errors))
        return errors

    def test_wrong_schema(self):
        self.assertRejected({"schema": "atelier.hidden_types/2", "requirements": {"R1": [GOOD_TYPE]}})

    def test_unknown_requirement(self):
        self.assertRejected(types_file({"R1": [GOOD_TYPE], "R9": [GOOD_TYPE]}))

    def test_count_differs_from_spare_count(self):
        self.assertRejected(types_file({"R1": [GOOD_TYPE, GOOD_TYPE]}))
        self.assertRejected(types_file({}))
        self.assertEqual(hidden.validate_types(types_file({}), [scenario(spare=0)]), [])

    def test_light_modes_have_no_types(self):
        for mode in ("light", "light-no-red"):
            self.assertRejected(types_file({"R1": [GOOD_TYPE]}), [scenario(mode=mode, spare=1)])

    def test_columns_must_match(self):
        self.assertRejected(types_file({"R1": [{"a": "int 1..2", "b": "int 1..2"}]}))
        self.assertRejected(types_file({"R1": [{**GOOD_TYPE, "c": 1}]}))

    def test_bad_int_ranges(self):
        for spec in ("int 5..1", "int a..b", "int 1.5..3", "int 1..", "int"):
            self.assertRejected(types_file({"R1": [{**GOOD_TYPE, "a": spec}]}))

    def test_negative_ranges_are_right(self):
        obj = types_file({"R1": [{**GOOD_TYPE, "a": "int -20..-10"}]})
        self.assertEqual(hidden.validate_types(obj, [scenario()]), [])

    def test_expressions_outside_plus_minus_times(self):
        for expr in ("=a/b", "=a**b", "=a%b", "=a//b", "=a<b", "=abs(a)", "=a.real", "=a[0]", "=a if b else 1",
                     "=1.5*a", "='x'", "=+a", "=a and b", "=", "=a +", "=(lambda: 1)()", "=__import__('os')"):
            errors = self.assertRejected(types_file({"R1": [{**GOOD_TYPE, "sum": expr}]}))
            self.assertFalse(any(expr[1:] in e for e in errors if expr[1:]), errors)

    def test_expression_names_must_be_int_columns_of_the_type(self):
        cases = [{"id": "R1-1", "values": {"a": 1, "s": "x", "k": 5, "e": 2, "out": 3}, "pbi": "PBI-2"}]
        base = {"a": "int 1..9", "s": "fresh", "k": 5, "e": "=a+1", "out": "=a"}
        self.assertEqual(hidden.validate_types(types_file({"R1": [base]}), [scenario(cases=cases)]), [])
        for name in ("zz", "s", "k", "e"):
            self.assertRejected(types_file({"R1": [{**base, "out": f"=a+{name}"}]}), [scenario(cases=cases)])

    def test_expressions_are_not_evaluated(self):
        with patch("builtins.eval", side_effect=AssertionError("eval")), patch("builtins.exec", side_effect=AssertionError("exec")):
            self.assertEqual(hidden.validate_types(types_file({"R1": [GOOD_TYPE]}), [scenario()]), [])
            self.assertRejected(types_file({"R1": [{**GOOD_TYPE, "sum": "=__import__('os').getcwd()"}]}))
            rows, problems = hidden.generate([GOOD_TYPE], scenario()["cases"], 1)
            self.assertEqual(problems, [])

    def test_docstring_names_the_form(self):
        doc = hidden.__doc__
        for word in ("atelier.hidden_types/1", "requirements", "int A..B", "fresh", '"="', '{"value": X}', "fixed"):
            self.assertIn(word, doc)

    def test_check_types_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "types.json"
            self.assertTrue(hidden.check_types_file(path, [scenario()]))
            self.assertEqual(hidden.check_types_file(path, [scenario(spare=0)]), [])
            path.write_text("{not json", encoding="utf-8")
            self.assertTrue(hidden.check_types_file(path, [scenario()]))
            path.write_text(json.dumps(types_file({"R1": [GOOD_TYPE]})), encoding="utf-8")
            self.assertEqual(hidden.check_types_file(path, [scenario()]), [])


class GenerateTests(unittest.TestCase):
    def setUp(self):
        self.shown = scenario()["cases"]
        self.shown_ids = [c["id"] for c in self.shown]

    def test_one_case_per_type_none_of_the_shown_rows(self):
        types = [GOOD_TYPE, GOOD_TYPE, GOOD_TYPE]
        for seed in range(30):
            cases, problems = hidden.generate(types, self.shown, seed)
            self.assertEqual(problems, [])
            self.assertEqual(len(cases), 3)
            ids = [c["id"] for c in cases]
            self.assertEqual(len(set(ids)), 3)
            for case in cases:
                self.assertEqual(set(case), {"id", "values"})
                self.assertNotIn(case["id"], self.shown_ids)
                self.assertIsNone(acceptance.match_case_id(case["id"], self.shown_ids))
                for sid in self.shown_ids:
                    self.assertIsNone(acceptance.match_case_id(sid, [case["id"]]))
                values = case["values"]
                self.assertNotIn(values, [c["values"] for c in self.shown])
                self.assertTrue(-9 <= values["a"] <= 9)
                self.assertTrue(1 <= values["b"] <= 5)
                self.assertNotIn(values["a"], (1, 2))
                self.assertNotIn(values["b"], (2,))
                self.assertEqual(values["sum"], values["a"] + values["b"])

    def test_the_same_seed_gives_the_same_rows(self):
        types = [GOOD_TYPE, {"a": "int -1000000..1000000", "b": "int 1..5", "sum": "=a*b-3"}]
        self.assertEqual(hidden.generate(types, self.shown, 42), hidden.generate(types, self.shown, 42))
        self.assertEqual(hidden.generate(types, self.shown, "seed"), hidden.generate(types, self.shown, "seed"))
        drawn = {json.dumps(hidden.generate(types, self.shown, s)[0], sort_keys=True) for s in range(10)}
        self.assertGreater(len(drawn), 1)

    def test_a_range_without_other_values_may_take_the_shown_value(self):
        cases, problems = hidden.generate([{"a": "int 1..1", "b": "int 1..9", "sum": "=a+b"}], self.shown, 3)
        self.assertEqual(problems, [])
        self.assertEqual(cases[0]["values"]["a"], 1)
        self.assertNotIn(cases[0]["values"]["b"], (2,))

    def test_fresh_and_fixed_columns(self):
        shown = [
            {"id": "R2-1", "values": {"name": "alice", "n": 1, "tag": "x"}},
            {"id": "R2-2", "values": {"name": "bob", "n": 12, "tag": "y"}},
        ]
        for seed in range(20):
            cases, problems = hidden.generate([{"name": "fresh", "n": "int 1..3", "tag": {"value": "x"}}], shown, seed)
            self.assertEqual(problems, [])
            values = cases[0]["values"]
            self.assertIsInstance(values["name"], str)
            for case in shown:
                for value in case["values"].values():
                    self.assertNotIn(values["name"], str(value))
            self.assertEqual(values["tag"], "x")
            self.assertIn(values["n"], (2, 3))

    def test_a_type_that_cannot_differ_comes_back_with_a_reason(self):
        types = [{"a": 1, "b": 2, "sum": 3}, {"a": "int 1..1", "b": 2, "sum": "=a+2"}, GOOD_TYPE]
        cases, problems = hidden.generate(types, self.shown, 5)
        self.assertEqual(len(cases), 1)
        self.assertEqual(len(problems), 2)
        self.assertIn("1 件目", problems[0])
        self.assertIn("2 件目", problems[1])


GHERKIN = (
    "Feature: add\r\n"
    "  Scenario Outline: add <id>\r\n"
    "    When add <a> and <b>\r\n"
    "    Then the sum is <sum>\r\n"
    "    Examples:\r\n"
    "      | id   | a | b | sum |\r\n"
    "      | R1-1 | 1 | 2 | 3   |\r\n"
    "      | R1-2 | 2 | 2 | 4   |\r\n"
    "\r\n"
    "  # R1-1 and R1-2 are the shown cases\r\n"
)

PYTEST = '''"""Acceptance tests for R1."""
import pytest

from app import add


@pytest.mark.parametrize(
    "case_id, a, b, total",
    [
        ("R1-1", 1, 2, 3),
        ("R1-2", 2, 2, 4)
    ],
)
def test_add(case_id, a, b, total):
    assert add(a, b) == total
'''


class WriteCaseFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "acceptance").mkdir()
        self.shown = [{"id": c["id"], "values": c["values"]} for c in scenario()["cases"]]

    def tearDown(self):
        self.tmp.cleanup()

    def test_names(self):
        self.assertEqual(hidden.hidden_name("tests/test_r1.py"), "tests/test_r1_hidden.py")
        self.assertEqual(hidden.hidden_name("web/r1.test.ts"), "web/r1_hidden.test.ts")
        self.assertEqual(hidden.hidden_name("r1.feature"), "r1_hidden.feature")

    def rows(self, n=2):
        cases, problems = hidden.generate([GOOD_TYPE] * n, self.shown, 7)
        self.assertEqual(problems, [])
        return cases

    def test_gherkin_examples(self):
        locked = self.root / "acceptance" / "r1.feature"
        locked.write_bytes(GHERKIN.encode("utf-8"))
        rows = self.rows(3)
        rel, problems = hidden.write_case_file(self.root, "acceptance/r1.feature", self.shown, rows)
        self.assertEqual(problems, [])
        self.assertEqual(rel, "acceptance/r1_hidden.feature")
        self.assertEqual(locked.read_bytes(), GHERKIN.encode("utf-8"))
        made = (self.root / rel).read_bytes().decode("utf-8")
        self.assertNotIn("| R1-1 |", made)
        self.assertNotIn("| R1-2 |", made)
        self.assertNotIn("\n", made.replace("\r\n", ""))
        table = [line for line in made.split("\r\n") if line.strip().startswith("|")]
        self.assertEqual(table[0].strip(), "| id   | a | b | sum |")
        self.assertEqual(len(table), 4)
        for line, row in zip(table[1:], rows):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            values = row["values"]
            self.assertEqual(cells, [row["id"], str(values["a"]), str(values["b"]), str(values["sum"])])
        self.assertIn("Scenario Outline: add <id>", made)

    def test_pytest_parametrize(self):
        locked = self.root / "acceptance" / "test_r1.py"
        locked.write_bytes(PYTEST.encode("utf-8"))
        rows = self.rows(3)
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", self.shown, rows)
        self.assertEqual(problems, [])
        self.assertEqual(rel, "acceptance/test_r1_hidden.py")
        self.assertEqual(locked.read_bytes(), PYTEST.encode("utf-8"))
        made = (self.root / rel).read_text(encoding="utf-8")
        self.assertNotIn("R1-1", made)
        self.assertNotIn("R1-2", made)
        compile(made, "test_r1_hidden.py", "exec")
        listed = made.split("[\n", 1)[1].split("\n    ],", 1)[0].strip().splitlines()
        self.assertEqual(len(listed), 3)
        for line, row in zip(listed, rows):
            v = row["values"]
            want = f'("{row["id"]}", {v["a"]}, {v["b"]}, {v["sum"]})'
            self.assertEqual(line.strip().rstrip(","), want)
        self.assertTrue(listed[0].rstrip().endswith(","))
        self.assertFalse(listed[-1].rstrip().endswith(","))

    def test_values_not_on_the_rows(self):
        text = 'CASES = {\n    "R1-1": "data/r1-1.json",\n    "R1-2": "data/r1-2.json",\n}\n'
        locked = self.root / "acceptance" / "test_r1.py"
        locked.write_text(text, encoding="utf-8")
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", self.shown, self.rows())
        self.assertIsNone(rel)
        self.assertTrue(problems)
        self.assertFalse((self.root / "acceptance" / "test_r1_hidden.py").exists())
        self.assertEqual(locked.read_text(encoding="utf-8"), text)

    def test_two_cases_on_one_line(self):
        text = '@pytest.mark.parametrize("case_id, a, b, total", [("R1-1", 1, 2, 3), ("R1-2", 2, 2, 4)])\n'
        (self.root / "acceptance" / "test_r1.py").write_text(text, encoding="utf-8")
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", self.shown, self.rows())
        self.assertIsNone(rel)
        self.assertTrue(problems)

    def test_structured_fixed_values_are_python_literals_in_python(self):
        (self.root / "acceptance" / "test_r1.py").write_text(PYTEST, encoding="utf-8")
        kind = {"a": "int -9..9", "b": [None, True], "sum": {"value": {"k": None}}}
        rows, problems = hidden.generate([kind], self.shown, 3)
        self.assertEqual(problems, [])
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", self.shown, rows)
        self.assertEqual(problems, [])
        made = (self.root / rel).read_text(encoding="utf-8")
        compile(made, "test_r1_hidden.py", "exec")
        self.assertIn(f'("{rows[0]["id"]}", {rows[0]["values"]["a"]}, [None, True], {{"k": None}})', made)
        self.assertNotIn("null", made)

    def test_structured_fixed_values_are_json_literals_elsewhere(self):
        text = 'test.each([\n  ["R1-1", 1, 2, 3],\n  ["R1-2", 2, 2, 4],\n])("add %s", (id, a, b, sum) => {});\n'
        (self.root / "acceptance" / "r1.test.js").write_text(text, encoding="utf-8")
        rows, _ = hidden.generate([{"a": "int -9..9", "b": [None, True], "sum": "=a"}], self.shown, 3)
        rel, problems = hidden.write_case_file(self.root, "acceptance/r1.test.js", self.shown, rows)
        self.assertEqual(problems, [])
        self.assertIn(", [null, true], ", (self.root / rel).read_text(encoding="utf-8"))

    def test_one_entry_without_a_comma_becomes_several_entries(self):
        text = (
            "import pytest\n\n\n"
            '@pytest.mark.parametrize("case_id, a, b, total", [\n'
            '    pytest.param("R1-1", 1, 2, 3, id="R1-1")\n'
            "])\n"
            "def test_add(case_id, a, b, total):\n"
            "    assert a + b == total\n"
        )
        (self.root / "acceptance" / "test_r1.py").write_text(text, encoding="utf-8")
        shown = self.shown[:1]
        rows, _ = hidden.generate([GOOD_TYPE] * 3, shown, 5)
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", shown, rows)
        self.assertEqual(problems, [])
        made = (self.root / rel).read_text(encoding="utf-8")
        compile(made, "test_r1_hidden.py", "exec")
        entries = [line.strip() for line in made.splitlines() if line.strip().startswith("pytest.param(")]
        self.assertEqual(len(entries), 3)
        self.assertTrue(all(e.endswith(",") for e in entries[:-1]))
        self.assertFalse(entries[-1].endswith(","))

    def test_the_comma_goes_before_a_trailing_comment(self):
        for source, sep in (("test_r1.py", "#"), ("r1.test.js", "//")):
            with self.subTest(source=source):
                if source.endswith(".py"):
                    text = (
                        '@pytest.mark.parametrize("case_id, a, b, total", [\n'
                        f'    pytest.param("R1-1", 1, 2, 3, id="R1-1")  {sep} the "#" case, note\n'
                        "])\n"
                        "def test_add(case_id, a, b, total):\n"
                        "    assert a + b == total\n"
                    )
                else:
                    text = f'test.each([\n  ["R1-1", 1, 2, 3]  {sep} the "//" case, note\n])("add %s", (id, a, b, sum) => {{}});\n'
                (self.root / "acceptance" / source).write_text(text, encoding="utf-8")
                shown = self.shown[:1]
                rows, _ = hidden.generate([GOOD_TYPE] * 3, shown, 5)
                rel, problems = hidden.write_case_file(self.root, f"acceptance/{source}", shown, rows)
                self.assertEqual(problems, [])
                made = (self.root / rel).read_text(encoding="utf-8")
                if source.endswith(".py"):
                    compile(made, "test_r1_hidden.py", "exec")
                entries = [ln.strip() for ln in made.splitlines() if rows[0]["id"] in ln or rows[-1]["id"] in ln or rows[1]["id"] in ln]
                self.assertEqual(len(entries), 3)
                codes = [e.split(f"  {sep} ")[0] for e in entries]
                self.assertTrue(all(c.endswith(",") for c in codes[:-1]), entries)
                self.assertFalse(codes[-1].endswith(","), entries)
                self.assertTrue(all(e.endswith(f'{sep} the "{sep}" case, note') for e in entries), entries)

    def test_a_requirement_that_cannot_be_written_leaves_its_sibling_written(self):
        text = (
            '@pytest.mark.parametrize("case_id, a, b, total", [\n'
            '    ("R1-1", 1, 2, 3),\n'
            '    ("R1-2", 2, 2, 4),\n'
            "])\n"
            "def test_add(case_id, a, b, total):\n"
            "    assert a + b == total\n\n\n"
            '@pytest.mark.parametrize("case_id", ["R2-1"], indirect=True)\n'
            "def test_times(case_id):\n"
            "    pass\n"
        )
        (self.root / "acceptance" / "test_r1.py").write_text(text, encoding="utf-8")
        shown2 = [{"id": "R2-1", "values": {"a": 3, "b": 4, "product": 12}}]
        rows1, _ = hidden.generate([GOOD_TYPE] * 2, self.shown, 1)
        rows2, _ = hidden.generate([{"a": "int 1..9", "b": "int 1..9", "product": "=a*b"}], shown2, 2)
        rel, problems, skipped = hidden.write_case_groups(
            self.root, "acceptance/test_r1.py", [(self.shown, rows1), (shown2, rows2)]
        )
        self.assertEqual(("acceptance/test_r1_hidden.py", []), (rel, problems))
        self.assertEqual([1], list(skipped))
        self.assertTrue(skipped[1])
        made = (self.root / rel).read_text(encoding="utf-8")
        compile(made, "test_r1_hidden.py", "exec")
        for row in rows1:
            self.assertIn(f'("{row["id"]}", ', made)
        self.assertNotIn('("R1-1", ', made)
        # The requirement that could not be written keeps its shown row as it was, with no hidden row.
        self.assertIn('["R2-1"]', made)
        self.assertNotIn(rows2[0]["id"], made)

    def test_two_requirements_in_one_feature_file_keep_their_own_outlines(self):
        text = (
            "Feature: math\n"
            "  Scenario Outline: add <id>\n"
            "    When add <a> and <b>\n"
            "    Then the sum is <sum>\n"
            "    Examples:\n"
            "      | id   | a | b | sum |\n"
            "      | R1-1 | 1 | 2 | 3   |\n"
            "      | R1-2 | 2 | 2 | 4   |\n"
            "\n"
            "  Scenario Outline: times <id>\n"
            "    When multiply <a> and <b>\n"
            "    Then the product is <product>\n"
            "    Examples:\n"
            "      | id   | a | b | product |\n"
            "      | R2-1 | 3 | 4 | 12      |\n"
        )
        (self.root / "acceptance" / "math.feature").write_text(text, encoding="utf-8")
        shown2 = [{"id": "R2-1", "values": {"a": 3, "b": 4, "product": 12}}]
        rows1, _ = hidden.generate([GOOD_TYPE] * 2, self.shown, 1)
        rows2, _ = hidden.generate([{"a": "int 1..9", "b": "int 1..9", "product": "=a*b"}], shown2, 2)
        rel, problems = hidden.write_case_file(
            self.root, "acceptance/math.feature", [*self.shown, *shown2], [*rows1, *rows2],
            groups=[(self.shown, rows1), (shown2, rows2)],
        )
        self.assertEqual(problems, [])
        made = (self.root / rel).read_text(encoding="utf-8")
        add, times = made.split("Scenario Outline: times")
        for row in rows1:
            v = row["values"]
            self.assertIn(f"| {row['id']} | {v['a']} | {v['b']} | {v['sum']}", add)
            self.assertNotIn(row["id"], times)
        for row in rows2:
            self.assertIn(f"| {row['id']} | ", times)
            self.assertNotIn(row["id"], add)
        for cid in ("R1-1", "R1-2", "R2-1"):
            self.assertNotIn(f"| {cid} |", made)
        self.assertIn("| id   | a | b | product |", times)


class RemoveCaseFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        init_repo(self.root)
        folder = self.root / "acceptance"
        folder.mkdir()
        (folder / "test_r1.py").write_text(PYTEST, encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "lock")
        (folder / "notes.txt").write_text("already here\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        before = hidden.untracked(self.root, "acceptance")
        self.assertEqual(before, ["acceptance/notes.txt"])
        shown = [{"id": c["id"], "values": c["values"]} for c in scenario()["cases"]]
        rows, _ = hidden.generate([GOOD_TYPE], shown, 1)
        rel, problems = hidden.write_case_file(self.root, "acceptance/test_r1.py", shown, rows)
        self.assertEqual(problems, [])
        return before, rel

    def test_removes_the_file_and_what_came_from_its_name(self):
        before, rel = self.make()
        folder = self.root / "acceptance"
        (folder / "test_r1_hidden.cpython-313.pyc").write_bytes(b"cache")
        (folder / "snap").mkdir()
        (folder / "snap" / "test_r1_hidden.py.snap").write_text("snap\n", encoding="utf-8")
        (folder / "__pycache__").mkdir()
        (folder / "__pycache__" / "test_r1_hidden.cpython-313-pytest-8.pyc").write_bytes(b"ignored cache")
        self.assertEqual(hidden.remove_case_file(self.root, rel, before), [])
        self.assertFalse((self.root / rel).exists())
        self.assertFalse((folder / "test_r1_hidden.cpython-313.pyc").exists())
        self.assertFalse((folder / "snap").exists())
        self.assertFalse((folder / "__pycache__" / "test_r1_hidden.cpython-313-pytest-8.pyc").exists())
        self.assertTrue((folder / "notes.txt").exists())
        self.assertEqual(git(self.root, "status", "--porcelain", "--", "acceptance/test_r1.py"), "")

    def test_names_other_new_files(self):
        before, rel = self.make()
        (self.root / "acceptance" / "extra.log").write_text("x\n", encoding="utf-8")
        self.assertEqual(hidden.remove_case_file(self.root, rel, before), ["acceptance/extra.log"])
        self.assertFalse((self.root / rel).exists())
        self.assertTrue((self.root / "acceptance" / "extra.log").exists())

    def test_a_tracked_file_is_never_deleted(self):
        self.assertEqual(hidden.remove_case_file(self.root, "acceptance/test_r1.py", []), ["acceptance/test_r1.py"])
        self.assertTrue((self.root / "acceptance" / "test_r1.py").exists())

    def test_an_ignored_file_that_was_there_before_is_kept(self):
        cache = self.root / "acceptance" / "__pycache__" / "test_r1_hidden.cpython-312.pyc"
        cache.parent.mkdir()
        cache.write_bytes(b"an earlier run's cache")
        before = hidden.files_before(self.root, "acceptance")
        self.assertEqual(before, ["acceptance/__pycache__/test_r1_hidden.cpython-312.pyc", "acceptance/notes.txt"])
        shown = [{"id": c["id"], "values": c["values"]} for c in scenario()["cases"]]
        rows, _ = hidden.generate([GOOD_TYPE], shown, 1)
        rel, _ = hidden.write_case_file(self.root, "acceptance/test_r1.py", shown, rows)
        new_cache = cache.parent / "test_r1_hidden.cpython-312-pytest-8.pyc"
        new_cache.write_bytes(b"this run's cache")
        self.assertEqual(hidden.remove_case_file(self.root, rel, before), [])
        self.assertTrue(cache.exists())
        self.assertFalse(new_cache.exists())
        self.assertFalse((self.root / rel).exists())

    def test_an_ignored_hidden_file_that_stays_is_named(self):
        (self.root / ".gitignore").write_text("__pycache__/\n*_hidden.py\n", encoding="utf-8")
        before, rel = self.make()
        self.assertEqual(hidden.untracked(self.root, "acceptance"), ["acceptance/notes.txt"])
        target = (self.root / rel).resolve()
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if Path(path).resolve() == target:
                raise PermissionError("in use")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            self.assertEqual(hidden.remove_case_file(self.root, rel, before), [rel])
        self.assertTrue(target.exists())

    def test_an_ignored_cache_of_the_hidden_file_that_stays_is_named(self):
        old = self.root / "acceptance" / "__pycache__" / "test_r1_hidden.cpython-311.pyc"
        old.parent.mkdir()
        old.write_bytes(b"an earlier run's cache")
        before = hidden.files_before(self.root, "acceptance")
        shown = [{"id": c["id"], "values": c["values"]} for c in scenario()["cases"]]
        rows, _ = hidden.generate([GOOD_TYPE], shown, 1)
        rel, _ = hidden.write_case_file(self.root, "acceptance/test_r1.py", shown, rows)
        cache = old.parent / "test_r1_hidden.cpython-312.pyc"
        cache.write_bytes(b"this run's cache")
        self.assertEqual(hidden.untracked(self.root, "acceptance"), ["acceptance/notes.txt", rel])
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if Path(path).resolve() in (cache.resolve(), old.resolve()):
                raise PermissionError("in use")
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", unlink):
            # This run's cache could not be removed and is named; the earlier run's is not this run's to name.
            self.assertEqual(hidden.remove_case_file(self.root, rel, before), ["acceptance/__pycache__/test_r1_hidden.cpython-312.pyc"])
        self.assertFalse((self.root / rel).exists())


class PlacesTests(unittest.TestCase):
    def test_base_dir_and_types_path(self):
        with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as home:
            root = Path(repo)
            init_repo(root)
            with patch.dict(os.environ, {hidden.HOME_ENV: home}):
                self.assertEqual(hidden.base_dir(root, "run-1"), Path(home) / "run-1")
                self.assertEqual(hidden.types_path(root, "run-1"), Path(home) / "run-1" / "types.json")
            env = {k: v for k, v in os.environ.items() if k != hidden.HOME_ENV}
            with patch.dict(os.environ, env, clear=True):
                base = hidden.base_dir(root, "run-1")
                self.assertEqual(base, locks.outside_dir(root, "run-1") / "hidden")
                self.assertEqual(hidden.types_path(root, "run-1"), base / "types.json")
                # Inside .git, which is not part of the work tree.
                parts = Path(os.path.relpath(base.resolve(), root.resolve())).parts
                self.assertEqual(parts[0], ".git", parts)

    def test_a_configured_folder_inside_the_work_tree_is_refused(self):
        with tempfile.TemporaryDirectory() as repo:
            root = Path(repo)
            init_repo(root)
            for inside in (root, root / "acceptance" / "secret"):
                with patch.dict(os.environ, {hidden.HOME_ENV: str(inside)}):
                    with self.assertRaises(state.StateError):
                        hidden.base_dir(root, "run-1")
                    with self.assertRaises(state.StateError):
                        hidden.types_path(root, "run-1")
            with patch.dict(os.environ, {hidden.HOME_ENV: str(root / ".git" / "hidden-home")}):
                self.assertEqual(hidden.base_dir(root, "run-1"), root / ".git" / "hidden-home" / "run-1")


class RecordTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {hidden.HOME_ENV: self.tmp.name})
        self.env.start()
        self.base = Path(self.tmp.name) / "run-1"

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_write_values(self):
        rows = {"R1": [{"id": "hidden0001", "values": {"a": 41, "b": 1, "sum": 42}}]}
        path = hidden.write_values(self.base, "check-0007", 123, rows)
        self.assertEqual(path, self.base / "check-0007.json")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((data["seed"], data["rows"]), (123, rows))
        with self.assertRaises(ValueError):
            hidden.write_values(self.base, "../x", 1, rows)

    def test_records_and_report(self):
        entries = [
            {"run": "run-1", "wave": 1, "pbi": "PBI-2", "shown": 2, "hidden": 1, "hidden_failed": 0, "sent_back": False},
            {"run": "run-1", "wave": 1, "pbi": "PBI-3", "shown": 3, "hidden": 2, "hidden_failed": 2, "sent_back": True,
             "values": {"a": 41}},
            {"run": "run-1", "wave": 2, "pbi": "PBI-4", "shown": 1, "hidden": 1, "hidden_failed": 0, "sent_back": False,
             "hardcoded": None},
        ]
        for entry in entries:
            hidden.append_record(self.base, entry)
        lines = (self.base / hidden.RECORD_NAME).read_bytes().decode("utf-8").split("\n")
        self.assertEqual(lines[-1], "")
        records = [json.loads(line) for line in lines[:-1]]
        self.assertEqual(len(records), 3)
        for record in records:
            self.assertEqual(list(record), list(hidden.RECORD_KEYS))
            self.assertIsNone(record["hardcoded"])
        self.assertEqual(hidden.read_records(self.base, "run-1"), records)
        report = hidden.report_lines(records)
        self.assertEqual(len(report), 1)
        self.assertIn("2 回", report[0])
        self.assertIn("控えのケース 4 件", report[0])
        self.assertIn("控えで落ちた 2 件", report[0])
        self.assertIn("差し戻し 1 回", report[0])
        self.assertNotIn("41", report[0])
        self.assertNotIn("int", report[0])
        self.assertTrue(hidden.report_lines([]))
        with self.assertRaises(ValueError):
            hidden.append_record(self.base, {"run": "run-1", "wave": "1", "pbi": "PBI-2"})


if __name__ == "__main__":
    unittest.main()
