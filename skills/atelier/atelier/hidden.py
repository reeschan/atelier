"""Hidden cases: the types the planner writes outside the work tree, the values drawn from them, and their record.

A requirement in mode normal with spare_count N has N hidden case types. The planner writes them to a file outside
the work tree (types_path), never into the plan, the repository or anywhere a worker reads:

    {"schema": "atelier.hidden_types/1",
     "requirements": {"<requirement id>": [<type>, ...]}}

A type is an object from column names to column specs, and its columns are the columns of the requirement's cases'
values. A column spec is one of:

- the string "int A..B", with integers A <= B (negative numbers are allowed): an integer from A to B. The column's
  name is a variable that expressions of the same type may use.
- the string "fresh": a new string that no value of the shown rows holds.
- a string that starts with "=": an expression over the type's int columns, for example "=a+b" or "=-(a-b)*2".
  Only + - *, the unary minus, integers, parentheses and the names of the type's int columns are allowed. The
  expression is read with ast.parse(mode="eval") and walked here; it is never passed to eval or exec.
- {"value": X}: the fixed value X.
- any other JSON value: that value, fixed.

For example, for a requirement whose cases have values {"a": 1, "b": 2, "sum": 3}:

    {"a": "int -50..50", "b": "int 1..9", "sum": "=a+b"}

validate_types checks a types file against the plan's scenarios (its errors name the requirement, the type and the
column, never the type's content, so they can go back to the planner without showing the type elsewhere).

At a wave check the conductor draws the hidden rows from the types with a new seed (generate), copies the locked
acceptance test file to a new file in the same folder with the shown rows replaced by the hidden rows
(write_case_file), runs it, and removes it again, checking that the folder holds no other new file
(remove_case_file). The seed and the values are kept only outside the work tree (base_dir, write_values), and each
wave check adds one line per PBI to the record there (append_record); the report shows the run's totals only
(report_lines), without values or types.
"""

from __future__ import annotations

import ast
import itertools
import json
import os
import random
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any, Iterable

from . import acceptance, locks, state

SCHEMA = "atelier.hidden_types/1"
VALUES_SCHEMA = "atelier.hidden_values/1"
HOME_ENV = "ATELIER_HIDDEN_HOME"
TYPES_NAME = "types.json"
RECORD_NAME = "record.jsonl"
MARK = "_hidden"
NO_HIDDEN_MODES = ("light", "light-no-red")
FRESH = "fresh"

ID_PREFIX = "hidden"
ENUMERATE_LIMIT = 20000
SAMPLE_TRIES = 500
FRESH_LENGTH = 10
FRESH_LETTERS = "abcdefghijklmnopqrstuvwxyz"

RECORD_KEYS = ("run", "wave", "pbi", "shown", "hidden", "hidden_failed", "sent_back", "hardcoded")

_INT_SPEC = re.compile(r"^\s*int\s+(-?\d+)\s*\.\.\s*(-?\d+)\s*$")
_INT_WORD = re.compile(r"^\s*int(?![A-Za-z0-9_])")
_CHECK_ID = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*$")


# --- Where the hidden cases are kept ------------------------------------------------------------------------------


def base_dir(root: Path, run_id: str) -> Path:
    """The run's folder for hidden cases, outside the work tree: <ATELIER_HIDDEN_HOME>/<run> when the variable is set,
    otherwise <git common dir>/atelier/<run>/hidden (next to the lock's copy, locks.outside_dir).

    A configured folder inside the work tree (outside its .git) is refused with state.StateError, since a worker
    that reads the checkout could read the types and the values there."""
    configured = os.environ.get(HOME_ENV)
    if configured:
        folder = Path(configured).expanduser() / run_id
        work_tree = Path(root).resolve()
        resolved = folder.resolve()
        if resolved == work_tree or work_tree in resolved.parents:
            inner = resolved.relative_to(work_tree).parts
            if not inner or inner[0] != ".git":
                raise state.StateError(f"hidden: {HOME_ENV} must point outside the work tree")
        return folder
    return locks.outside_dir(root, run_id) / "hidden"


def types_path(root: Path, run_id: str) -> Path:
    """Where the planner writes the hidden case types: types.json in base_dir."""
    return base_dir(root, run_id) / TYPES_NAME


def new_seed() -> int:
    """A new seed for one wave check's hidden values."""
    return secrets.randbits(63)


# --- Types ---------------------------------------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_spec(spec: Any) -> tuple[str, Any]:
    """A column spec as (kind, data): ("int", (A, B)), ("fresh", None), ("expr", text), ("value", X), or
    ("bad_int", None) for a string that starts with the word int but is not "int A..B" with A <= B."""
    if isinstance(spec, str):
        if spec.startswith("="):
            return "expr", spec[1:]
        if spec.strip() == FRESH:
            return "fresh", None
        if _INT_WORD.match(spec):
            m = _INT_SPEC.match(spec)
            if not m:
                return "bad_int", None
            low, high = int(m.group(1)), int(m.group(2))
            if low > high:
                return "bad_int", None
            return "int", (low, high)
        return "value", spec
    if isinstance(spec, dict) and set(spec) == {"value"}:
        return "value", spec["value"]
    return "value", spec


_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult)


def _expression_problems(text: str, int_names: set[str]) -> list[str]:
    """What is wrong with an expression (Japanese, without quoting it), or []."""
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError:
        return ["式として読めません"]
    problems: list[str] = []
    bad_form = False
    bad_name = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, ast.Add, ast.Sub, ast.Mult, ast.USub)):
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BINOPS):
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            continue
        if isinstance(node, ast.Constant) and _is_int(node.value):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in int_names:
                bad_name = True
            continue
        bad_form = True
    if bad_form:
        problems.append("式に + - *・単項の -・整数・括弧・名前 以外の形があります")
    if bad_name:
        problems.append("式の名前に、同じ型の int の列でないもの（未定義の変数、fresh・決まった値・式の列）があります")
    return problems


def _evaluate(node: ast.AST, env: dict[str, int]) -> int:
    if isinstance(node, ast.Expression):
        return _evaluate(node.body, env)
    if isinstance(node, ast.Constant) and _is_int(node.value):
        return node.value
    if isinstance(node, ast.Name):
        return env[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_evaluate(node.operand, env)
    if isinstance(node, ast.BinOp) and isinstance(node.op, _ALLOWED_BINOPS):
        left, right = _evaluate(node.left, env), _evaluate(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        return left * right
    raise ValueError("unsupported expression")


def _case_columns(scenario: dict[str, Any]) -> list[str]:
    columns: list[str] = []
    for case in scenario.get("cases") or []:
        values = case.get("values") if isinstance(case, dict) else None
        if isinstance(values, dict):
            for name in values:
                if name not in columns:
                    columns.append(str(name))
    return columns


def _type_problems(kind: dict[str, Any], columns: list[str]) -> list[str]:
    problems: list[str] = []
    names = [str(n) for n in kind]
    if set(names) != set(columns):
        missing = [c for c in columns if c not in names]
        extra = [n for n in names if n not in columns]
        parts = []
        if missing:
            parts.append("足りない列: " + ", ".join(missing))
        if extra:
            parts.append("ケースに無い列: " + ", ".join(extra))
        problems.append("型の列がケースの values の列と一致しません（" + "、".join(parts) + "）")
    parsed = {str(n): parse_spec(s) for n, s in kind.items()}
    int_names = {n for n, (k, _) in parsed.items() if k == "int"}
    for name, (k, data) in parsed.items():
        if k == "bad_int":
            problems.append(f"列 {name} の int の範囲は \"int A..B\"（A と B は整数で A <= B）にしてください")
        elif k == "expr":
            problems.extend(f"列 {name} の{p}" for p in _expression_problems(data, int_names))
    return problems


def validate_types(obj: Any, scenarios: Any) -> list[str]:
    """Japanese errors in a hidden case types file against the plan's scenarios ([] when it is right).

    The schema is atelier.hidden_types/1; every requirement is in the scenarios; a requirement with spare_count N has
    N types (a requirement with spare_count 0 may have none); a requirement in mode light or light-no-red has none;
    each type has exactly its requirement's cases' columns; every int range is "int A..B" with A <= B; every
    expression uses only + - *, the unary minus, integers, parentheses and the type's int columns.
    """
    errors: list[str] = []
    if not isinstance(obj, dict):
        return ["控えの型のファイルは JSON のオブジェクトにしてください。"]
    if obj.get("schema") != SCHEMA:
        errors.append(f"控えの型のファイルの schema は {SCHEMA} にしてください。")
    reqs = obj.get("requirements")
    if not isinstance(reqs, dict):
        errors.append("控えの型のファイルの requirements は、要件 id から型の配列へのオブジェクトにしてください。")
        reqs = {}
    known = {
        str(sc.get("id")): sc
        for sc in (scenarios if isinstance(scenarios, list) else [])
        if isinstance(sc, dict) and sc.get("id")
    }
    for rid in reqs:
        if rid not in known:
            errors.append(f"控えの型の要件 {rid} は計画の scenarios にありません。")
    for rid, sc in known.items():
        kinds = reqs.get(rid, [])
        if not isinstance(kinds, list):
            errors.append(f"要件 {rid} の控えの型は配列にしてください。")
            continue
        mode = sc.get("mode")
        spare = sc.get("spare_count")
        spare = spare if _is_int(spare) else 0
        if mode in NO_HIDDEN_MODES:
            if kinds:
                errors.append(f"要件 {rid} は mode が {mode} なので控えを使いません（型を書かず、spare_count を 0 にしてください）。")
            elif spare:
                errors.append(f"要件 {rid} は mode が {mode} なので控えを使いません（spare_count を 0 にしてください）。")
            continue
        if len(kinds) != spare:
            errors.append(f"要件 {rid} の控えの型の数（{len(kinds)}）が spare_count（{spare}）と違います。")
        columns = _case_columns(sc)
        for idx, kind in enumerate(kinds, start=1):
            label = f"要件 {rid} の控えの型 {idx} 件目"
            if not isinstance(kind, dict) or not kind:
                errors.append(f"{label} は列名から列の指定へのオブジェクトにしてください。")
                continue
            errors.extend(f"{label}: {p}。" for p in _type_problems(kind, columns))
    return errors


def read_types(path: Path) -> tuple[Any, list[str]]:
    """The types file's JSON, or (None, Japanese errors) when it is missing or not JSON."""
    path = Path(path)
    if not path.is_file():
        return None, ["控えの型のファイルがありません。"]
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), []
    except (OSError, UnicodeDecodeError, ValueError):
        return None, ["控えの型のファイルを JSON として読めません。"]


def check_types_file(path: Path, scenarios: Any) -> list[str]:
    """validate_types on the file at path. A missing file is an error only when some requirement in mode normal has
    spare_count 1 or more."""
    needed = any(
        isinstance(sc, dict) and sc.get("mode") not in NO_HIDDEN_MODES and _is_int(sc.get("spare_count")) and sc["spare_count"] > 0
        for sc in (scenarios if isinstance(scenarios, list) else [])
    )
    if not Path(path).is_file() and not needed:
        return []
    obj, errors = read_types(path)
    return errors if errors else validate_types(obj, scenarios)


# --- Values --------------------------------------------------------------------------------------------------------


def form(value: Any) -> str:
    """A value as text, the way the rows are compared: a string as it is, true/false/null, numbers as written."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return repr(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _shown_ids(shown_cases: list[dict[str, Any]]) -> list[str]:
    return [str(c.get("id")) for c in shown_cases if isinstance(c, dict) and c.get("id")]


def _shown_values(shown_cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [c["values"] for c in shown_cases if isinstance(c, dict) and isinstance(c.get("values"), dict)]


def _new_id(rng: random.Random, taken: list[str]) -> str:
    while True:
        cid = ID_PREFIX + "".join(rng.choice("0123456789abcdef") for _ in range(8))
        if cid in taken:
            continue
        if acceptance.match_case_id(cid, taken) is None and all(
            acceptance.match_case_id(other, [cid]) is None for other in taken
        ):
            return cid


def _fresh(rng: random.Random, texts: list[str]) -> str:
    while True:
        word = "".join(rng.choice(FRESH_LETTERS) for _ in range(FRESH_LENGTH))
        if not any(word in text for text in texts):
            return word


def _combos(rng: random.Random, choices: list[list[int]]) -> Iterable[tuple[int, ...]]:
    size = 1
    for values in choices:
        size *= len(values)
        if size > ENUMERATE_LIMIT:
            break
    if size <= ENUMERATE_LIMIT:
        every = list(itertools.product(*choices))
        rng.shuffle(every)
        return every
    return [tuple(rng.choice(values) for values in choices) for _ in range(SAMPLE_TRIES)]


WIDE_SAMPLE = 200


def _int_choices(rng: random.Random, low: int, high: int, shown: set[str]) -> list[int]:
    """The values to draw from: the range without the column's shown values, while the range has others (a wide
    range: a sample of it drawn with rng, without the shown values)."""
    if high - low + 1 <= ENUMERATE_LIMIT:
        values = [n for n in range(low, high + 1) if str(n) not in shown]
        return values or list(range(low, high + 1))
    picked: set[int] = set()
    while len(picked) < WIDE_SAMPLE:
        n = rng.randint(low, high)
        if str(n) not in shown:
            picked.add(n)
    return sorted(picked)


def generate(
    types: list[dict[str, Any]], shown_cases: list[dict[str, Any]], seed: Any
) -> tuple[list[dict[str, Any]], list[str]]:
    """One hidden case {"id", "values"} for each type of a requirement, drawn with seed (the same seed gives the same
    cases), and the Japanese reasons for the types no case could be drawn from (without the type's content).

    A hidden case's id is not a shown case's id, and acceptance.match_case_id does not take one for the other. No
    hidden row is one of the shown rows. An int column is in its range and, while the range has other values, not
    one of the column's shown values; an expression column holds the expression's value; a fresh column is a string
    that no shown value (as text) holds; a fixed column holds its value.
    """
    rng = random.Random(seed)
    shown_values = _shown_values(shown_cases)
    taken = _shown_ids(shown_cases)
    texts = [form(v) for values in shown_values for v in values.values()]
    texts += [json.dumps(v, ensure_ascii=False) for values in shown_values for v in values.values() if not isinstance(v, str)]
    cases: list[dict[str, Any]] = []
    problems: list[str] = []
    drawn_rows: list[tuple[str, ...]] = []
    for idx, kind in enumerate(types or [], start=1):
        label = f"控えの型 {idx} 件目"
        if not isinstance(kind, dict) or not kind:
            problems.append(f"{label}: 型がオブジェクトでないため作れなかった")
            continue
        columns = [str(n) for n in kind]
        parsed = {str(n): parse_spec(s) for n, s in kind.items()}
        int_cols = [n for n in columns if parsed[n][0] == "int"]
        broken = [n for n in columns if parsed[n][0] == "bad_int"]
        trees: dict[str, ast.AST] = {}
        for name in columns:
            if parsed[name][0] == "expr":
                if _expression_problems(parsed[name][1], set(int_cols)):
                    broken.append(name)
                else:
                    trees[name] = ast.parse(parsed[name][1].strip(), mode="eval")
        if broken:
            problems.append(f"{label}: 列 {', '.join(broken)} の指定が正しくないため作れなかった")
            continue
        shown_rows = [tuple(form(values[c]) if c in values else None for c in columns) for values in shown_values]
        choices = [
            _int_choices(rng, *parsed[name][1], {form(values[name]) for values in shown_values if name in values})
            for name in int_cols
        ]
        best: dict[str, Any] | None = None
        fallback: dict[str, Any] | None = None
        for combo in _combos(rng, choices):
            env = dict(zip(int_cols, combo))
            row: dict[str, Any] = {}
            for name in columns:
                k, data = parsed[name]
                if k == "int":
                    row[name] = env[name]
                elif k == "expr":
                    row[name] = _evaluate(trees[name], env)
                elif k == "fresh":
                    row[name] = _fresh(rng, texts)
                else:
                    row[name] = data
            key = tuple(form(row[c]) for c in columns)
            if key in shown_rows:
                continue
            if key not in drawn_rows:
                best = row
                break
            if fallback is None:
                fallback = row
        row = best if best is not None else fallback
        if row is None:
            problems.append(f"{label}: 見せた行のどれとも違う行を選べなかったため作れなかった")
            continue
        drawn_rows.append(tuple(form(row[c]) for c in columns))
        cid = _new_id(rng, taken)
        taken.append(cid)
        cases.append({"id": cid, "values": row})
    return cases, problems


# --- The hidden case file ------------------------------------------------------------------------------------------


def hidden_name(locked_file: str) -> str:
    """The hidden file's path for a locked file: the mark goes before the first dot of the file name
    (test_r1.py -> test_r1_hidden.py, r1.test.ts -> r1_hidden.test.ts, r1.feature -> r1_hidden.feature)."""
    path = str(locked_file).replace("\\", "/")
    folder, _, name = path.rpartition("/")
    dot = name.find(".", 1)
    new = name + MARK if dot < 0 else name[:dot] + MARK + name[dot:]
    return f"{folder}/{new}" if folder else new


def _stem(name: str) -> str:
    dot = name.find(".", 1)
    return name if dot < 0 else name[:dot]


_STRING = re.compile(r"""(?P<q>["'`])(?P<body>(?:\\.|(?!(?P=q)).)*)(?P=q)""")
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")
_KEYWORD = re.compile(r"(?<![\w.])(True|False|None|true|false|null)(?![\w.])")
_KEYWORD_FORMS = {"True": "true", "true": "true", "False": "false", "false": "false", "None": "null", "null": "null"}


def _id_spans(line: str, ids: list[str]) -> list[tuple[int, int, str]]:
    """Where the line names each id (an id inside a longer id named at the same place does not count)."""
    spans = [
        (m.start(), m.end(), cid)
        for cid in ids
        for m in re.finditer(rf"(?<![A-Za-z0-9]){re.escape(cid)}(?![A-Za-z0-9])", line)
    ]
    return [
        (start, end, cid)
        for start, end, cid in spans
        if not any(s <= start and end <= e and e - s > end - start for s, e, _ in spans)
    ]


def _overlaps(start: int, end: int, spans: list[tuple[int, int, str]]) -> bool:
    return any(start < e and s < end for s, e, _ in spans)


def _table_line(line: str) -> bool:
    return line.strip().startswith("|")


def _cells(line: str) -> list[dict[str, Any]]:
    """The cells of a Gherkin table row, with the span of each cell's text."""
    body = line.rstrip("\r\n")
    cells: list[dict[str, Any]] = []
    bars = [m.start() for m in re.finditer(r"(?<!\\)\|", body)]
    for left, right in zip(bars, bars[1:]):
        raw = body[left + 1:right]
        text = raw.strip()
        start = left + 1 + (len(raw) - len(raw.lstrip()))
        cells.append({"start": start, "end": start + len(text), "kind": "cell", "text": text})
    return cells


def _cell_forms(text: str) -> list[str]:
    forms = [text.replace("\\|", "|")]
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        forms.append(text[1:-1])
    return forms


def _code_tokens(line: str) -> list[dict[str, Any]]:
    """The literals of a line of code: strings, numbers, and true/false/null words outside strings."""
    tokens: list[dict[str, Any]] = []
    strings = list(_STRING.finditer(line))
    for m in strings:
        body = m.group("body")
        tokens.append({"start": m.start(), "end": m.end(), "kind": "string", "quote": m.group("q"), "text": body})
    def outside(start: int, end: int) -> bool:
        return not any(start < s.end() and s.start() < end for s in strings)
    for m in _NUMBER.finditer(line):
        if outside(m.start(), m.end()):
            tokens.append({"start": m.start(), "end": m.end(), "kind": "number", "text": m.group(0)})
    for m in _KEYWORD.finditer(line):
        if outside(m.start(), m.end()):
            tokens.append({"start": m.start(), "end": m.end(), "kind": "keyword", "text": m.group(0)})
    tokens.sort(key=lambda t: t["start"])
    return tokens


def _token_forms(token: dict[str, Any]) -> list[str]:
    if token["kind"] == "cell":
        return _cell_forms(token["text"])
    if token["kind"] == "keyword":
        return [_KEYWORD_FORMS[token["text"]]]
    if token["kind"] == "string":
        text = token["text"]
        return [text, re.sub(r"\\(.)", r"\1", text)]
    return [token["text"]]


def _header(lines: list[str], index: int) -> list[str] | None:
    """The names of a Gherkin table's columns: the first row of the table the line at index is in."""
    top = index
    while top > 0 and _table_line(lines[top - 1]):
        top -= 1
    if top == index:
        return None
    return [cell["text"] for cell in _cells(lines[top])]


def _locate(
    lines: list[str], index: int, cid: str, ids: list[str], values: dict[str, Any]
) -> dict[str, dict[str, Any]] | None:
    """Where each scalar column of a case's values is written in the line at index (the case's row), or None when
    the line does not name only this case or a value is not found."""
    line = lines[index]
    spans = _id_spans(line, ids)
    if {s[2] for s in spans} != {cid}:
        return None
    table = _table_line(line)
    tokens = [t for t in (_cells(line) if table else _code_tokens(line)) if not _overlaps(t["start"], t["end"], spans)]
    columns = [str(c) for c in values if not isinstance(values[c], (dict, list))]
    found: dict[str, dict[str, Any]] = {}
    if table:
        names = _header(lines, index)
        cells = _cells(line)
        if names and len(names) == len(cells) and all(c in names for c in columns):
            for column in columns:
                cell = cells[names.index(column)]
                if form(values[column]) not in _cell_forms(cell["text"]):
                    break
                found[column] = cell
            else:
                return found
            found = {}
    used: set[int] = set()
    pos = 0
    for column in columns:
        want = form(values[column])
        pick = next(
            (i for i in range(pos, len(tokens)) if i not in used and want in _token_forms(tokens[i])),
            None,
        )
        if pick is None:
            pick = next((i for i in range(len(tokens)) if i not in used and want in _token_forms(tokens[i])), None)
        if pick is None:
            return None
        used.add(pick)
        pos = pick + 1
        found[column] = tokens[pick]
    return found


def _escape(text: str, quote: str) -> str:
    return text.replace("\\", "\\\\").replace(quote, "\\" + quote).replace("\n", "\\n").replace("\r", "\\r")


def _written(token: dict[str, Any], value: Any, python: bool) -> str:
    """A hidden value written the way the shown value's token is written."""
    kind = token["kind"]
    if kind == "cell":
        text = form(value).replace("|", "\\|").replace("\n", "\\n")
        raw = token["text"]
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            return raw[0] + text + raw[0]
        return text
    if kind == "string":
        return token["quote"] + _escape(form(value), token["quote"]) + token["quote"]
    return _literal(value, python)


def _literal(value: Any, python: bool) -> str:
    """A value as a literal of the test's language, lists and objects item by item: True, False and None in a Python
    file, the JSON words elsewhere."""
    if isinstance(value, bool) or value is None:
        if python:
            return {True: "True", False: "False", None: "None"}[value]
        return form(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_literal(item, python) for item in value) + "]"
    if isinstance(value, dict):
        items = (f"{json.dumps(str(k), ensure_ascii=False)}: {_literal(v, python)}" for k, v in value.items())
        return "{" + ", ".join(items) + "}"
    return json.dumps(value, ensure_ascii=False)


def _ending(line: str) -> str:
    return line[len(line.rstrip("\r\n")):]


def _code_end(line: str, python: bool) -> int:
    """Where a line of code ends before its trailing comment (# in Python, // elsewhere, outside strings); the
    line's length when it has none."""
    mark = "#" if python else "//"
    strings = [(m.start(), m.end()) for m in _STRING.finditer(line)]
    pos = line.find(mark)
    while pos >= 0:
        if not any(s <= pos < e for s, e in strings):
            return pos
        pos = line.find(mark, pos + 1)
    return len(line)


def _code(line: str, python: bool) -> str:
    """A line of code without its trailing comment and the spaces around it."""
    return line[:_code_end(line, python)].rstrip()


def _with_comma(body: str, comma: bool, python: bool = True) -> str:
    """body with a comma after its code, or without one, before a trailing comment when it has one."""
    cut = _code_end(body, python)
    code, rest = body[:cut], body[cut:]
    stripped = code.rstrip()
    has = stripped.endswith(",")
    if comma and not has:
        return stripped + "," + code[len(stripped):] + rest
    if not comma and has:
        return stripped[:-1] + code[len(stripped):] + rest
    return body


def _inside(root: Path, rel: str) -> Path | None:
    rel = str(rel).replace("\\", "/")
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/"):
        return None
    return Path(root) / rel


def _usable(cases: Any) -> list[dict[str, Any]]:
    return [c for c in cases or [] if isinstance(c, dict) and c.get("id") and isinstance(c.get("values"), dict)]


def _list_item(lines: list[str], first: int, last: int, python: bool = True) -> bool:
    """True when the rows from first to last stand as the items of a list without a comma after the last one: the
    line before them opens a list or ends an item, or the line after them closes a list (comments left out)."""
    if _code(lines[last], python).endswith(";"):
        return False
    before = next((_code(lines[i], python) for i in range(first - 1, -1, -1) if _code(lines[i], python).strip()), "")
    after = next((_code(lines[i], python).strip() for i in range(last + 1, len(lines)) if _code(lines[i], python).strip()), "")
    return before.endswith(("[", "(", ",")) or after.startswith(("]", ")"))


def _hidden_lines(
    lines: list[str], shown: list[dict[str, Any]], ids: list[str], rows: list[dict[str, Any]], python: bool, newline: str
) -> tuple[tuple[int, list[str], set[int]] | None, list[str]]:
    """One requirement's hidden rows written from a model among its own shown rows: ((the index of its first shown
    row, the new lines, the indices of its shown rows), []) or (None, the Japanese reasons)."""
    row_lines: dict[int, tuple[dict[str, Any], dict[str, dict[str, Any]]]] = {}
    missing: list[str] = []
    for case in shown:
        cid = str(case["id"])
        hits = []
        for index, line in enumerate(lines):
            if not _id_spans(line, [cid]):
                continue
            found = _locate(lines, index, cid, ids, case["values"])
            if found is not None:
                hits.append(index)
                row_lines[index] = (case, found)
        if not hits:
            missing.append(cid)
    if missing:
        return None, [
            "見せたケース " + ", ".join(missing) + " の id と値を持つ行（1 ケース 1 行）が見つからないため作れなかった"
        ]
    columns = list(dict.fromkeys(str(c) for row in rows for c in (row.get("values") or {})))

    def needed(case: dict[str, Any]) -> list[str]:
        # The columns a hidden row writes differently from this model.
        return [
            c for c in columns
            if any(form((row.get("values") or {}).get(c)) != form(case["values"].get(c)) for row in rows)
        ]

    models = [
        index for index in sorted(row_lines, key=lambda i: (-len({form(v) for v in row_lines[i][0]["values"].values()}), i))
        if all(c in row_lines[index][1] for c in needed(row_lines[index][0]))
    ]
    if not models:
        return None, ["控えの値を書き込む列が見本の行に見つからないため作れなかった"]
    model = models[0]
    case, found = row_lines[model]
    template = lines[model].rstrip("\r\n")
    spans = _id_spans(template, [str(case["id"])])
    order = sorted(row_lines)
    ends = [_code(lines[i], python).endswith(",") for i in order]
    # Rows that are items of a list (a parametrize list, even one of a single item without a comma) keep their
    # commas: every hidden row but the last has one, and the last has one when the last shown row had one or other
    # lines stand between the shown rows (they follow the hidden rows). Rows that are not (a Gherkin table) get none.
    listed = not _table_line(template) and (any(ends) or _list_item(lines, order[0], order[-1], python))
    between = any(lines[i].strip() for i in range(order[0] + 1, order[-1]) if i not in row_lines)
    at_end = _ending(lines[order[0]])
    row_end = _ending(lines[model]) or at_end or newline
    made: list[str] = []
    for n, row in enumerate(rows):
        edits = [(s, e, str(row["id"])) for s, e, _ in spans]
        for column in needed(case):
            token = found[column]
            edits.append((token["start"], token["end"], _written(token, (row.get("values") or {}).get(column), python)))
        out = template
        for s, e, new in sorted(edits, key=lambda x: x[0], reverse=True):
            out = out[:s] + new + out[e:]
        last = n == len(rows) - 1
        if listed:
            out = _with_comma(out, (ends[-1] or between) if last else True, python)
        made.append(out + (at_end if last else row_end))
    return (order[0], made, set(row_lines)), []


def write_case_file(
    root: Path,
    locked_file: str,
    shown_cases: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    groups: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
) -> tuple[str | None, list[str]]:
    """Copy a locked acceptance test file to its hidden file (hidden_name) with the hidden rows in place of the shown
    rows, and return (the new file's path relative to root, []) or (None, the Japanese reasons it was not made).

    The locked file is only read. The rows are the lines that name one shown case's id and hold its values (a
    Gherkin Examples row, or a line of Python or JS literals such as a pytest parametrize entry). One of them is the
    model: each hidden row is the model with the case id and the way each column's shown value is written replaced
    by the hidden case's id and values; the hidden rows stand where the first shown row stood, and no shown row is
    kept. Other lines are copied as they are, line endings included. A requirement whose shown values are not found
    on its rows gets no file.

    groups, when several requirements share the file: one (shown cases, hidden rows) pair per requirement, each
    rewritten on its own, so that its hidden rows come from a model among its own shown rows and stand where its
    first shown row stood (in its own scenario outline or list). shown_cases and rows are then not read; without
    groups they are one pair. A pair whose rows cannot be written leaves its shown rows as they are and its reasons
    in the list; the file is made when another pair was written (write_case_groups tells which pairs were).
    """
    pairs = [(shown_cases, rows)] if groups is None else list(groups)
    rel, problems, skipped = write_case_groups(root, locked_file, pairs)
    return rel, [*problems, *(p for index in sorted(skipped) for p in skipped[index])]


def write_case_groups(
    root: Path, locked_file: str, groups: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]]
) -> tuple[str | None, list[str], dict[int, list[str]]]:
    """write_case_file for one (shown cases, hidden rows) pair per requirement: (the new file's path relative to root
    or None, the Japanese reasons no file was made, each pair whose rows were not written -> its reasons). A pair
    without hidden rows is neither written nor skipped. The file is made when one pair was written."""
    src = _inside(root, locked_file)
    rel = hidden_name(locked_file)
    dst = _inside(root, rel)
    if src is None or dst is None:
        return None, ["鍵のかかった受け入れテストのファイルのパスがリポジトリの中の相対パスでないため作れなかった"], {}
    if not src.is_file():
        return None, ["鍵のかかった受け入れテストのファイルが無いため作れなかった"], {}
    if dst.exists():
        return None, ["控えのファイルの名前のファイルが既にあるため作れなかった"], {}
    pairs = [(_usable(shown), list(hidden_rows or [])) for shown, hidden_rows in groups]
    if not any(hidden_rows for _, hidden_rows in pairs):
        return None, ["控えのケースが無いため作れなかった"], {}
    try:
        text = src.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None, ["鍵のかかった受け入れテストのファイルを UTF-8 として読めないため作れなかった"], {}
    lines = text.splitlines(keepends=True)
    ids = [str(c["id"]) for shown, _ in pairs for c in shown]
    python = src.suffix == ".py"
    newline = "\r\n" if "\r\n" in text else "\n"
    placed: dict[int, list[str]] = {}
    dropped: set[int] = set()
    skipped: dict[int, list[str]] = {}
    for index, (shown, hidden_rows) in enumerate(pairs):
        if not hidden_rows:
            continue
        written, problems = _hidden_lines(lines, shown, ids, hidden_rows, python, newline)
        if written is None:
            skipped[index] = problems
            continue
        first, made, taken = written
        if taken & dropped:
            skipped[index] = ["見せたケースの行が 2 つの要件で重なるため作れなかった"]
            continue
        dropped |= taken
        placed[first] = made
    if not placed:
        return None, [], skipped
    body: list[str] = []
    for index, line in enumerate(lines):
        if index in placed:
            body.extend(placed[index])
        elif index not in dropped:
            body.append(line)
    dst.write_bytes("".join(body).encode("utf-8"))
    return rel, [], skipped


# --- Removing the hidden case file ---------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if proc.returncode:
        raise state.StateError("hidden: git failed: " + proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout.decode("utf-8", "surrogateescape")


def _folder(path: str) -> str:
    folder = str(path).replace("\\", "/").rpartition("/")[0]
    return folder or "."


def untracked(root: Path, folder: str, ignored: bool = False) -> list[str]:
    """The files under folder (relative to root, in it and below) that git does not track and does not ignore (with
    ignored=True: the ignored ones), as paths relative to root."""
    args = ["ls-files", "-z", "--others", "--exclude-standard"]
    if ignored:
        args.append("--ignored")
    out = _git(root, *args, "--", folder or ".")
    return sorted(p for p in out.split("\0") if p)


def files_before(root: Path, folder: str) -> list[str]:
    """The untracked files under folder, ignored or not, as paths relative to root, sorted: what to take before a
    hidden file is made and pass to remove_case_file as before, so that the files that were already there (an
    ignored cache of an earlier run, for example) are kept."""
    return sorted({*untracked(root, folder), *untracked(root, folder, ignored=True)})


def _tracked(root: Path, path: str) -> bool:
    return bool(_git(root, "ls-files", "-z", "--", path).strip("\0"))


def _derived(path: str, stem: str) -> bool:
    name = path.rpartition("/")[2]
    return name == stem or (name.startswith(stem) and not re.match(r"[A-Za-z0-9_]", name[len(stem):len(stem) + 1]))


def remove_case_file(root: Path, path: str, before: Iterable[str]) -> list[str]:
    """Delete a hidden case file and the files that came from its name (caches and the like, untracked, ignored or
    not, in its folder and below), and return the untracked, not ignored files of the folder that were not there
    before, the ignored ones that came from its name and could not be deleted, and the hidden file itself when it
    could not be deleted (ignored or not), sorted; [] when there are
    none. before: files_before(root, folder) taken before the file was made; a file named in it is never deleted
    (untracked(root, folder) also works, but then an ignored file that was already there is not kept).

    A file git tracks is never deleted; when path is tracked it is returned as a file left over.
    """
    root = Path(root)
    rel = str(path).replace("\\", "/")
    folder = _folder(rel)
    stem = _stem(rel.rpartition("/")[2])
    had = {str(p).replace("\\", "/") for p in before}
    target = _inside(root, rel)
    if target is None:
        return [rel]
    if _tracked(root, rel):
        return [rel]
    dirs: set[Path] = set()
    if target.is_file():
        try:
            target.unlink()
        except OSError:
            pass
    for name in [*untracked(root, folder), *untracked(root, folder, ignored=True)]:
        if name == rel or name in had or not _derived(name, stem):
            continue
        file = _inside(root, name)
        if file is None:
            continue
        try:
            file.unlink()
            dirs.add(file.parent)
        except OSError:
            pass
    top = (root / folder).resolve() if folder != "." else root.resolve()
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        d = d.resolve()
        while d != top and top in d.parents:
            try:
                d.rmdir()
            except OSError:
                break
            d = d.parent
    left = {p for p in untracked(root, folder) if p not in had}
    left |= {p for p in untracked(root, folder, ignored=True) if p not in had and _derived(p, stem)}
    if target.exists():
        left.add(rel)
    return sorted(left)


# --- The values and the record -------------------------------------------------------------------------------------


def write_values(base: Path, check_id: str, seed: Any, rows: Any) -> Path:
    """Keep a wave check's seed and hidden rows in <base>/<check_id>.json (outside the work tree)."""
    if not _CHECK_ID.match(str(check_id)):
        raise ValueError(f"hidden: not a check id: {check_id!r}")
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{check_id}.json"
    data = {"schema": VALUES_SCHEMA, "check": check_id, "seed": seed, "rows": rows}
    path.write_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return path


def _record_problems(line: dict[str, Any]) -> list[str]:
    problems = []
    if not isinstance(line["run"], str) or not line["run"]:
        problems.append("run")
    if not _is_int(line["wave"]):
        problems.append("wave")
    if not isinstance(line["pbi"], str) or not line["pbi"]:
        problems.append("pbi")
    for key in ("shown", "hidden", "hidden_failed"):
        if not _is_int(line[key]) or line[key] < 0:
            problems.append(key)
    if not isinstance(line["sent_back"], bool):
        problems.append("sent_back")
    if line["hardcoded"] is not None and not isinstance(line["hardcoded"], bool):
        problems.append("hardcoded")
    return problems


def append_record(base: Path, entry: dict[str, Any]) -> dict[str, Any]:
    """Add one line to <base>/record.jsonl: run, wave, pbi, shown (shown rows), hidden (hidden cases), hidden_failed
    (hidden cases that failed), sent_back (the PBI was sent back) and hardcoded (found later to hard-code the shown
    values; null within the run). Other keys of entry are not written. Returns the line."""
    line = {key: entry.get(key) for key in RECORD_KEYS}
    problems = _record_problems(line)
    if problems:
        raise ValueError("hidden: bad record fields: " + ", ".join(problems))
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    with open(base / RECORD_NAME, "ab") as handle:
        handle.write((json.dumps(line, ensure_ascii=False) + "\n").encode("utf-8"))
    return line


def read_records(base: Path, run_id: str | None = None) -> list[dict[str, Any]]:
    """The lines of <base>/record.jsonl (of run_id only, when given); lines that are not JSON objects are skipped."""
    path = Path(base) / RECORD_NAME
    if not path.is_file():
        return []
    records = []
    for raw in path.read_bytes().decode("utf-8", "replace").splitlines():
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict) and (run_id is None or item.get("run") == run_id):
            records.append(item)
    return records


def _count(value: Any) -> int:
    return value if _is_int(value) and value > 0 else 0


def report_lines(records: list[dict[str, Any]]) -> list[str]:
    """The run's totals of the hidden cases for the report, in Japanese: the wave checks that ran them, the hidden
    cases, those that failed and the PBIs sent back. No value and no type is in them."""
    records = [r for r in records or [] if isinstance(r, dict)]
    if not records:
        return ["- 控え: 流した wave の検査は無い"]
    waves = len({(r.get("run"), r.get("wave")) for r in records})
    hidden = sum(_count(r.get("hidden")) for r in records)
    failed = sum(_count(r.get("hidden_failed")) for r in records)
    sent = sum(1 for r in records if r.get("sent_back") is True)
    line = f"- 控え: 流した wave の検査 {waves} 回、控えのケース {hidden} 件、控えで落ちた {failed} 件、差し戻し {sent} 回"
    known = [r for r in records if isinstance(r.get("hardcoded"), bool)]
    if known:
        line += f"、後で決め打ちと分かった {sum(1 for r in known if r['hardcoded'])} 件"
    return [line]
