"""Mutation (ミューテーションテスト): the command, the files it runs on, its result and the survivors.

The run's mutation command (a template) holds {files} and {report}. fill_command puts the files the run changed
(changed_files: from the base commit to the work tree, without tests, the run's own records and the locked files)
and the path the tool writes its JSON to into it. read_report reads that JSON, in the mutation-testing-report-schema
shape ("files": path -> {"mutants": [...]}): a mutant whose status is Survived or NoCoverage is a survivor.
survivor_items makes each survivor an item of the retrospective list (kind unit_gap until the triage sorts it), and
report_line is the report's line for run["mutation"]. outcome turns the reports of one mutation check into that
record, and off_record / skip_record are the record of a run that skips the stage. The stage itself (running_mutation,
after E2E) is put into the run by actions.make_mutation_check and actions.finish_mutation.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable

from . import acceptance, plan, retro, survey

SURVIVED_STATUSES = ("Survived", "NoCoverage")
NOT_SURVIVED_STATUSES = ("Killed", "Timeout", "CompileError", "RuntimeError", "Ignored")
RECORD_PREFIX = "docs/pbi/"
ID_PREFIX = "MU-"
DETAIL_LIMIT = 80

RESULTS = ("passed", "survived", "unreadable", "skipped")
NO_COMMAND_TEXT = "mutation のコマンドが無いため流していない"
NO_FILES_TEXT = "変えたファイルが無いため流していない"
UNSAFE_FILES_TEXT = "変えたファイルの名前にシェルが読み替える文字があり、流せるファイルが無いため流していない"
NO_LOCATION_TEXT = "生き残りの位置が結果に無い"
# Why a record says the stage was skipped: no mutation command, mutation turned off by the survey (the template, not
# a git repository), or nothing to run it on (no changed file, or the changed files could not be found).
CAUSE_NO_COMMAND = "no_command"
CAUSE_OFF = "off"
CAUSE_NO_FILES = "no_files"
SKIPPED_CHECK_LABEL = "Mutation（コマンドが無い）"

OPTIONS = ["要件の穴として聞く", "ユニットの穴として直す", "等価として見送る"]
OPTION_RECOMMENDATION = "ユニットの穴として直す"


# --- The command ---------------------------------------------------------------------------------------------------


def _quote(value: str) -> str:
    return f'"{value}"' if re.search(r"\s", value) else value


def fill_command(command: str, files: Iterable[str], report: str) -> tuple[str, list[str]]:
    """The mutation command with {files} and {report} filled in, and the paths left out.

    Returns (command, left_out). {files} becomes the files separated by spaces, a path with white space in double
    quotes; {report} becomes the path the JSON is written to (in double quotes when it has white space). A file
    for which acceptance.unsafe_path finds characters a shell would read is not put in; it is returned in left_out
    (in the order given) so the caller can say so. A command without {files} or {report} is left as it is there.
    """
    kept: list[str] = []
    left_out: list[str] = []
    for path in files:
        path = str(path)
        if acceptance.unsafe_path(path):
            left_out.append(path)
        else:
            kept.append(_quote(path))
    filled = str(command).replace("{files}", " ".join(kept))
    filled = filled.replace("{report}", _quote(str(report)))
    return filled, left_out


# --- The changed files ---------------------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", "-C", str(root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return 127, ""
    return proc.returncode, proc.stdout.decode("utf-8", "surrogateescape")


def _norm(path: str) -> str:
    """A path written by hand or by a tool (a locked file, a report's file name) in git's form. Not for the names git
    gives with -z: those are kept as they are, so " app.py" and "app.py" stay two files."""
    return str(path).strip().replace("\\", "/").removeprefix("./")


def changed_files(root: Path, base_commit: str | None, exclude: Iterable[str] = ()) -> tuple[list[str], str]:
    """The files changed from base_commit to the work tree, and the reason there are none to give.

    Returns (files, reason). The files are the tracked files that were changed or added (staged or not) and the
    untracked files git does not ignore, that exist now, in git's order, without files under docs/pbi/, files
    for which plan.is_test_file is true and the files in exclude (for example the locked files). When there is no
    base_commit, it is not a commit of the repository, or root is not a git work tree, the files are [] and the
    reason says why. When the reason is "" the list is the answer (it may be empty).
    """
    if not base_commit or not str(base_commit).strip():
        return [], "base のコミットが無いため、変えたファイルを調べられなかった"
    root = Path(root)
    code, out = _git(root, "rev-parse", "--is-inside-work-tree")
    if code or out.strip() != "true":
        return [], "git の作業ツリーでないため、変えたファイルを調べられなかった"
    base = str(base_commit).strip()
    code, _ = _git(root, "cat-file", "-e", f"{base}^{{commit}}")
    if code:
        return [], f"base のコミット {base} がリポジトリに無いため、変えたファイルを調べられなかった"
    code, tracked = _git(root, "diff", "--name-only", "-z", "--relative", "--diff-filter=ACMRT", base, "--")
    if code:
        return [], "git diff が失敗したため、変えたファイルを調べられなかった"
    code, new = _git(root, "ls-files", "-z", "--others", "--exclude-standard", "--")
    if code:
        return [], "git ls-files が失敗したため、変えたファイルを調べられなかった"
    skip = {_norm(e) for e in exclude or [] if str(e).strip()}
    files: list[str] = []
    for rel in [*tracked.split("\0"), *new.split("\0")]:
        if not rel or rel in files:
            continue
        if rel.startswith(RECORD_PREFIX) or rel in skip or plan.is_test_file(rel):
            continue
        if not (root / rel).is_file():
            continue
        files.append(rel)
    return files, ""


# --- The result ----------------------------------------------------------------------------------------------------


def _unreadable(reason: str) -> dict[str, Any]:
    return {"readable": False, "reason": reason, "survivors": [], "count": 0, "count_only": 0}


def _location(mutant: dict[str, Any]) -> tuple[int, int] | None:
    start = (mutant.get("location") or {}).get("start") if isinstance(mutant.get("location"), dict) else None
    if not isinstance(start, dict):
        return None
    line, column = start.get("line"), start.get("column")
    if isinstance(line, bool) or not isinstance(line, int):
        return None
    if isinstance(column, bool) or not isinstance(column, int):
        column = 0
    return line, column


def read_report(path: Path) -> dict[str, Any]:
    """Read a mutation-testing-report-schema JSON file and return its survivors.

    The result has `readable` (False with a Japanese `reason` when the file is missing, is not JSON or has no
    "files" object), `survivors` (a list of {"file", "line", "column", "mutator", "replacement", "status", "id"} for
    each mutant with status Survived or NoCoverage and a location), `count` (all survivors, including the ones
    without a location) and `count_only` (the survivors counted without detail because they have no location).
    Killed, Timeout, CompileError, RuntimeError, Ignored and other statuses are not survivors.
    """
    path = Path(path)
    if not path.is_file():
        return _unreadable("mutation の結果のファイルが無い")
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError):
        return _unreadable("mutation の結果のファイルを JSON として読めない")
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return _unreadable("mutation の結果に files が無い")
    survivors: list[dict[str, Any]] = []
    count_only = 0
    for name, entry in files.items():
        mutants = entry.get("mutants") if isinstance(entry, dict) else None
        if not isinstance(mutants, list):
            continue
        for mutant in mutants:
            if not isinstance(mutant, dict) or mutant.get("status") not in SURVIVED_STATUSES:
                continue
            where = _location(mutant)
            if where is None:
                count_only += 1
                continue
            survivors.append({
                "file": _norm(str(name)),
                "line": where[0],
                "column": where[1],
                "mutator": str(mutant.get("mutatorName") or ""),
                "replacement": "" if mutant.get("replacement") is None else str(mutant.get("replacement")),
                "status": str(mutant["status"]),
                "id": "" if mutant.get("id") is None else str(mutant.get("id")),
            })
    return {
        "readable": True,
        "reason": "",
        "survivors": survivors,
        "count": len(survivors) + count_only,
        "count_only": count_only,
    }


# --- The retrospective list ----------------------------------------------------------------------------------------


def _short(text: str) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= DETAIL_LIMIT else one[: DETAIL_LIMIT - 1] + "…"


def survivor_items(run: dict[str, Any], survivors: Iterable[dict[str, Any]], start: int = 1) -> list[dict[str, Any]]:
    """One retrospective item per survivor: kind unit_gap (a provisional kind before the triage sorts it), id MU-<n>
    counting from start, survivor True, and the file, line, mutator and replacement of the survivor. It affects the
    file and the PBIs that have the file in their targets."""
    items: list[dict[str, Any]] = []
    for offset, survivor in enumerate(survivors):
        number = start + offset
        file = str(survivor.get("file") or "")
        line = survivor.get("line")
        mutator = str(survivor.get("mutator") or "")
        replacement = str(survivor.get("replacement") or "")
        status = str(survivor.get("status") or "")
        change = f"{mutator}で「{_short(replacement)}」に変える" if replacement else f"{mutator}で変える"
        where = f"{file}:{line}" if line else file
        what = f"{where} を{change}と、テストが落ちない"
        items.append(
            retro.make_item(
                "unit_gap",
                f"{ID_PREFIX}{number}",
                what=what,
                why="mutation のテストで、変えた中身がどのテストにも見つからなかった"
                + (f"（{status}）" if status else ""),
                tried="mutation のコマンドを流して見つかった。まだ直していない",
                state="生き残り",
                options=OPTIONS,
                recommendation=OPTION_RECOMMENDATION,
                affects_pbis=retro._owners(run, [file]),
                affects_files=[file] if file else [],
                source={"record": "mutation", "id": str(survivor.get("id") or "")},
                survivor=True,
                file=file,
                line=line,
                mutator=mutator,
                replacement=replacement,
            )
        )
    return items


# --- The run's record ----------------------------------------------------------------------------------------------


def skip_record(reason: str, cause: str) -> dict[str, Any]:
    """run["mutation"] for a stage that did not run: result skipped, no survivors, the reason and its cause."""
    return {"result": "skipped", "survivors": 0, "reason": str(reason), "cause": str(cause)}


def off_record(run: dict[str, Any]) -> dict[str, Any] | None:
    """run["mutation"] for a run whose survey turned mutation off or found no mutation command, or None for a run
    saved without the survey's decision (it has mutation off and no record, so its report is as before)."""
    if not isinstance(run, dict) or "mutation_enabled" not in run:
        return None
    reason = str(run.get("mutation_reason") or "").strip()
    if reason == survey.MUTATION_REASONS["no_command"] or (run.get("mutation_enabled") and not run.get("mutation_commands")):
        return skip_record(NO_COMMAND_TEXT, CAUSE_NO_COMMAND)
    return skip_record(reason or "mutation を切った", CAUSE_OFF)


def outcome(reads: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The record of one mutation check from the read_report results of its reports, and the survivors with detail.

    Survivors with a location make it survived (their number is the record's survivors; those without a location are
    counted in count_only). With none: passed when every report was read and nothing survived, else unreadable, with
    the number of survivors when the reports gave one (survivors None when they did not) and the reasons.
    """
    reads = [r for r in reads if isinstance(r, dict)]
    survivors = [s for r in reads if r.get("readable") for s in r.get("survivors") or []]
    count_only = sum(int(r.get("count_only") or 0) for r in reads if r.get("readable"))
    unreadable = list(dict.fromkeys(str(r.get("reason") or "") for r in reads if not r.get("readable")))
    if not reads:
        unreadable = ["mutation の結果のファイルが無い"]
    record: dict[str, Any]
    if survivors:
        record = {"result": "survived", "survivors": len(survivors)}
        if count_only:
            record["count_only"] = count_only
        if unreadable:
            record["reason"] = "; ".join(r for r in unreadable if r)
    elif not unreadable and not count_only:
        record = {"result": "passed", "survivors": 0}
    elif not unreadable:
        record = {"result": "unreadable", "survivors": count_only, "count_only": count_only, "reason": NO_LOCATION_TEXT}
    else:
        record = {"result": "unreadable", "survivors": count_only or None, "reason": "; ".join(r for r in unreadable if r)}
        if count_only:
            record["count_only"] = count_only
    return record, survivors


def skipped_check_label(run: dict[str, Any]) -> str | None:
    """The report's name for the mutation stage among the skipped machine checks, when it was skipped for having no
    mutation command; None otherwise (also for a run with no record)."""
    record = run.get("mutation") if isinstance(run, dict) else None
    if isinstance(record, dict) and record.get("result") == "skipped" and record.get("cause") == CAUSE_NO_COMMAND:
        return SKIPPED_CHECK_LABEL
    return None


# --- The report ----------------------------------------------------------------------------------------------------


def report_line(run: dict[str, Any]) -> list[str]:
    """The report's line for the run's mutation record, or [] when the run has none.

    run["mutation"] has `result` (passed, survived, unreadable or skipped), `survivors` (the number of survivors)
    and `reason`. A survived record also shows its `count_only` and `reason` (part of the reports could not be read)
    after the count. For example "- Mutation: 生き残り 3 件を振り返りの一覧に入れた", "- Mutation: 結果を読めなかった
    （生き残りの数だけ: 2 件）" or "- Mutation: mutation のコマンドが無いため流していない".
    """
    record = run.get("mutation") if isinstance(run, dict) else None
    if not isinstance(record, dict) or not record:
        return []
    result = record.get("result")
    count = record.get("survivors")
    count = count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None
    reason = str(record.get("reason") or "").strip()
    if result == "passed":
        return ["- Mutation: 生き残りは無かった"]
    if result == "survived":
        line = f"- Mutation: 生き残り {count or 0} 件を振り返りの一覧に入れた"
        count_only = record.get("count_only")
        notes = []
        if isinstance(count_only, int) and not isinstance(count_only, bool) and count_only > 0:
            notes.append(f"ほかに位置の無い生き残り {count_only} 件は数だけ")
        if reason:
            notes.append(f"一部の結果を読めなかった: {reason}")
        return [f"{line}（{'。'.join(notes)}）" if notes else line]
    if result == "unreadable":
        if count:
            return [f"- Mutation: 結果を読めなかった（生き残りの数だけ: {count} 件）"]
        return [f"- Mutation: 結果を読めなかった（{reason}）" if reason else "- Mutation: 結果を読めなかった"]
    if result == "skipped":
        if not reason:
            return [f"- Mutation: {NO_COMMAND_TEXT}"]
        return [f"- Mutation: {reason}" if "流していない" in reason else f"- Mutation: 流していない（{reason}）"]
    return []


# --- The final check's one run ---------------------------------------------------------------------------------------
# At the start of the fix stage the run keeps a copy of the work tree (tree_snapshot). The final check runs the
# mutation command once on the files the fix stage changed since (changed_since), and the survivors the mutation stage
# had not found (new_survivors) become leftovers of kind mutation_survivor. Nothing is built or run again after it.

SNAPSHOT_SKIP_PREFIX = RECORD_PREFIX


def tree_snapshot(root: Path) -> dict[str, str] | None:
    """A copy of the work tree: each file (tracked or untracked and not ignored, without docs/pbi/) -> its sha256.

    None when root is not a git work tree or git cannot list its files. A file that cannot be read is left out.
    """
    root = Path(root)
    code, out = _git(root, "rev-parse", "--is-inside-work-tree")
    if code or out.strip() != "true":
        return None
    code, listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--")
    if code:
        return None
    files: dict[str, str] = {}
    for rel in listed.split("\0"):
        if not rel or rel in files or rel.startswith(SNAPSHOT_SKIP_PREFIX):
            continue
        path = root / rel
        try:
            if not path.is_file():
                continue
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return files


def changed_since(root: Path, before: dict[str, str] | None, exclude: Iterable[str] = ()) -> tuple[list[str], str]:
    """The files (sorted) that exist now and differ from the copy `before` (new, or another sha256), and the reason there are
    none to give. Test files (plan.is_test_file), files under docs/pbi/ and the files in exclude are left out. With no
    copy, or a work tree that cannot be listed, the files are [] and the reason says why."""
    if not isinstance(before, dict):
        return [], "修正の段の始めの作業ツリーの写しが無いため、変えたファイルを調べられなかった"
    now = tree_snapshot(root)
    if now is None:
        return [], "git の作業ツリーでないため、変えたファイルを調べられなかった"
    skip = {_norm(e) for e in exclude or [] if str(e).strip()}
    files = sorted([
        rel for rel, digest in now.items()
        if before.get(rel) != digest and rel not in skip and not plan.is_test_file(rel)
    ])
    return files, ""


def survivor_key(survivor: dict[str, Any]) -> tuple[str, int | None, str, str]:
    """What tells one survivor from another: its file, line, replacement and mutator."""
    line = survivor.get("line")
    line = line if isinstance(line, int) and not isinstance(line, bool) else None
    return (
        _norm(str(survivor.get("file") or "")),
        line,
        str(survivor.get("replacement") or ""),
        str(survivor.get("mutator") or ""),
    )


def known_keys(run: dict[str, Any]) -> set[tuple[str, int | None, str, str]]:
    """The survivors the mutation stage found: the ones kept in run["mutation"]["found"] and the survivor items of the
    run's retrospective list (the list may be unreadable, then only the first)."""
    keys: set[tuple[str, int | None, str, str]] = set()
    record = run.get("mutation") if isinstance(run.get("mutation"), dict) else {}
    for found in record.get("found") or []:
        if isinstance(found, dict):
            keys.add(survivor_key(found))
    try:
        items = retro.load_items(run)
    except Exception:  # an unreadable or missing list: only what run["mutation"] kept
        items = []
    for item in items:
        if isinstance(item, dict) and item.get("survivor"):
            keys.add(survivor_key(item))
    return keys


def new_survivors(run: dict[str, Any], survivors: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The survivors of the final check's report that the mutation stage had not found (each once)."""
    known = known_keys(run)
    fresh: list[dict[str, Any]] = []
    for survivor in survivors:
        key = survivor_key(survivor)
        if key in known:
            continue
        known.add(key)
        fresh.append(survivor)
    return fresh


def final_what(survivor: dict[str, Any]) -> str:
    """The leftover's text for one new survivor of the final check."""
    file = str(survivor.get("file") or "")
    line = survivor.get("line")
    mutator = str(survivor.get("mutator") or "")
    replacement = str(survivor.get("replacement") or "")
    where = f"{file}:{line}" if line else file
    change = f"{mutator}で「{_short(replacement)}」に変える" if replacement else f"{mutator}で変える"
    return f"最後の検査の Mutation で、{where} を{change}と、テストが落ちない（新しい生き残り）"


def final_lines(run: dict[str, Any]) -> list[str]:
    """The report's line for the final check's mutation run, or [] when the run did not make one."""
    record = run.get("final_mutation") if isinstance(run, dict) else None
    if not isinstance(record, dict) or not record.get("result"):
        return []
    result = record["result"]
    if result == "survived":
        return [f"- 最後の検査の Mutation: 新しい生き残り {record.get('new', 0)} 件を残りにした"]
    if result == "passed":
        return ["- 最後の検査の Mutation: 新しい生き残りは無かった"]
    reason = str(record.get("reason") or "").strip()
    return [f"- 最後の検査の Mutation: 結果を読めなかった（{reason}）。残りは作っていない" if reason
            else "- 最後の検査の Mutation: 結果を読めなかった。残りは作っていない"]
