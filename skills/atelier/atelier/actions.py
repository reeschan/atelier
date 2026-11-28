"""Build idempotent next actions, approval pages, and role prompts for each state."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import (
    acceptance,
    backlog,
    flow,
    guards,
    hidden,
    interview,
    locks,
    mutation,
    pages,
    plan,
    record,
    retro,
    runners,
    state,
    survey,
    template,
)

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

ASK_CHOICES: dict[str, tuple[str, list[dict[str, str]], str]] = {
    "awaiting_spec_approval": (
        "spec_approval",
        [
            {"id": "approve", "label": "仕様を承認する"},
            {"id": "revise", "label": "仕様を直す"},
        ],
        "作成された仕様を確認し、承認するか修正するかを選んでください。",
    ),
    "awaiting_plan_approval": (
        "plan_approval",
        [
            {"id": "approve", "label": "計画を承認する"},
            {"id": "revise", "label": "計画を直す"},
            {"id": "sensitive", "label": "sensitive がある"},
        ],
        "PBI の計画を確認し、承認・修正・sensitive の指定を選んでください。",
    ),
    "awaiting_fix_approval": (
        "fix_approval",
        [
            {"id": "approve", "label": "直す一覧を承認する"},
            {"id": "nothing_to_fix", "label": "直すものがない（報告へ）"},
        ],
        "振り返りの一覧の仕分け結果を確認し、修正へ進むかを選んでください。",
    ),
    "asking_plan_return": (
        "plan_return",
        [
            {"id": "replan", "label": "計画を直す"},
            {"id": "continue", "label": "異議として続ける（振り返りに回す）"},
        ],
        "作業者が stop を返しました。その PBI と、それに依る PBI だけを止め、wave のほかの PBI は作り終えました。"
        "計画を直すか、異議として振り返りに回して続けるかを選んでください。",
    ),
    "asking_budget": (
        "budget",
        [
            {"id": "resume", "label": "続ける"},
            {"id": "stop", "label": "止めて報告する"},
        ],
        "予算の上限に達しそうです。続けるか止めるかを選んでください。",
    ),
    "asking_plan_broken": (
        "plan_broken",
        [
            {"id": "replan", "label": "計画を組み直す"},
            {"id": "resume", "label": "同じ PBI をやり直す"},
            {"id": "stop", "label": "止めて報告する"},
        ],
        "計画の前提が崩れました。計画を組み直すか、同じ PBI をやり直すか、止めるかを選んでください。",
    ),
    "asking_omm": (
        "omm",
        [
            {"id": "scan", "label": "全体を走査してキャッシュを作る"},
            {"id": "skip", "label": "OMM なしで調べる"},
        ],
        "この commit で使える OMM の走査がキャッシュにありません。全体を走査してキャッシュを作ってから調べるか、OMM なしで調べるかを選んでください。",
    ),
    "asking_sensitive": (
        "sensitive",
        [
            {"id": "resume", "label": "外して続ける"},
            {"id": "stop", "label": "止めて報告する"},
        ],
        "sensitive な対象が見つかりました。外して続けるか止めるかを選んでください。",
    ),
    "asking_template_switch": (
        "template_switch",
        [
            {"id": "drop", "label": "既定のテンプレートに戻して続ける"},
            {"id": "keep", "label": "切り替えを延長して続ける"},
            {"id": "stop", "label": "止めて報告する"},
        ],
        "テンプレートの切り替え期限が過ぎました。対応を選んでください。",
    ),
}


def active_template(run: dict[str, Any]) -> dict[str, Any]:
    tmpl = run.get("active_template")
    if tmpl is not None:
        return tmpl
    loaded = template.load_template(run.get("template_path"), run.get("agents_path"))
    run["active_template"] = loaded
    run["limits"] = dict(loaded["limits"])
    return loaded


def facts_file_path(run_root: Path, run: dict[str, Any]) -> Path:
    return Path(run.get("facts_file") or (state.run_dir(run_root) / "results" / "survey.json"))


def load_facts(run_root: Path, run: dict[str, Any]) -> dict[str, Any]:
    path = facts_file_path(run_root, run)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def rule_docs_for(run_root: Path, run: dict[str, Any], tmpl: dict[str, Any]) -> list[str]:
    """Rule documents from the fact sheet, unless the template turns section.rule_docs off."""
    if not template.should_read(tmpl, "section.rule_docs"):
        return []
    return survey.rule_doc_paths(load_facts(run_root, run))


def check_commands(run: dict[str, Any], kind: str) -> list[str]:
    """Commands for a check: the wave's PBIs, the fixed files' PBIs, the plan's E2E, or the final check (both)."""
    pbis = run.get("pbis", [])
    plan_checks = list(run.get("plan_checks") or [])
    if kind == "e2e":
        return list(run.get("plan_e2e") or [])
    if kind == "fixcheck":
        files = [f for group in (run.get("fix_groups") or []) for f in _group_files(group)]
        return plan.fix_commands(pbis, plan_checks, files)
    if kind == "final":
        # The whole check after the fix stage (the plan's checks and the fixed files' PBIs' checks), then E2E.
        return list(dict.fromkeys([*check_commands(run, "fixcheck"), *check_commands(run, "e2e")]))
    checked = [p for p in pbis if p.get("status") in ("built", "failed")]
    return plan.wave_commands(checked, plan_checks)


def finish_e2e(run_root: Path, run: dict[str, Any], result: dict[str, Any] | None) -> None:
    """The one way on after E2E: passed, failed, or skipped (result None, the plan has no E2E commands).

    A failed E2E does not go back to the fix stage: its failed commands and the end of its output become e2e_failure
    items of the retrospective list. With mutation on and a mutation command (flow.mutation_due) the run goes to the
    mutation stage next (make_mutation_check); else it keeps why mutation did not run (mutation.off_record, nothing
    for a run saved without the survey's decision) and takes the transition to the triage (flow.AFTER_E2E), where a
    list with nothing to sort skips the triage, and with nothing to show either, the fix approval, to the report.
    """
    commands = check_commands(run, "e2e")
    if result is None:
        run["e2e_skipped"] = True
        run["e2e"] = {"result": "skipped", "commands": []}
        retro.ensure(run_root, run)
    elif result.get("exit_code") == 0:
        run["e2e"] = {"result": "passed", "commands": commands}
        retro.ensure(run_root, run)
    else:
        failed = [
            {"command": str(c["command"]), "exit_code": c.get("exit_code")}
            for c in result.get("commands") or []
            if isinstance(c, dict) and c.get("command") and c.get("exit_code")
        ]
        output = result.get("output") or result.get("error") or result.get("summary") or ""
        run["e2e"] = {
            "result": "failed",
            "commands": commands,
            "exit_code": result.get("exit_code"),
            "failed": failed,
            "output": state.output_tail(str(output)),
        }
        retro.add_e2e_failure(run_root, run)
    if not flow.mutation_due(run):
        off = mutation.off_record(run)
        if off is not None:
            run["mutation"] = off
    flow.apply_event(run, "e2e_done")
    if run["state"] == "triaging":
        _skip_empty_triage(run)


def mutation_excluded(run_root: Path, run: dict[str, Any]) -> list[str]:
    """The files the mutation command is not given: the locked files and the lock list of a locked run, and the run's
    goal and spec files when they are in the work tree (they are the run's input, not its code)."""
    out: list[str] = []
    kept = run.get("lock") or {}
    if kept:
        out += [str(f) for f in kept.get("files") or []]
        out.append(str(kept.get("list") or locks.LIST_PATH))
    root = Path(run_root).resolve()
    for key in ("goal_file", "spec_file"):
        if not run.get(key):
            continue
        try:
            out.append(Path(str(run[key])).resolve().relative_to(root).as_posix())
        except (OSError, ValueError):
            continue
    return list(dict.fromkeys(out))


def make_mutation_check(run_root: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """The mutation stage's one check: each mutation command with {files} filled with the files the run changed (from
    the base commit, without tests, the run's records and the locked files: mutation.changed_files) and {report} with a
    JSON file under docs/pbi/results/<check id>/, which finish_mutation reads.

    With no file to give it (none changed, they could not be found, or every name has characters a shell would read)
    no check is made: the stage is skipped with the reason, the run goes on to the triage and None is returned.
    """
    commands = [str(c) for c in run.get("mutation_commands") or [] if str(c).strip()]
    if not flow.mutation_due(run) or not commands:
        finish_mutation(run_root, run, None, skipped=mutation.off_record(run) or mutation.skip_record(
            mutation.NO_COMMAND_TEXT, mutation.CAUSE_NO_COMMAND
        ))
        return None
    files, why = mutation.changed_files(run_root, run.get("base_commit"), exclude=mutation_excluded(run_root, run))
    if why or not files:
        finish_mutation(run_root, run, None, skipped=mutation.skip_record(why or mutation.NO_FILES_TEXT, mutation.CAUSE_NO_FILES))
        return None
    check_id = f"mutation-{run['counters']['launch_seq'] + 1:04d}"
    results_dir = f"{state.run_dir(Path('.')).as_posix()}/results/{check_id}"
    filled: list[str] = []
    reports: list[str] = []
    left_out: list[str] = []
    for index, command in enumerate(commands, start=1):
        report = f"{results_dir}/mutation.json" if len(commands) == 1 else f"{results_dir}/mutation-{index}.json"
        text, left = mutation.fill_command(command, files, report)
        left_out += [path for path in left if path not in left_out]
        filled.append(text)
        reports.append(report)
    given = [f for f in files if f not in left_out]
    if not given:
        finish_mutation(run_root, run, None, skipped={
            **mutation.skip_record(mutation.UNSAFE_FILES_TEXT, mutation.CAUSE_NO_FILES), "left_out": left_out,
        })
        return None
    (run_root / results_dir).mkdir(parents=True, exist_ok=True)
    for report in reports:
        (run_root / report).unlink(missing_ok=True)
    return _check_action(
        run_root, run, "mutation", filled, stage="mutation", mutation={"files": given, "left_out": left_out, "reports": reports}
    )


def finish_mutation(
    run_root: Path,
    run: dict[str, Any],
    result: dict[str, Any] | None,
    pending: dict[str, Any] | None = None,
    *,
    skipped: dict[str, Any] | None = None,
) -> None:
    """The mutation stage is over, once: its check is done (result) or it was skipped (skipped, its record).

    The check goes by the JSON reports it wrote (mutation.read_report), whatever the commands' exit codes (a tool may
    exit non-zero for survivors). Each survivor with a location joins the retrospective list as a unit_gap item with
    survivor true (retro.add_survivors, ids that clash with no item); an unreadable report adds none and keeps only
    the number of survivors when it is known. run["mutation"] keeps the result (passed, survived, unreadable or
    skipped) and the number. The run then goes to the triage, never back to the fix stage: a list with nothing to sort
    skips it as after E2E.
    """
    if skipped is not None or result is None:
        record = dict(skipped or mutation.skip_record(mutation.NO_COMMAND_TEXT, mutation.CAUSE_NO_COMMAND))
    else:
        kept = (pending or {}).get("mutation") or {}
        reads = [mutation.read_report(run_root / str(report)) for report in kept.get("reports") or []]
        record, survivors = mutation.outcome(reads)
        record.update({
            "check": (pending or {}).get("launch_id"),
            "commands": list((pending or {}).get("commands") or []),
            "files": list(kept.get("files") or []),
            "exit_code": result.get("exit_code"),
        })
        if kept.get("left_out"):
            record["left_out"] = list(kept["left_out"])
        if survivors:
            # What the stage found, so the final check can tell a new survivor from one already on the list.
            record["found"] = [
                {k: s.get(k) for k in ("file", "line", "mutator", "replacement")} for s in survivors
            ]
            retro.add_survivors(
                run_root, run, lambda start: mutation.survivor_items(run, survivors, start), mutation.ID_PREFIX
            )
        else:
            retro.ensure(run_root, run)
    run["mutation"] = record
    flow.apply_event(run, "mutation_done")
    if run["state"] == "triaging":
        _skip_empty_triage(run)


def snapshot_fix_tree(run_root: Path, run: dict[str, Any]) -> None:
    """At the start of the fix stage, once: keep a copy of the work tree (each file's sha256) in a file under
    <git common dir>/atelier/<run>/ (not in run.json, which is rewritten on every change) and its path in
    run["fix_tree"]; the final check's one mutation run is compared with it. None when the work root is not a git work
    tree or the copy cannot be written. Taken before the first fix launch is made, and never again (the key stays)."""
    if run.get("state") == "fixing" and "fix_tree" not in run:
        tree = mutation.tree_snapshot(run_root)
        path: Path | None = None
        if tree is not None:
            try:
                path = locks.outside_dir(run_root, run["run_id"]) / "fix_tree.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(tree, sort_keys=True), encoding="utf-8", newline="\n")
            except (OSError, KeyError):
                path = None
        run["fix_tree"] = str(path) if path else None


def _read_fix_tree(run: dict[str, Any]) -> dict[str, str] | None:
    """The copy snapshot_fix_tree kept, read from its file; None when there is none or it cannot be read."""
    where = run.get("fix_tree")
    if not isinstance(where, str) or not where:
        return None
    try:
        data = json.loads(Path(where).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _final_mutation(run_root: Path, run: dict[str, Any], results_dir: str) -> list[str]:
    """The mutation commands the final check runs once, on the files the fix stage changed since the copy taken at its
    start (without tests, the run's records and the locked files); [] when there is nothing to run: mutation is off or
    has no command, no file changed, or the final check is not the first (run["final_mutation"] is already there).
    The commands, their reports and the files go to run["final_mutation"], which finish_final_check reads."""
    commands = [str(c) for c in run.get("mutation_commands") or [] if str(c).strip()]
    if run.get("final_mutation") or not flow.mutation_due(run) or not commands:
        return []
    files, _ = mutation.changed_since(run_root, _read_fix_tree(run), exclude=mutation_excluded(run_root, run))
    if not files:
        return []
    filled: list[str] = []
    reports: list[str] = []
    left_out: list[str] = []
    for index, command in enumerate(commands, start=1):
        report = f"{results_dir}/mutation.json" if len(commands) == 1 else f"{results_dir}/mutation-{index}.json"
        text, left = mutation.fill_command(command, files, report)
        left_out += [path for path in left if path not in left_out]
        filled.append(text)
        reports.append(report)
    given = [f for f in files if f not in left_out]
    if not given:
        return []
    (run_root / results_dir).mkdir(parents=True, exist_ok=True)
    for report in reports:
        (run_root / report).unlink(missing_ok=True)
    run["final_mutation"] = {"commands": filled, "reports": reports, "files": given, "left_out": left_out}
    return filled


# The key of a final check result whose mutation rows and exit code _without_final_mutation already took out.
_ORDINARY_ONLY = "mutation_left_out"


def _unreported_exit_code(result: dict[str, Any], mutation_commands: set[str]) -> Any:
    """The exit code that stands for the commands with no row of their own in a check's result: the check's own exit
    code. When the check also ran mutation commands, that code stands for the others only when it is 0 or when every
    mutation command has its own row with exit code 0; otherwise it may be a mutation command's (which counts for
    nothing) or another command's, and nothing tells which: the result is refused (state.StateError) rather than taken
    as passed or failed. drive writes a row for each command."""
    code = result.get("exit_code")
    if not mutation_commands or not code:
        return code
    rows = {str(c.get("command")): c.get("exit_code") for c in result.get("commands") or [] if isinstance(c, dict)}
    if all(rows.get(c) == 0 for c in mutation_commands):
        return code
    raise state.StateError(
        "the final check's result must give each command its own exit_code: its exit code may be the mutation "
        "run's, so it cannot stand for a command with no row (run the check again with drive)"
    )


def _without_final_mutation(
    result: dict[str, Any], mutation_commands: set[str], others: list[str]
) -> dict[str, Any]:
    """The final check's result without the mutation commands: their rows are dropped and their exit codes count for
    nothing. A result judged on locked cases (judge_final) already has the right exit code. For the rest it is the first
    failing other command's, else, when another command has no row of its own, the exit code that stands for it
    (_unreported_exit_code), else 0. A result this has already cleaned is returned as it is."""
    if result.get(_ORDINARY_ONLY):
        return result
    rows = [c for c in result.get("commands") or [] if isinstance(c, dict) and str(c.get("command")) not in mutation_commands]
    if "cases" in result:
        return {**result, "commands": rows}
    failing = [c for c in rows if c.get("exit_code")]
    reported = {str(c.get("command")) for c in rows}
    unreported = [c for c in others if c not in reported]
    if failing:
        code = failing[0]["exit_code"]
    elif unreported:
        code = _unreported_exit_code(result, mutation_commands) or 0
    else:
        code = 0
    return {**result, "commands": rows, "exit_code": code, _ORDINARY_ONLY: True}


def ordinary_final_result(
    run: dict[str, Any], result: dict[str, Any], commands: list[str] | None = None
) -> dict[str, Any]:
    """The final check's result as its ordinary commands left it: without the rows and the exit code of the final
    check's mutation run (_without_final_mutation) when it ran one, else the result as it is. commands are the check's
    commands (by default the final check's). The check's record and finish_final_check both go by it."""
    kept = run.get("final_mutation")
    if not isinstance(kept, dict) or not kept.get("commands") or kept.get("result"):
        return result
    drop = {str(c) for c in kept["commands"]}
    given = list(commands if commands is not None else check_commands(run, "final"))
    return _without_final_mutation(result, drop, [c for c in given if c not in drop])


def _settle_final_mutation(run: dict[str, Any]) -> None:
    """Read the reports of the final check's mutation run (once) and leave each new survivor over. A survivor already
    found by the mutation stage is not new. An unreadable result makes no leftover; the record says so."""
    kept = run.get("final_mutation")
    if not isinstance(kept, dict) or kept.get("result"):
        return
    root = Path(str(run.get("root") or "."))
    record, survivors = mutation.outcome([mutation.read_report(root / str(r)) for r in kept.get("reports") or []])
    fresh = mutation.new_survivors(run, survivors)
    for survivor in fresh:
        state.add_leftover(
            run,
            "mutation_survivor",
            mutation.final_what(survivor),
            output=mutation.final_what(survivor),
            file=survivor.get("file"),
            line=survivor.get("line"),
            mutator=survivor.get("mutator"),
            replacement=survivor.get("replacement"),
            status=survivor.get("status"),
        )
    kept["survivors"] = len(survivors)
    kept["new"] = len(fresh)
    if survivors:
        kept["result"] = "survived" if fresh else "passed"
    else:
        kept["result"] = "passed" if record["result"] == "passed" else "unreadable"
    if kept["result"] == "unreadable":
        kept["reason"] = str(record.get("reason") or "")


def finish_final_check(run: dict[str, Any], result: dict[str, Any] | None, commands: list[str] | None = None) -> None:
    """The final check is over (result None: there was nothing to run). Nothing is built again after it.

    When the check also ran the mutation command on the files the fix stage changed (run["final_mutation"]), that
    command's exit code is not the check's: it is taken out of the result and the commands first, and the survivors of
    its report that the mutation stage had not found are left over after the check's own failures. A final check with
    only that command had nothing else to run.
    """
    kept = run.get("final_mutation")
    if not isinstance(kept, dict) or not kept.get("commands") or kept.get("result"):
        _finish_final_check(run, result, commands)
        return
    drop = {str(c) for c in kept["commands"]}
    given = list(commands if commands is not None else check_commands(run, "final"))
    others = [c for c in given if c not in drop]
    cleaned = None if result is None else ordinary_final_result(run, result, given)
    if cleaned is not None and not others and not cleaned.get("cases"):
        cleaned = None
    _finish_final_check(run, cleaned, others, before_done=lambda: _settle_final_mutation(run))


def _finish_final_check(
    run: dict[str, Any], result: dict[str, Any] | None, commands: list[str] | None = None, *, before_done: Any = None
) -> None:
    """finish_final_check for a result that holds no mutation command. before_done runs after the leftovers of the
    check's own failures are on the run and before the run goes to the report.

    Every failed command becomes a leftover on the run (its kind, the command, the end of the output and the fix list
    items it comes from); a failed check that does not tell which command failed is one leftover for all of them.
    In a locked run, every locked case the final check had to see pass and did not (judge_final) is a leftover too.
    The carry-overs on the fix list settle as fixed when their commands passed and their locked cases did. Then the
    run goes to the report.
    """
    commands = list(commands if commands is not None else check_commands(run, "final"))
    e2e = set(run.get("plan_e2e") or [])
    fix_items = [item for item in run.get("fix_list") or [] if item.get("id")]
    if result is None:
        run["final_check"] = {"result": "skipped", "commands": []}
        _settle_fixed_carry_overs(run, set(), passed_all=True)
        if before_done:
            before_done()
        flow.apply_event(run, "final_check_done")
        return
    exit_code = result.get("exit_code")
    output = str(result.get("output") or result.get("error") or result.get("summary") or "")
    per_command = [c for c in result.get("commands") or [] if isinstance(c, dict) and c.get("command")]
    failed = [c for c in per_command if c.get("exit_code")]
    cases = {str(cid): c for cid, c in (result.get("cases") or {}).items() if isinstance(c, dict)}
    unpassed = {cid: c for cid, c in cases.items() if c.get("end") != "passed"}
    blocked = {str(i) for c in unpassed.values() for i in c.get("items") or []}
    run["final_check"] = {
        "result": "passed" if exit_code == 0 else "failed",
        "commands": commands,
        "exit_code": exit_code,
        "failed": [{"command": str(c["command"]), "exit_code": c.get("exit_code")} for c in failed],
    }
    if cases:
        run["final_check"]["cases"] = {cid: c.get("end") for cid, c in cases.items()}
    if result.get("commands_passed", exit_code == 0):
        _settle_fixed_carry_overs(run, set(), passed_all=True, blocked=blocked)
    else:
        for c in failed:
            command = str(c["command"])
            state.add_leftover(
                run,
                "e2e_failure" if command in e2e else "check_failure",
                f"最後の検査で {command} が落ちた",
                command=command,
                exit_code=c.get("exit_code"),
                output=str(c.get("output") or output),
                items=_items_for_command(run, fix_items, command),
            )
        if not failed:
            state.add_leftover(
                run,
                "check_failure",
                f"最後の検査が落ちた（どのコマンドが落ちたかは結果に無い）: {'、'.join(commands)}",
                exit_code=exit_code,
                output=output,
                items=[item["id"] for item in fix_items],
                commands=commands,
            )
        passed = {str(c["command"]) for c in per_command if not c.get("exit_code")}
        _settle_fixed_carry_overs(run, passed, passed_all=False, blocked=blocked)
    for cid, c in unpassed.items():
        state.add_leftover(
            run,
            "check_failure",
            f"最後の検査で受け入れのケース {cid} が通らなかった（{c.get('end')}）",
            command=c.get("command"),
            output=str(c.get("why") or ""),
            items=[str(i) for i in c.get("items") or []],
            case=cid,
        )
    if before_done:
        before_done()
    flow.apply_event(run, "final_check_done")


def final_case_plan(run: dict[str, Any], results_dir: str) -> dict[str, Any] | None:
    """The locked cases a locked run's final check has to see pass, and how it runs them; None when there are none.

    They are the cases of the carry-overs on the fix list (the locked cases assigned to their PBIs, but those a worker
    left red with an objection) and the cases of the unlocks that fixed the implementation (their lines were locked
    again, and a fix group then made the implementation pass them). Their requirements' acceptance test files run with
    the acceptance command, each writing JUnit XML under results_dir (acceptance.wave_case_plan). Returns {"groups",
    "unrun", "cases": each case -> the fix list items it comes from}.
    """
    locked = locks.locked_cases(run)
    assigned = {
        str(case["id"]): str(case["pbi"])
        for sc in acceptance.scenarios(run)
        for case in sc.get("cases") or []
        if isinstance(case, dict) and str(case.get("id")) in locked and case.get("pbi")
    }
    excused = acceptance.objection_red_cases(run, assigned)
    listed = {item["id"] for item in run.get("fix_list") or [] if item.get("kind") == "carry_over"}
    cases: dict[str, list[str]] = {}
    for co in state.open_carry_overs(run):
        if co["id"] not in listed:
            continue
        held = set(co.get("pbis") or [])
        for cid in locked:
            if assigned.get(cid) in held and cid not in excused:
                cases.setdefault(cid, []).append(co["id"])
    for record in run.get("unlocks") or []:
        if record.get("fix") != "implementation":
            continue
        for cid in record.get("cases") or []:
            if str(cid) in locked:
                items = cases.setdefault(str(cid), [])
                if record.get("item") and record["item"] not in items:
                    items.append(str(record["item"]))
    if not cases:
        return None
    requirements = list(dict.fromkeys(locked[cid] for cid in locked if cid in cases))
    groups, unrun = acceptance.wave_case_plan(run, requirements, results_dir)
    return {"groups": groups, "unrun": unrun, "cases": cases}


def judge_final(run_root: Path, run: dict[str, Any], pending: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """A locked run's final check result, judged on the locked cases it had to see pass as well as on the commands.

    The acceptance commands' exit codes are left out (a case left red with an objection may fail in the same file).
    Each case of the plan (pending["final"], final_case_plan) ends as its JUnit XML says, or missing when it did not
    run; one that did not pass fails the final check. The other commands stay in "commands". Returns the result with
    "exit_code" (the first failed other command's, else 1 when a case did not pass, else 0), "commands_passed" (the
    other commands passed) and "cases": each case -> {"end", "command", "items", "why"}. When another command the check
    ran (pending["commands"]) has no exit code of its own in the result, the check's own exit code stands for it when
    nothing else may have set it; a result where the final check's mutation run may have is refused
    (_unreported_exit_code, state.StateError).
    """
    final = pending.get("final") or {}
    groups = [g for g in final.get("groups") or [] if isinstance(g, dict)]
    # The final check's one mutation run is not part of the judgement: its exit code counts for nothing.
    mutating = {str(c) for c in (run.get("final_mutation") or {}).get("commands") or []}
    acceptance_commands = {str(g.get("command")) for g in groups} | mutating
    given = [c for c in result.get("commands") or [] if isinstance(c, dict)]
    rest = [c for c in given if str(c.get("command")) not in acceptance_commands]
    failing = [c for c in rest if c.get("exit_code")]
    # Without each command's exit code, the check's own exit code is all there is to go by: for the other commands
    # with no row in the result, or, when the action does not name its commands, for a result with no rows at all.
    scheduled = [str(c) for c in pending.get("commands") or [] if str(c) not in acceptance_commands]
    reported = {str(c.get("command")) for c in rest}
    unreported = [c for c in scheduled if c not in reported] if pending.get("commands") else [] if given else [None]
    rest_code = failing[0]["exit_code"] if failing else (_unreported_exit_code(result, mutating) or 0) if unreported else 0
    locked = locks.locked_cases(run)
    ids = list(locked)
    group_of = {str(rid): g for g in groups for rid in g.get("requirements") or []}
    read: dict[str, tuple[dict[str, str], str | None]] = {}
    cases: dict[str, dict[str, Any]] = {}
    for cid, items in (final.get("cases") or {}).items():
        rid = locked.get(str(cid), "")
        group = group_of.get(rid)
        if group is None:
            why = "; ".join(r for r in final.get("unrun") or [] if str(r).startswith(f"要件 {rid}:")) or "流す受け入れテストが無い"
            cases[str(cid)] = {"end": "missing", "command": None, "items": list(items), "why": why}
            continue
        if group["junit"] not in read:
            testcases, error = acceptance.read_junit(Path(run_root) / group["junit"])
            read[group["junit"]] = (acceptance._case_ends(testcases, ids)[0], error)
        ends, error = read[group["junit"]]
        cases[str(cid)] = {"end": ends.get(str(cid)) or "missing", "command": group["command"], "items": list(items), "why": error or ""}
    unpassed = [cid for cid, c in cases.items() if c["end"] != "passed"]
    rules = (["G9"] if rest_code else []) + ([acceptance.WAVE_CASES_RULE] if unpassed else [])
    return {
        **result,
        "exit_code": rest_code or (1 if unpassed else 0),
        "commands_passed": not rest_code,
        "commands": rest,
        "cases": cases,
        "rules": rules,
    }


def _make_final_check(run_root: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """The final check: the fixed files' PBIs' checks, the plan's checks and E2E, and in a locked run first the
    acceptance commands of the locked cases it has to see pass (final_case_plan). With nothing to run it is finished
    here and None is returned."""
    commands = check_commands(run, "final")
    check_id = f"final-{run['counters']['launch_seq'] + 1:04d}"
    results_dir = f"{state.run_dir(Path('.')).as_posix()}/results/{check_id}"
    final = final_case_plan(run, results_dir) if locked_wave(run) else None
    # The mutation command runs once, last, on the files the fix stage changed; its exit code is not the check's.
    mutating = _final_mutation(run_root, run, results_dir)
    if final is None:
        if not commands and not mutating:
            finish_final_check(run, None)
            return None
        return _check_action(run_root, run, "final", [*commands, *mutating])
    runs = [g["command"] for g in final["groups"]]
    commands = [*runs, *[c for c in commands if c not in runs]]
    if not commands and not mutating:
        # The cases cannot be run (no acceptance command or file): each is left over as missing. With a mutation
        # command to run, the check below runs it alone, and judge_final still finds every case missing.
        run.pop("final_mutation", None)
        finish_final_check(run, judge_final(run_root, run, {"final": final}, {"exit_code": 0, "commands": []}), [])
        return None
    (run_root / results_dir).mkdir(parents=True, exist_ok=True)
    for group in final["groups"]:
        (run_root / group["junit"]).unlink(missing_ok=True)
    return _check_action(run_root, run, "final", [*commands, *mutating], final=final)


def _items_for_command(run: dict[str, Any], fix_items: list[dict[str, Any]], command: str) -> list[str]:
    """The fix list items a failed command of the final check comes from: the items whose files' PBIs run it, or,
    for a command no fixed file's PBI runs (the plan's checks, E2E), every item of the fix list."""
    pbis = run.get("pbis", [])
    owned = [item["id"] for item in fix_items if command in plan.related_commands(pbis, _group_files([item]))]
    return owned or [item["id"] for item in fix_items]


def _settle_fixed_carry_overs(
    run: dict[str, Any], passed: set[str], *, passed_all: bool, blocked: set[str] | None = None
) -> None:
    """The carry-overs on the fix list are fixed when the final check passed, or when each of their commands ran in
    it and passed; a blocked one (a locked case of it did not pass) stays open."""
    fixed = {item["id"] for item in run.get("fix_list") or [] if item.get("kind") == "carry_over"}
    for co in state.open_carry_overs(run):
        if co["id"] not in fixed or co["id"] in (blocked or set()):
            continue
        if passed_all or (co.get("commands") and set(co["commands"]) <= passed):
            state.settle_carry_over(run, co, "fixed")


def fix_open_leftovers(run: dict[str, Any], group: int | None, result: dict[str, Any]) -> list[dict[str, Any]]:
    """What a fix worker returned in `open` (it could not fix them) is left over, with its group's items."""
    groups = run.get("fix_groups") or []
    in_range = group is not None and 0 <= group < len(groups)
    items = [str(i.get("id")) for i in groups[group] if isinstance(i, dict) and i.get("id")] if in_range else []
    label = f"FIX-{group + 1}" if group is not None else "FIX"
    out = []
    opened = result.get("open")
    for entry in opened if isinstance(opened, list) else []:
        text = state.open_item_text(entry)
        if text:
            out.append(state.add_leftover(run, "fix_open", text, items=items, fix_group=label))
    return out


def queue_unlock_check(run: dict[str, Any], group: int | None, launch_id: str | None) -> bool:
    """When a fix group made of an unlock is built, put its check in line (it comes before any other launch)."""
    item = unlock_item(run, group)
    if item is None:
        return False
    run.setdefault("unlock_checks", []).append({"group": group, "item": item.get("id"), "launch_id": launch_id})
    return True


def make_unlock_check(run_root: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """The check of the next unlock whose fix worker returned (run["unlock_checks"]).

    The lock commit is made again in a temporary git worktree outside the work tree (locks.add_worktree), the fixed
    acceptance test file is copied into it, and the check runs the acceptance command on that file twice: there (its
    cwds entry) and in the work tree, each writing JUnit XML. The worktree is taken away when the check is done
    (settle_unlock_check). When the check cannot be made (no acceptance command, no file or no change in it, no
    worktree), the unlock is settled as not confirmed here and None is returned.
    """
    entry = run["unlock_checks"][0]
    if entry.get("worktree"):
        # A worktree an earlier try of this check made and did not take away.
        locks.remove_worktree(run_root, entry.pop("worktree"))
    item = unlock_item(run, entry.get("group")) or {}
    unlock = item.get("unlock") or {}
    kept = run.get("lock") or {}
    check_id = f"unlock-{run['counters']['launch_seq'] + 1:04d}"
    results_dir = f"{state.run_dir(Path('.')).as_posix()}/results/{check_id}"
    runs, why = acceptance.unlock_check_plan(run, unlock, results_dir)
    file = str(unlock.get("file") or "")
    if not why and not kept.get("commit"):
        why = "run に鍵が無い"
    if not why and not (run_root / file).is_file():
        why = f"直した受け入れテストのファイル {file} が作業ツリーに無い"
    if not why and not _changed_from_lock(run_root, kept["commit"], file):
        why = f"{file} が鍵のコミットの中身から変わっていない（直した行も足した行も無い）"
    if why:
        _settle_unconfirmed_unlock(run_root, run, entry, item, [why])
        return None
    try:
        tree = locks.add_worktree(run_root, kept["commit"])
    except state.StateError as exc:
        _settle_unconfirmed_unlock(run_root, run, entry, item, [f"一時的な worktree を作れなかった（{exc}）"])
        return None
    try:
        # One read of the file: the bytes copied into the worktree are the bytes hashed. The file's stat is taken
        # before the read, so a change made after it, even one put back later, shows at settle_unlock_check.
        stat = _file_stat(run_root / file)
        data = (run_root / file).read_bytes()
        copied = tree / file
        copied.parent.mkdir(parents=True, exist_ok=True)
        copied.write_bytes(data)
        for base in (tree, run_root):
            (base / results_dir).mkdir(parents=True, exist_ok=True)
            for c in runs:
                (base / c["junit"]).unlink(missing_ok=True)
    except OSError as exc:
        locks.remove_worktree(run_root, tree)
        _settle_unconfirmed_unlock(run_root, run, entry, item, [f"直したファイルを一時的な worktree に写せなかった（{exc}）"])
        return None
    entry["worktree"] = str(tree)
    # The content that is checked is the content that is locked again: settle_unlock_check compares it.
    entry["sha256"] = hashlib.sha256(data).hexdigest()
    entry["stat"] = stat
    action = _check_action(
        run_root,
        run,
        "unlock",
        [c["command"] for c in runs],
        stage="unlock",
        unlock={**entry, "runs": runs},
        cwds={c["command"]: str(tree) for c in runs if c["where"] == "lock_commit"},
    )
    if action.get("action") != "check":
        # A guard question came instead; the check is made again, with a new worktree, once it is answered.
        locks.remove_worktree(run_root, tree)
        entry.pop("worktree", None)
    return action


def _file_stat(path: Path) -> list[int]:
    """The file's modification time (in nanoseconds) and size: a write changes them, also one that puts the same
    bytes back."""
    st = path.stat()
    return [st.st_mtime_ns, st.st_size]


def _changed_from_lock(run_root: Path, commit: str, file: str) -> bool:
    """True when the file in the work tree is not the lock commit's blob (git compares it with the line ending
    conversion), or when that cannot be told."""
    try:
        blobs = locks.tree_blobs(run_root, commit, [file])
        return file not in blobs or bool(guards.locked_changes(run_root, blobs))
    except (state.StateError, RuntimeError):
        return True


def settle_unlock_check(run_root: Path, run: dict[str, Any], pending: dict[str, Any]) -> dict[str, Any]:
    """Settle an unlock's check from the JUnit XML its two runs wrote; the temporary worktree is taken away first.

    When the fixed and added lines held (acceptance.judge_unlock), the tests are locked again (locks.relock: the
    fixed file and the list with the unlock record, the copy, the commit id and the hash); for a decision to fix the
    implementation, a fix group then makes the implementation pass the new lines. When they did not, the file goes back
    to the lock commit's content and the unlock is left over. Returns the verdict.
    """
    info = pending.get("unlock") or {}
    queue = run.get("unlock_checks") or []
    entry = next((e for e in queue if e.get("group") == info.get("group")), queue[0] if queue else dict(info))
    item = unlock_item(run, entry.get("group")) or {}
    unlock = item.get("unlock") or {}
    tree = Path(info["worktree"]) if info.get("worktree") else None
    results: dict[str, tuple[list[dict[str, str]], str | None]] = {}
    try:
        for c in info.get("runs") or []:
            junit = Path(run_root) / c["junit"]
            source = tree / c["junit"] if c["where"] == "lock_commit" and tree is not None else None
            if source is not None and source.is_file():
                # The worktree goes away: its JUnit XML is kept in the run folder (and read again from there).
                try:
                    junit.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, junit)
                except OSError:
                    junit = source
            results[c["where"]] = acceptance.read_junit(junit)
    finally:
        problems = locks.remove_worktree(run_root, tree) if tree is not None else []
    if entry in queue:
        queue.remove(entry)
    verdict = acceptance.judge_unlock(
        run, unlock, results, locks.locked_cases(run), acceptance.ends_before_unlock(run),
        acceptance.unlock_texts(run_root, run, unlock),
    ) if unlock else {"passed": False, "reasons": ["鍵を外す件が修正の段に無い"], "lock_commit": {}, "work_tree": {}}
    file = Path(run_root) / str(unlock.get("file") or "")
    present = bool(unlock.get("file")) and file.is_file()
    # The work tree run read the file in place: a write to it after the check was made (seen in its stat, also when
    # it put the same bytes back) means the verdict may not be about the bytes that would be locked again.
    stat_now = _file_stat(file) if present else None
    now = hashlib.sha256(file.read_bytes()).hexdigest() if present else None
    moved = bool(info.get("stat")) and stat_now != list(info["stat"])
    # A file changed after its check is not the content that was checked: that alone is the reason it is not locked.
    if info.get("sha256") and (now != info["sha256"] or moved):
        verdict = {**verdict, "passed": False, "reasons": [f"{unlock.get('file')} が確かめた後に変わった（確かめた中身でないので鍵をかけ直さない）"]}
    if problems:
        run.setdefault("unlock_cleanup_problems", []).extend(problems)
    if not verdict["passed"]:
        _settle_unconfirmed_unlock(run_root, run, entry, item, verdict["reasons"])
        return verdict
    record = {
        "item": item.get("id"),
        "kind": item.get("kind") or "review",
        "requirement": unlock.get("requirement"),
        "file": unlock.get("file"),
        "cases": list(unlock.get("cases") or []),
        "fixed": list(unlock.get("fixed") or []),
        "added": list(unlock.get("added") or []),
        "fix": unlock.get("fix"),
        "reason": item.get("reason") or "",
        "check": pending.get("launch_id"),
        "verified": {where: dict(verdict[where]) for where in acceptance.UNLOCK_PLACES},
    }
    # The content the check judged is what is locked again (relock reads the file once and compares its sha256).
    checked = {str(unlock.get("file")): str(info["sha256"])} if info.get("sha256") else None
    locks.relock(run_root, run, [str(unlock.get("file"))], record, added=dict(unlock.get("assign") or {}), checked=checked)
    acceptance.add_unlocked_cases(run, unlock, str(item.get("id") or ""))
    if unlock.get("fix") == "implementation":
        run.setdefault("fix_groups", []).append([_after_unlock_item(run, item)])
    return verdict


def _settle_unconfirmed_unlock(
    run_root: Path, run: dict[str, Any], entry: dict[str, Any], item: dict[str, Any], reasons: list[str]
) -> None:
    """An unlock whose lines could not be confirmed: its file goes back to the lock commit's content, and it is left
    over (the lock does not move)."""
    queue = run.get("unlock_checks") or []
    if entry in queue:
        queue.remove(entry)
    unlock = item.get("unlock") or {}
    file = str(unlock.get("file") or "")
    restored = locks.restore(run_root, run, [file]) if file and run.get("lock") else []
    group = entry.get("group")
    state.add_leftover(
        run,
        "unlock_failed",
        f"{unlock_text(unlock)} を確かめられず、鍵をかけ直さなかった（{'、'.join(reasons)}）",
        output="\n".join(reasons),
        items=[str(item["id"])] if item.get("id") else [],
        fix_group=f"FIX-{group + 1}" if isinstance(group, int) else "FIX",
        requirement=unlock.get("requirement"),
        cases=list(unlock.get("cases") or []),
        fix=unlock.get("fix"),
        restored=restored,
    )


def _after_unlock_item(run: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """The fix group item that makes the implementation pass an unlock's new lines, once they are locked again.

    It works on the item's own files that are not locked, or else on the targets of the PBIs the unlock's cases are
    assigned to.
    """
    unlock = item["unlock"]
    locked = set((run.get("lock") or {}).get("files") or [])
    base = {k: v for k, v in item.items() if k != "unlock"}
    files = [f for f in _group_files([base]) if f not in locked]
    if not files:
        rid = unlock.get("requirement")
        sc = next((s for s in acceptance.scenarios(run) if s["id"] == rid), {})
        cases = set(unlock.get("cases") or [])
        pbis = [c.get("pbi") for c in sc.get("cases") or [] if isinstance(c, dict) and c.get("id") in cases]
        pbis += list((unlock.get("assign") or {}).values())
        for pid in dict.fromkeys(p for p in pbis if p):
            pbi = state.get_pbi(run, str(pid)) or {}
            files += [str(t) for t in pbi.get("targets") or [] if str(t) not in locked and str(t) not in files]
    affects = base.get("affects") if isinstance(base.get("affects"), dict) else {}
    return {
        **base,
        "file": None,
        "files": files,
        "affects": {"pbis": list(affects.get("pbis") or []), "files": files},
        "after_unlock": {
            "cases": list(unlock.get("cases") or []),
            "requirement": unlock.get("requirement"),
            "acceptance_files": [unlock.get("file")],
            "acceptance_command": next(iter(run.get("acceptance_commands") or []), ""),
            "commit": ((run.get("unlocks") or [{}])[-1]).get("commit"),
        },
    }


def final_check_text(run: dict[str, Any]) -> str:
    """How the final check went, for the report."""
    final = run.get("final_check") or {}
    # The survivors the final check's mutation run found are not what the fix stage failed to fix.
    left = len([lo for lo in run.get("leftovers") or [] if lo.get("kind") != "mutation_survivor"])
    if final.get("result") == "passed":
        # Left over by the fix stage (a fix worker's open item, an unlock not confirmed); the labels tell which.
        return "通った" + (f"（修正の段で直らなかった {left} 件を残りにした）" if left else "")
    if final.get("result") == "failed":
        return f"落ちた（{left} 件を残りにした。作り直していない）"
    if final.get("result") == "skipped":
        return "流すコマンドが無いため流していない"
    return "流していない（修正の段が無かった）"


def leftover_lines(run: dict[str, Any]) -> list[str]:
    """The report's lines for what the final check left over."""
    leftovers = run.get("leftovers") or []
    if not leftovers:
        return []
    labels = {
        "check_failure": "検査の失敗",
        "e2e_failure": "E2E の失敗",
        "fix_open": "修正の作業者が直せなかった",
        "unlock_failed": "鍵を外す修正を確かめられなかった",
        "mutation_survivor": "Mutation の生き残り",
    }
    lines = ["", "## 残り（最後の検査の後、直していないもの）", ""]
    for lo in leftovers:
        source = f"（元の件: {'、'.join(lo.get('items') or [])}）" if lo.get("items") else ""
        lines.append(f"- {lo['id']} {labels.get(lo['kind'], lo['kind'])}: {lo.get('what', '')}{source}")
    return lines


def _skip_empty_triage(run: dict[str, Any]) -> None:
    """With nothing on the retrospective list, no planner sorts it: the carry-overs alone go to the fix approval,
    and with no carry-over and nothing left out either, the user is not asked and the run goes to the report."""
    listed = run.get("retro") or {}
    if listed.get("count"):
        return
    run["fix_list"] = state.carry_over_fix_items(run)
    run["triage_ask_items"] = []
    flow.apply_event(run, "triaged")
    if not listed.get("dropped") and not run["fix_list"]:
        flow.apply_event(run, "nothing_to_fix")


def e2e_text(run: dict[str, Any]) -> str:
    """How E2E went, for the report."""
    if run.get("e2e_skipped"):
        return "E2E のコマンドが無いため流していない"
    e2e = run.get("e2e") or {}
    if e2e.get("result") == "passed":
        return "通った"
    if e2e.get("result") == "failed":
        count = len(e2e.get("failed") or []) or 1
        return f"落ちた（{count} 件を振り返りの一覧に入れた。修正の段には戻していない）"
    return "流していない（E2E の前に run が終わった）"


def worker_checks(run: dict[str, Any], commands: list[str]) -> list[str]:
    """The commands a worker runs itself: the given ones without the plan's checks.

    The plan's checks are repository-wide (the whole test suite, the type check and the like); the run
    runs them once after the wave or the fix stage, so a worker does not run them again after every fix.
    """
    repository = set(run.get("plan_checks") or [])
    return [cmd for cmd in commands if cmd not in repository]


def _group_files(items: list[dict[str, Any]]) -> list[str]:
    files: list[str] = []
    for item in items:
        if plan.is_unlock(item):
            # An unlock opens its acceptance test file and nothing else.
            paths = [item["unlock"].get("file")]
        else:
            affects = item.get("affects") if isinstance(item.get("affects"), dict) else {}
            paths = [item.get("file"), *(item.get("files") or []), *(affects.get("files") or [])]
        for path in paths:
            if isinstance(path, str) and path.strip() and path not in files:
                files.append(path)
    return files


def unlock_item(run: dict[str, Any], fix_group: int | None) -> dict[str, Any] | None:
    """The item with an unlock that a fix group is made of (plan.fix_groups gives it a group of its own), or None."""
    groups = run.get("fix_groups") or []
    if fix_group is None or not 0 <= fix_group < len(groups):
        return None
    return next((item for item in groups[fix_group] if plan.is_unlock(item)), None)


def opened_files(run: dict[str, Any], fix_group: int | None) -> list[str]:
    """The locked files an unlock opens to the launch of its fix group in the fix stage: its acceptance test file.

    G1 lets that launch change them (locks.without); every other locked file and the lock list stay guarded, and no
    other launch has anything opened.
    """
    item = unlock_item(run, fix_group) if run.get("state") == "fixing" else None
    kept = run.get("lock") or {}
    if item is None or not kept:
        return []
    file = str(item["unlock"].get("file") or "")
    listed = kept.get("list") or locks.LIST_PATH
    return [file] if file and file != listed and file in (kept.get("files") or []) else []


def unlock_text(unlock: dict[str, Any]) -> str:
    """An unlock in one phrase, for the fix approval page: the requirement, its cases and the decision."""
    fix = plan.UNLOCK_FIX_LABELS.get(str(unlock.get("fix")), str(unlock.get("fix") or ""))
    cases = "、".join(str(c) for c in unlock.get("cases") or []) or "（ケース不明）"
    added = [str(c) for c in unlock.get("added") or []]
    more = f"。足す行: {'、'.join(added)}" if added else ""
    return f"鍵を外す: 要件 {unlock.get('requirement') or '（不明）'} の {cases}（{fix}）{more}"


def outside_edit_rule(
    run: dict[str, Any], role: str, pbi_id: str | None, fix_group: int | None = None
) -> dict[str, Any] | None:
    """What a worker may change outside its paths: existing files, except its do_not_touch (G1).

    A fix PBI may not change test files at all, so it cannot pass its checks by rewriting their expectations. The
    fix worker of an unlock may change nothing outside the acceptance test file the unlock opens: its lines are then
    checked against the implementation as the build left it.
    """
    if role != "worker" or opened_files(run, fix_group):
        return None
    pbi = state.get_pbi(run, pbi_id) if pbi_id else None
    if pbi is None:
        return {"blocked": [], "no_tests": False}
    return {"blocked": list(pbi.get("do_not_touch") or []), "no_tests": pbi.get("kind") == "fix"}


def allowed_paths_for(
    run: dict[str, Any], role: str, pbi_id: str | None, fix_group: int | None = None
) -> list[str] | None:
    if pbi_id:
        pbi = state.get_pbi(run, pbi_id)
        if pbi:
            files = pbi.get("allowed_paths") or pbi.get("targets") or pbi.get("files")
            if files:
                return list(files) + ["docs/pbi/"]
        return None
    if run.get("state") == "fixing" and run.get("fix_groups"):
        groups = run["fix_groups"]
        if fix_group is None:
            left = state.fix_groups_left(run)
            fix_group = left[0] if left else None
        if fix_group is not None and 0 <= fix_group < len(groups):
            group_files = _group_files(groups[fix_group])
            if group_files:
                return group_files + ["docs/pbi/"]
        return None
    if role in ("surveyor", "interviewer", "reviewer", "planner"):
        return ["docs/pbi/"]
    return None


def _git_diff_stat(run_root: Path, base_ref: str) -> str | None:
    check = subprocess.run(
        ["git", "-C", str(run_root), "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode != 0:
        return None
    res = subprocess.run(
        ["git", "-C", str(run_root), "diff", "--stat", base_ref],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    stat = res.stdout.strip()
    return stat or None


def _write_question(run_root: Path, kind: str, body: str) -> Path:
    q_path = state.run_dir(run_root) / "questions" / f"{kind}.txt"
    q_path.parent.mkdir(parents=True, exist_ok=True)
    q_path.write_text(body + "\n", encoding="utf-8")
    return q_path


def _pbi_label(pbi: dict[str, Any]) -> str:
    return f"{pbi['id']}（{pbi.get('title') or pbi['id']}）"


CARRY_STATUS_LABELS = {
    "open": "残っている",
    "fixed_by_pbi": "修正の PBI で直った",
    "fixed": "修正の段で直った",
    "dropped": "直す一覧から外した",
    "replanned": "計画の組み直しに含めた",
    "unresolved": "未解決（修正の PBI が 2 回落ち、聞かずに保留にした）",
}


def _unfinished_lines(run: dict[str, Any]) -> list[str]:
    """Report lines for PBIs that did not pass, the dependencies PBIs went on without, and the carry-overs."""
    lines: list[str] = []
    unfinished = state.unfinished_pbis(run)
    if unfinished:
        lines += ["", "## 終わっていない PBI", ""]
        for pbi in unfinished:
            status = pbi.get("status", "pending")
            text = f"- {_pbi_label(pbi)}: {state.STATUS_LABELS.get(status, status)}"
            waiting = state.unmet_deps(run, pbi)
            if status == "pending" and waiting:
                text += f"（{'、'.join(waiting)} を待っていて始まっていない）"
            elif status == "held" and pbi.get("held_reason") == state.UNRESOLVED_HOLD:
                co = pbi.get("held_carry_over")
                text += f"（{state.HELD_REASON_LABELS[state.UNRESOLVED_HOLD]}{f'、持ち越し {co}' if co else ''}）"
            elif status == "held" and pbi.get("held_reason") in state.HELD_REASON_LABELS:
                text += f"（{state.HELD_REASON_LABELS[pbi['held_reason']]}）"
            lines.append(text)
    went_on = sorted({dep for p in run.get("pbis", []) for dep in p.get("waived_deps") or []})
    if went_on:
        lines += ["", "## 依存を免除して先へ進めた PBI", ""]
        for dep in went_on:
            users = [p["id"] for p in run.get("pbis", []) if dep in (p.get("waived_deps") or [])]
            lines.append(f"- {dep} を待たずに: {'、'.join(users)}")
    restored = run.get("eol_restored") or []
    if restored:
        lines += ["", "## 改行を LF に戻したファイル", "", *[f"- {path}" for path in restored]]
    carry_overs = run.get("carry_overs") or []
    if carry_overs:
        lines += ["", "## 持ち越し", ""]
        for co in carry_overs:
            commands = "、".join(co.get("commands") or []) or "（コマンド不明）"
            label = CARRY_STATUS_LABELS.get(co.get("status", "open"), co.get("status", ""))
            lines.append(f"- {co['id']}（{'、'.join(co.get('pbis') or [])}）: {commands} — {label}")
    passed_notes = [(p, n) for p in run.get("pbis", []) if p.get("status") == "passed" for n in p.get("worker_carry_over") or []]
    if passed_notes:
        lines += ["", "## 作業者が直せなかったと返したが、wave の検査は通ったもの", ""]
        lines += [f"- {p['id']}: {n.get('command', '')} — {n.get('why') or '（理由の記載なし）'}" for p, n in passed_notes]
    edits = run.get("outside_edits") or []
    if edits:
        lines += ["", "## 対象の外で変えたファイル", ""]
        lines += [f"- {e['by']}: {e['file']} — {e['why'] or '（理由の記載なし）'}" for e in edits]
    lines += acceptance.unresolved_lines(run)
    lines += _worker_note_lines(run)
    batches = run.get("batches") or []
    if batches:
        lines += ["", "## 一斉起動（同時に動いた起動）", ""]
        lines += [f"- {b['id']}: {'、'.join(b['members'])}" for b in batches]
    return lines


def lock_ticket_fields(run: dict[str, Any], pbi: dict[str, Any]) -> dict[str, Any]:
    """What the ticket of an implementation PBI carries once the acceptance tests are locked.

    Every build, e2e or fix PBI gets the locked files (the worker must not change them). A build or e2e PBI also gets
    the ids of the cases assigned to it and the files marked as unit tests it may write; a fix PBI gets the cases of
    the PBIs its carry-over holds, when there are any (the wave check judges it on them). Nothing before the lock.
    """
    kept = run.get("lock")
    kind = pbi.get("kind") or plan.DEFAULT_KIND
    if not run.get("acceptance_first") or not kept or kind in acceptance.STAGE_KINDS:
        return {}
    fields: dict[str, Any] = {"locked_files": list(kept.get("files") or [])}
    if kind in ("build", "e2e", "fix"):
        # A fix PBI is judged on the cases of the PBIs its carry-over holds.
        owners = {pbi["id"]}
        if kind == "fix":
            co = state.carry_over_of(run, pbi.get("carry_over") or "") or {}
            owners = set(co.get("pbis") or [])
        locked = set(locks.locked_requirements(run))
        cases = [
            str(case["id"])
            for sc in acceptance.scenarios(run)
            if sc["id"] in locked
            for case in sc.get("cases") or []
            if isinstance(case, dict) and case.get("id") and case.get("pbi") in owners
        ]
        if kind != "fix" or cases:
            fields["cases"] = cases
    if kind in ("build", "e2e"):
        fields["unit_tests"] = list(pbi.get("unit_tests") or [])
    return fields


def unlock_ticket_fields(run: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """What the ticket of an unlock's fix group carries: the worker fixes the lines of the unlock's cases (and adds the
    new ones) in their acceptance test file, the way an acceptance PBI writes tests, from the approved scenario and the
    decision. That file is opened to this launch alone, so it is not among the ticket's locked files."""
    unlock = item["unlock"]
    opened = [str(unlock["file"])] if unlock.get("file") else []
    sc = next((s for s in acceptance.scenarios(run) if s["id"] == unlock.get("requirement")), None)
    kept = run.get("lock") or {}
    return {
        "kind": "unlock",
        "unlock": {
            "cases": list(unlock.get("cases") or []),
            "fixed": list(unlock.get("fixed") or []),
            "added": list(unlock.get("added") or []),
            "fix": unlock.get("fix"),
            "requirement": unlock.get("requirement"),
            "acceptance_files": opened,
            "acceptance_command": next(iter(run.get("acceptance_commands") or []), ""),
            "reason": str(item.get("reason") or ""),
            "scenario": acceptance._ticket_scenario(sc) if sc else None,
        },
        "interfaces": [dict(i) for i in run.get("interfaces") or [] if isinstance(i, dict)],
        "locked_files": [f for f in kept.get("files") or [] if f not in opened],
    }


def _worker_note_lines(run: dict[str, Any]) -> list[str]:
    """The report's lines for the objections and stops workers returned, per PBI."""
    lines: list[str] = []
    objections = [(p["id"], o) for p in run.get("pbis", []) for o in p.get("objections") or []]
    if objections:
        lines += ["", "## 作業者の異議", ""]
        for pid, o in objections:
            lines.append(
                f"- {pid} {o.get('case', '')}（{'Green' if o.get('state') == 'green' else '赤のまま'}）: "
                f"{o.get('what', '')} — {o.get('why', '')} / 仮の解釈: {o.get('interpretation', '')}"
            )
    stops = [(p["id"], p["stop"]) for p in run.get("pbis", []) if p.get("stop")]
    if stops:
        lines += ["", "## 作業者の stop", ""]
        for pid, s in stops:
            label = state.STOP_EXCEPTION_LABELS.get(s.get("exception"), "")
            lines.append(f"- {pid}: 例外 {s.get('exception')}（{label}） — {s.get('reason', '')}")
    returns = run.get("plan_returns") or []
    if returns:
        lines += ["", "## 途中の戻り", ""]
        for item in returns:
            decision = state.PLAN_RETURN_DECISIONS.get(item.get("decision"), str(item.get("decision") or ""))
            stopped = "; ".join(
                f"{s.get('pbi')} 例外 {s.get('exception')}（{s.get('label', '')}） — {s.get('reason', '')}"
                for s in item.get("stops") or []
            )
            lines.append(f"- {item.get('id')}（{decision}）: {stopped or '（stop の記録なし）'}")
    return lines


def _report_status(run: dict[str, Any]) -> str:
    """The report's state: unfinished while a PBI did not pass or anything is left over."""
    unfinished = state.unfinished_pbis(run)
    left = len(run.get("leftovers") or [])
    if unfinished and left:
        return f"未完了（終わっていない PBI が {len(unfinished)} 件、残りが {left} 件ある）"
    if unfinished:
        return f"未完了（終わっていない PBI が {len(unfinished)} 件ある）"
    if left:
        return f"未完了（残りが {left} 件ある）"
    return run["state"]


def skipped_check_text(run: dict[str, Any]) -> str:
    """The machine checks the run skipped, for the report."""
    skipped: list[str] = []
    if run.get("acceptance_first"):
        languages = acceptance.skipped_step_languages(run)
        if languages:
            skipped.append(f"ステップ定義の機械の検査（{'、'.join(languages)}）")
    if run.get("e2e_skipped"):
        skipped.append("E2E（コマンドが無い）")
    label = mutation.skipped_check_label(run)
    if label:
        skipped.append(label)
    if (run.get("final_check") or {}).get("result") == "skipped":
        skipped.append("最後の検査（流すコマンドが無い）")
    return "、".join(skipped) or "なし"


def _write_report(run_root: Path, run: dict[str, Any]) -> Path:
    """Write REPORT.md. The run's leftovers go to the backlog first (once), and the first line says how many there are."""
    report_path = state.run_dir(run_root) / "REPORT.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    summary_md, _ = record.report(state.record_path(run_root))
    backlog.add_leftovers(run_root, run)
    note = backlog.headline(run)
    returns = run.get("plan_returns") or []
    header = [
        f"# Atelier v8 報告 ({run['run_id']})" + (f" — {note}" if note else ""),
        "",
        f"- 状態: {_report_status(run)}",
        f"- PBI 数: {len(run.get('pbis', []))}",
        f"- 持ち越し: {len(run.get('carry_overs') or [])} 件（残り {len(state.open_carry_overs(run))} 件）",
        f"- 見直し回数: {run['counters']['review_count']}",
    ]
    omm = run.get("omm") or {}
    if omm.get("source") == "none" and omm.get("reason") == "tools":
        header.append("- OMM: 道具（node・omm・omm-pr-scan v1.2）が無いため、OMM なしで調べた")
    elif omm.get("source") == "none" and omm.get("reason") == "committed-failed":
        header.append("- OMM: コミット済みの OMM の写しを用意できなかったため、OMM なしで調べた")
    elif omm.get("source") == "committed":
        short = str(omm.get("commit") or "")[:7]
        count = omm.get("count") or 0
        if count:
            header.append(f"- OMM: committed ({short} から {count} ファイル変更)")
        else:
            header.append("- OMM: committed (HEAD に追いついている)")
    elif omm.get("source"):
        header.append(f"- OMM: {omm['source']}")
    header.append(f"- E2E: {e2e_text(run)}")
    # Nothing for a run that did not come to the mutation stage (no run["mutation"]).
    header += mutation.report_line(run)
    header.append(f"- 最後の検査: {final_check_text(run)}")
    header += mutation.final_lines(run)
    header.append(f"- 途中の戻り: {max(len(returns), int(run['counters'].get('plan_returns') or 0))} 回")
    header.append(f"- 飛ばした機械の検査: {skipped_check_text(run)}")
    header += backlog.report_lines(run)
    if run.get("acceptance_first") is not None:
        header.append(f"- 部品「受け入れを先に置く」: {pages.acceptance_toggle_text(run.get('acceptance_first'), run.get('acceptance_reason'))}")
    header += acceptance.report_lines(run)
    header += hidden_report_lines(run_root, run)
    header += _unfinished_lines(run)
    header += leftover_lines(run)
    header += acceptance.unlock_record_lines(run)
    header.append("")
    report_path.write_text("\n".join(header) + summary_md, encoding="utf-8")
    return report_path


def _git_branch(root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    branch = proc.stdout.strip()
    return branch if proc.returncode == 0 and branch and branch != "HEAD" else None


def _write_handoff(run_root: Path, run: dict[str, Any], report_path: Path) -> Path:
    """Write the short text a fresh conversation needs to take the finished run to a pull request."""
    root = run_root.resolve()
    base = run.get("base_commit")
    lines = [
        f"# 引き継ぎ: Atelier の run {run['run_id']} のあと",
        "",
        "次の段は仕上げと PR。この文だけで新しい会話を始められる。",
        "",
        f"- 作業の場所: {root}",
        f"- ブランチ: {_git_branch(root) or '（git のブランチなし）'}",
        f"- 始めたときのコミット: {base or '（なし）'}",
        f"- 目的: {run['goal_file']}",
        f"- 仕様: {run.get('spec_file') or '（なし）'}",
        f"- 報告: {report_path.resolve()}",
        f"- run の状態: {state.state_path(run_root).resolve()}",
    ]
    unfinished = [p["id"] for p in state.unfinished_pbis(run)]
    if unfinished:
        lines.append(f"- 終わっていない PBI: {'、'.join(unfinished)}（報告の「終わっていない PBI」に理由がある）")
    left = run.get("leftovers") or []
    if left:
        kept = run.get("backlog") or {}
        where = f"backlog（{kept['path']}）に入れた" if kept.get("git") and not kept.get("error") else "backlog に入れていない"
        lines.append(f"- 残り: {len(left)} 件（{where}。報告の「残り」に中身がある）")
    lines += [
        "",
        "次にやること:",
        "1. 報告を読み、終わっていない PBI・残った指摘・E2E の結果を確かめる。",
        f"2. 差分を見る（`git diff {base}`）。" if base else "2. 差分を見る（`git diff`）。",
        "3. 手直しが要れば直し、リポジトリの PR の手順（PR のスキルがあればそれ）で PR を作る。",
        "",
    ]
    handoff_path = state.run_dir(run_root) / "HANDOFF.md"
    handoff_path.write_text("\n".join(lines), encoding="utf-8")
    return handoff_path


def _budget_would_exceed(run: dict[str, Any], prompt_text: str | list[str]) -> bool:
    """Whether the next action's launches would go past the budget; one approval covers the whole next action."""
    if run.pop("budget_approved_next", False):
        return False
    limits = run.get("limits") or active_template(run).get("limits", {})
    budget_tokens = limits.get("budget_tokens")
    budget_usd = limits.get("budget_usd")
    if budget_tokens is None and budget_usd is None:
        return False
    usage = run.get("usage") or {}
    recorded_tokens = usage.get("tokens", 0)
    recorded_cost = usage.get("cost_usd", 0.0)
    texts = [prompt_text] if isinstance(prompt_text, str) else list(prompt_text)
    est_tokens = sum(max(500, len(text) // 4 + 500) for text in texts)
    est_cost = round(est_tokens * 0.00001, 6)
    if budget_tokens is not None and (recorded_tokens + est_tokens) > budget_tokens:
        return True
    if budget_usd is not None and (recorded_cost + est_cost) > budget_usd:
        return True
    return False


def _step_for_launch(run: dict[str, Any], tmpl: dict[str, Any], role: str, pbi_id: str | None) -> dict[str, Any]:
    s = run["state"]
    if s in ("building", "building_acceptance") and pbi_id:
        pbi = state.get_pbi(run, pbi_id)
        assert pbi is not None
        if not pbi.get("route"):
            choice = template.choose_route(tmpl, pbi)
            pbi["route"] = choice["route"]
            pbi["route_rule"] = choice["rule"]
            pbi["route_inputs"] = choice["inputs"]
            pbi["route_template"] = choice["template"]
            pbi["route_index"] = 0
        idx = pbi.get("route_index", 0)
        if idx >= len(pbi["route"]):
            raise state.StateError(f"route exhausted for {pbi_id}")
        step = dict(pbi["route"][idx])
        pbi["last_step"] = step
        return step
    if s == "fixing":
        if "worker_fix" in tmpl.get("roles", {}):
            step = template.role_for(tmpl, "worker_fix")
        else:
            choice = template.choose_route(tmpl, {"level": "L2", "level_reason": "直す一覧の修正"})
            step = dict(choice["route"][0])
        run["last_fix_model"] = step.get("model", "")
        return step
    return template.role_for(tmpl, role)


def _append_guard_check(
    run_root: Path,
    run: dict[str, Any],
    *,
    pbi_id: str | None,
    rules: list[str],
    model: str,
    level: str,
) -> None:
    event = {
        "type": "check",
        "pbi": pbi_id,
        "rules": list(rules),
        "stage": "guard",
        "model": model,
        "level": level,
        "result": "fail" if rules else "pass",
        "read_launch_ids": [],
        "first_pass": False,
    }
    line = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if not guards.scan_secrets(line):
        record.append(state.record_path(run_root), event)


def _strip_worker_rule_line(text: str, rule_id: str) -> str:
    pattern = re.compile(rf"^\s*-\s*`?\[{re.escape(rule_id)}\]`?.*(?:\r?\n)?", re.MULTILINE)
    return pattern.sub("", text)


def _load_facts_map(facts_path: Path) -> dict[str, str]:
    if not facts_path.is_file():
        return {}
    try:
        data = json.loads(facts_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return {}
    mapping: dict[str, str] = {}
    for field in survey.FIELDS:
        for item in data.get(field) or []:
            if isinstance(item, dict) and item.get("id"):
                mapping[item["id"]] = f"{item.get('text', '')} ({item.get('source', '')})"
    return mapping


def _compose_prompt_parts(
    run_root: Path,
    run: dict[str, Any],
    tmpl: dict[str, Any],
    role: str,
    pbi_id: str | None,
    result_path: Path,
    stage_dir: Path,
    *,
    fix_group: int | None = None,
    alongside: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, int], list[Path]]:
    """Build staged prompt text, filtered token read map, and referenced files.

    alongside lists the other launches of the same launch batch and the files they change, for the worker's ticket.
    """
    s = run["state"]
    facts_path = facts_file_path(run_root, run)
    spec_path = Path(run.get("spec_file") or run["goal_file"])
    referenced: list[Path] = []
    rule_docs = rule_docs_for(run_root, run, tmpl) if s != "surveying" else []
    rule_docs_text = "\n".join(rule_docs)

    if s == "surveying":
        omm = run.get("omm") or survey.omm_context(run_root, run.get("omm_cache_dir"))
        survey_path = survey.survey_prompt(run_root, run["goal_file"], run.get("spec_file"), omm)
        prompt_text = survey_path.read_text(encoding="utf-8")
        surveyor_md = (_PROMPTS_DIR / "surveyor.md").read_text(encoding="utf-8")
        parts_by_id = {
            "role.surveyor": surveyor_md,
            "section.survey_context": prompt_text[len(surveyor_md):] if prompt_text.startswith(surveyor_md) else prompt_text,
        }
        if Path(run["goal_file"]).is_file():
            referenced.append(Path(run["goal_file"]))
        if run.get("spec_file") and Path(run["spec_file"]).is_file():
            referenced.append(Path(run["spec_file"]))
        kept = record.filter_parts(tmpl, parts_by_id)
        return prompt_text, record.measure_read(kept), referenced

    if s == "interviewing":
        before_tree = interview.load_tree(run_root)
        run["pending_tree_snapshot"] = before_tree
        round_num = run["counters"]["round"] + 1
        staged_facts: Path | None = None
        if not template.should_read(tmpl, "section.facts"):
            staged_facts = stage_dir / "empty_facts.json"
            staged_facts.write_text("{}", encoding="utf-8")
        staged_prompt = stage_dir / "interview.md"
        interview.interviewer_prompt(
            run_root,
            round_num,
            facts_path=staged_facts or facts_path,
            result_path=result_path,
            out_path=staged_prompt,
        )
        prompt_text = staged_prompt.read_text(encoding="utf-8")
        interviewer_md = (_PROMPTS_DIR / "interviewer.md").read_text(encoding="utf-8")
        facts_text = facts_path.read_text(encoding="utf-8-sig") if (facts_path.is_file() and staged_facts is None) else ""
        tree_text = json.dumps(before_tree, ensure_ascii=False, indent=2)
        parts_by_id = {
            "role.interviewer": interviewer_md,
            "section.facts": facts_text,
            "section.tree": tree_text,
        }
        if staged_facts is None and facts_path.is_file():
            referenced.append(facts_path)
        kept = record.filter_parts(tmpl, parts_by_id)
        return prompt_text, record.measure_read(kept), referenced

    if s in ("planning", "triaging", "reviewing_acceptance"):
        staged_prompt = stage_dir / f"planner-{s}.md"
        mode = {"planning": run.get("planner_mode", "plan"), "triaging": "triage"}.get(s, "acceptance_review")
        plan_file = state.run_dir(run_root) / "plan.json"
        # Triage reads the retrospective list, which is kept outside the work tree.
        retro_path = retro.ensure(run_root, run) if mode == "triage" else None
        # A new plan gets the backlog entries no run took as PBI candidates; a revision gets the same candidates.
        candidates: list[dict[str, Any]] = []
        if mode == "plan":
            candidates = backlog.candidates(run_root, run)
        elif mode == "revise":
            candidates = backlog.kept_candidates(run_root, run)
        no_backlog = None if (run.get("backlog") or {}).get("git", True) else "the work root is not a git repository, so there is no backlog"
        # A plan or a revision is told where to write the hidden case types (outside the work tree), or that they are off.
        hidden_types = {"hidden_types": hidden_types_file(run_root, run)} if mode in ("plan", "revise") else {}
        plan.planner_prompt(
            run_root,
            mode,
            spec_path=spec_path,
            facts_path=facts_path,
            result_path=result_path,
            plan_path=plan_file if mode == "revise" and plan_file.is_file() else None,
            request_text=run.get("plan_revision_request", "") if mode == "revise" else None,
            retro_path=retro_path,
            levels=template.load_levels() if mode in ("plan", "revise") else None,
            out_path=staged_prompt,
            rule_docs=rule_docs,
            passed_pbis=[p["id"] for p in run.get("pbis", []) if p.get("status") == "passed"],
            acceptance_first=bool(run.get("acceptance_first")),
            scenarios=acceptance.review_scenarios(run) if mode == "acceptance_review" else None,
            interfaces=[dict(i) for i in run.get("interfaces") or []] if mode == "acceptance_review" else None,
            acceptance_files=acceptance.review_files(run) if mode == "acceptance_review" else None,
            backlog=candidates,
            backlog_note=no_backlog,
            **hidden_types,
        )
        prompt_text = staged_prompt.read_text(encoding="utf-8")
        planner_md = (_PROMPTS_DIR / "planner.md").read_text(encoding="utf-8")
        parts_by_id = {
            "role.planner": planner_md,
            "section.spec": spec_path.read_text(encoding="utf-8-sig") if spec_path.is_file() else "",
            "section.facts": facts_path.read_text(encoding="utf-8-sig") if facts_path.is_file() else "",
            "section.rule_docs": rule_docs_text,
        }
        if mode == "revise":
            parts_by_id["section.request"] = run.get("plan_revision_request", "")
            if plan_file.is_file():
                parts_by_id["section.plan"] = plan_file.read_text(encoding="utf-8-sig")
                referenced.append(plan_file)
        if candidates:
            parts_by_id["section.backlog"] = json.dumps(candidates, ensure_ascii=False)
        if retro_path is not None and retro_path.is_file():
            parts_by_id["section.findings"] = retro_path.read_text(encoding="utf-8-sig")
            referenced.append(retro_path)
        for p in (spec_path, facts_path):
            if p.is_file():
                referenced.append(p)
        if mode == "acceptance_review":
            # The planner reads these test files, so the G4 scan before an external send covers them too.
            for entry in acceptance.review_files(run):
                test_file = Path(run_root) / str(entry["file"])
                if test_file.is_file():
                    referenced.append(test_file)
        kept = record.filter_parts(tmpl, parts_by_id)
        return prompt_text, record.measure_read(kept), referenced

    if s in ("building", "building_acceptance", "fixing"):
        staged_prompt = stage_dir / f"worker-{s}.md"
        if s != "fixing":
            mode = "pbi"
            pbi = state.get_pbi(run, pbi_id or "") or {}
            ticket = {
                k: pbi[k]
                for k in (
                    "id",
                    "title",
                    "goal",
                    "level",
                    "level_reason",
                    "depends_on",
                    "targets",
                    "do_not_touch",
                    "checks",
                    "facts",
                    "acceptance",
                )
                if k in pbi
            }
            if "targets" not in ticket and pbi.get("files"):
                ticket["targets"] = list(pbi["files"])
            if pbi.get("data_needs"):
                ticket["data"] = [{"path": need["dest"], "why": need["why"]} for need in pbi["data_needs"]]
            if pbi.get("kind") == "fix":
                ticket["carry_over"] = state.carry_over_ticket(run, pbi)
            ticket["checks"] = worker_checks(run, pbi.get("checks") or [])
            ticket["repository_checks"] = list(run.get("plan_checks") or [])
            ticket.update(acceptance.ticket_fields(run, pbi))
            ticket.update(lock_ticket_fields(run, pbi))
            if alongside:
                ticket["running_alongside"] = alongside
        else:
            mode = "fix"
            # The final check runs the whole check once after every fix; the worker runs only what its fix touches.
            after_fix = check_commands(run, "fixcheck")
            groups = run.get("fix_groups") or []
            idx = fix_group if fix_group is not None else (state.fix_groups_left(run) or [-1])[0]
            if not groups or not 0 <= idx < len(groups):
                raise state.StateError("修正の段に、作業者に渡す直す組がありません。")
            group = groups[idx]
            ticket = {
                "id": f"FIX-{idx + 1}",
                "items": group,
                "files": _group_files(group),
                "checks": worker_checks(run, plan.related_commands(run.get("pbis", []), _group_files(group))),
                "repository_checks": after_fix,
            }
            if alongside:
                ticket["running_alongside"] = alongside
            if run.get("acceptance_first") and run.get("lock"):
                # The fix stage's worker must not change the locked files either (G1 puts them back).
                ticket["locked_files"] = list(run["lock"].get("files") or [])
                item = next((i for i in group if plan.is_unlock(i)), None)
                if item is not None:
                    ticket.update(unlock_ticket_fields(run, item))

        plan.worker_prompt(
            run_root,
            mode=mode,
            ticket=ticket,
            result_path=result_path,
            out_path=staged_prompt,
            rule_docs=rule_docs,
        )
        prompt_text = staged_prompt.read_text(encoding="utf-8")
        worker_md = (_PROMPTS_DIR / "worker.md").read_text(encoding="utf-8")
        g12_line = next((ln for ln in worker_md.splitlines() if "[G12]" in ln), "")
        g13_line = next((ln for ln in worker_md.splitlines() if "[G13]" in ln), "")
        base_worker_md = _strip_worker_rule_line(_strip_worker_rule_line(worker_md, "G12"), "G13")
        parts_by_id: dict[str, str] = {
            "role.worker": base_worker_md,
            "G12": g12_line,
            "G13": g13_line,
            "section.ticket": json.dumps(ticket, ensure_ascii=False, indent=2),
            "section.rule_docs": rule_docs_text,
        }
        if mode == "pbi":
            facts_map = _load_facts_map(facts_path)
            for fid in ticket.get("facts") or []:
                parts_by_id[str(fid)] = facts_map.get(str(fid), str(fid))

        kept = record.filter_parts(tmpl, parts_by_id)
        if "G12" not in kept:
            prompt_text = _strip_worker_rule_line(prompt_text, "G12")
        if "G13" not in kept:
            prompt_text = _strip_worker_rule_line(prompt_text, "G13")
        return prompt_text, record.measure_read(kept), referenced

    if s == "reviewing":
        staged_prompt = stage_dir / "review.md"
        base_ref = run.get("base_commit") or "HEAD"
        diff_stat = _git_diff_stat(run_root, base_ref)
        plan.reviewer_prompt(
            run_root,
            spec_path=spec_path,
            result_path=result_path,
            base_ref=base_ref,
            diff_stat=diff_stat,
            out_path=staged_prompt,
            rule_docs=rule_docs,
        )
        prompt_text = staged_prompt.read_text(encoding="utf-8")
        reviewer_md = (_PROMPTS_DIR / "reviewer.md").read_text(encoding="utf-8")
        parts_by_id = {
            "role.reviewer": reviewer_md,
            "section.spec": spec_path.read_text(encoding="utf-8-sig") if spec_path.is_file() else "",
            "section.diff_stat": diff_stat or "",
            "section.rule_docs": rule_docs_text,
        }
        if spec_path.is_file():
            referenced.append(spec_path)
        kept = record.filter_parts(tmpl, parts_by_id)
        return prompt_text, record.measure_read(kept), referenced

    target = f" for {pbi_id}" if pbi_id else ""
    prompt_text = f"# Role: {role}{target}\n\nFollow the instructions for {role}{target}.\n"
    parts_by_id = {f"role.{role}": prompt_text}
    kept = record.filter_parts(tmpl, parts_by_id)
    return prompt_text, record.measure_read(kept), referenced


def _forbidden_args_for_launch(
    run: dict[str, Any],
    role: str,
    step: dict[str, Any],
    spec: Any,
) -> list[str]:
    if not isinstance(spec, list):
        return []
    components = run.get("components") or {}
    blocked: list[str] = []
    for comp in (components.get(step.get("runner")), components.get(role), step):
        if isinstance(comp, dict) and "forbidden_args" in comp:
            for item in guards.forbidden_args(comp, list(spec)):
                if item not in blocked:
                    blocked.append(item)
    return blocked


def _make_launch(
    run_root: Path,
    run: dict[str, Any],
    role: str,
    *,
    step: dict[str, Any],
    prompt_path: Path,
    result_path: Path,
    pbi_id: str | None = None,
    launch_id: str,
    fix_group: int | None = None,
) -> dict[str, Any]:
    result_path.parent.mkdir(parents=True, exist_ok=True)
    spec = runners.launch_spec(role, step, prompt_path, result_path, run_root, agents_path=run.get("agents_path"))
    extra = {"fix_group": fix_group} if fix_group is not None else {}
    if step["runner"] == "agent":
        return {
            "action": "launch",
            **spec,
            "pbi": pbi_id,
            "launch_id": launch_id,
            **extra,
        }
    return {
        "action": "launch",
        "role": role,
        "runner": step["runner"],
        "model": step.get("model", ""),
        "effort": step.get("effort"),
        "prompt": str(prompt_path.resolve()),
        "result": str(result_path.resolve()),
        "command": list(spec),
        "pbi": pbi_id,
        "launch_id": launch_id,
        **extra,
    }


def _raise_prelaunch_guard(
    run_root: Path,
    run: dict[str, Any],
    *,
    rule: str,
    role: str,
    pbi_id: str | None,
    runner: str,
    model: str,
    level: str,
    violations: list[dict[str, str]],
) -> dict[str, Any]:
    _append_guard_check(run_root, run, pbi_id=pbi_id, rules=[rule], model=model, level=level)
    run["guard_issue"] = {
        "launch_id": None,
        "rule": rule,
        "role": role,
        "pbi": pbi_id,
        "runner": runner,
        "violations": violations,
        "detail": "; ".join(f"{v['rule']}: {v['detail']}" for v in violations),
    }
    flow.apply_event(run, "guard_violation")
    return ensure_pending_action(run_root, run)


def _make_check(run_root: Path, run: dict[str, Any], kind: str) -> dict[str, Any]:
    commands = check_commands(run, kind)
    if not commands:
        raise state.StateError(f"no check commands for {kind}: the plan and its PBIs name none")
    return _check_action(run_root, run, kind, commands)


def _check_action(run_root: Path, run: dict[str, Any], prefix: str, commands: list[str], **extra: Any) -> dict[str, Any]:
    """A check action running commands, unless the check component forbids one of their arguments (G11)."""
    comp = (run.get("components") or {}).get("check")
    if isinstance(comp, dict) and "forbidden_args" in comp:
        blocked = [arg for cmd in commands for arg in guards.forbidden_args(comp, cmd.split())]
        if blocked:
            return _raise_prelaunch_guard(
                run_root,
                run,
                rule="G11",
                role="check",
                pbi_id=None,
                runner="check",
                model="script",
                level="check",
                violations=[{"rule": "G11", "detail": f"forbidden args in check: {', '.join(blocked)}"}],
            )
    launch_id = state.next_launch_id(run, prefix)
    result_path = state.run_dir(run_root) / "results" / f"{launch_id}.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    return {
        "action": "check",
        "commands": commands,
        "result": str(result_path.resolve()),
        "launch_id": launch_id,
        **extra,
    }


def append_red_records(run_root: Path, run: dict[str, Any], verdicts: list[dict[str, Any]]) -> None:
    """Write the Red check's verdicts to the run record, each acceptance PBI with its reasons.

    Every event is scanned (G4) before any is written, so a refusal leaves none behind for a retry to write twice;
    the first-pass marks stay on the run only when all of them pass.
    """
    marks = list(run.get("first_pass_checked_pbis") or [])
    events = acceptance.record_events(run, verdicts)
    for event in events:
        line = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        hits = guards.scan_secrets(line)
        if hits:
            run["first_pass_checked_pbis"] = marks
            raise state.StateError(f"G4: secret detected in Red check record ({hits[0]['kind']})")
    for event in events:
        record.append(state.record_path(run_root), event)


def _make_red_check(run_root: Path, run: dict[str, Any]) -> dict[str, Any] | None:
    """The Red check: each requirement's acceptance test file run with the run's acceptance command.

    Each command writes JUnit XML under docs/pbi/results/<check id>/, which done reads. When no requirement can
    be run (none left, or none has a file), the verdicts are applied here and None is returned.
    """
    check_id = f"red-{run['counters']['launch_seq'] + 1:04d}"
    results_dir = f"{state.run_dir(Path('.')).as_posix()}/results/{check_id}"
    groups, unrun = acceptance.red_check_plan(run, results_dir)
    if not groups:
        append_red_records(run_root, run, unrun)
        flow.apply_event(run, acceptance.settle_red(run, unrun, None))
        return None
    (run_root / results_dir).mkdir(parents=True, exist_ok=True)
    for group in groups:
        stale = run_root / group["junit"]
        if stale.exists():
            stale.unlink()
    return _check_action(run_root, run, "red", [g["command"] for g in groups], stage="red", red=groups, red_unrun=unrun)


def locked_wave(run: dict[str, Any]) -> bool:
    """True when the wave check goes by the lock: the run puts acceptance first and its tests are locked."""
    return bool(run.get("acceptance_first")) and bool(run.get("lock"))


def wave_pbis(run: dict[str, Any]) -> list[dict[str, Any]]:
    """The PBIs a wave check judges: the built and failed ones."""
    return [p for p in run.get("pbis", []) if p.get("status") in ("built", "failed")]


LOCK_COPY_STOP = "鍵の仕組みの故障なので wave の検査を止めた（作業者への差し戻しにはしない）: "


def _settle_wave_lock(run_root: Path, run: dict[str, Any], pbis: list[dict[str, Any]], check_id: str) -> None:
    """The wave check's step (1): put the locked files and keys that differ from the lock back, and keep whose
    failure each difference is (the PBIs of the wave with its path in their targets) or leave it unresolved."""
    changes = locks.wave_changes(run_root, run)
    if not changes:
        return
    files = locks.restore(run_root, run, locks.violated(changes))
    keys, failed = locks.restore_keys(run_root, run, changes)
    entry: dict[str, Any] = {"check": check_id, "files": files}
    if keys:
        entry["keys"] = keys
    if failed:
        entry["keys_not_restored"] = failed
    sigs = locks.changed_signatures(changes)
    if sigs:
        entry["signatures"] = sigs
    run.setdefault("lock_restored", []).append(entry)
    owned, unowned = locks.change_owners(changes, pbis)
    kept = run.setdefault("wave_check", {}).setdefault("lock_failures", {})
    for pid, details in owned.items():
        kept.setdefault(pid, [])
        kept[pid] += [d for d in details if d not in kept[pid]]
    if unowned:
        acceptance.add_unresolved(
            run, acceptance.WAVE_LOCK_UNRESOLVED, "; ".join(unowned), check=check_id, changes=unowned, restored=[*files, *keys]
        )


def _make_wave_check(run_root: Path, run: dict[str, Any]) -> dict[str, Any]:
    """The check at the end of a wave.

    Without a lock it runs the wave's PBIs' checks and the plan's checks, as before. In a locked run it goes in order:
    (0) the copy of the lock list outside the work tree against its recorded sha256 (a difference stops the check and
    asks the user; no PBI is carried over), (1) the locked files, keys and signatures against the lock (put back, and
    laid on the PBI that has the path in its targets, or left unresolved), then (2) and (3) in one check: the locked
    cases with the acceptance command and JUnit XML, then the PBIs' checks and the plan's checks. Step (4), the hidden
    cases of the PBIs that passed them, is a second check made when this one is done (make_hidden_check).
    """
    if not locked_wave(run):
        return _make_check(run_root, run, "check")
    problem = locks.copy_problem(run_root, run)
    if problem:
        return _raise_prelaunch_guard(
            run_root,
            run,
            rule=locks.COPY_RULE,
            role="check",
            pbi_id=None,
            runner="check",
            model="script",
            level="check",
            violations=[{"rule": locks.COPY_RULE, "detail": LOCK_COPY_STOP + problem}],
        )
    check_id = f"check-{run['counters']['launch_seq'] + 1:04d}"
    pbis = wave_pbis(run)
    _settle_wave_lock(run_root, run, pbis, check_id)
    listed = locks.locked_list(run_root, run)
    results_dir = f"{state.run_dir(Path('.')).as_posix()}/results/{check_id}"
    groups, unrun = acceptance.wave_case_plan(run, [str(r) for r in listed.get("requirements") or []], results_dir)
    commands = [g["command"] for g in groups]
    commands += [c for c in plan.wave_commands(pbis, run.get("plan_checks") or []) if c not in commands]
    if not commands:
        raise state.StateError("no check commands for check: the plan, its PBIs and the acceptance tests name none")
    (run_root / results_dir).mkdir(parents=True, exist_ok=True)
    for group in groups:
        stale = run_root / group["junit"]
        if stale.exists():
            stale.unlink()
    wave = {
        "groups": groups,
        "unrun": unrun,
        "cases": [str(c) for c in listed.get("cases") or []],
        "assignments": {str(k): str(v) for k, v in (listed.get("assignments") or {}).items()},
        "pbis": [p["id"] for p in pbis],
    }
    return _check_action(run_root, run, "check", commands, stage="wave", wave=wave)


def judge_wave(run_root: Path, run: dict[str, Any], pending: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """A locked run's wave check result, judged on the cases and the lock as well as on the commands.

    The acceptance commands' exit codes are left out (the cases of PBIs not built yet are meant to be red). The
    missing and failed cases, and the lock's differences found before the check, fail the PBIs they are laid on
    (case_failed_pbis). A missing case with no PBI of the wave to hold it, and a case that passed in an earlier wave
    check and is red now, go by the failure owners' steps (acceptance.case_owners) and are left unresolved when those
    lay them on no PBI; the wave is not failed for them as a whole. The other commands, the PBIs' checks and the
    plan's, stay in "commands" for the conductor to lay by the same steps. The output starts with the reasons.
    """
    wave = pending.get("wave") or {}
    groups = list(wave.get("groups") or [])
    acceptance_commands = {g["command"] for g in groups}
    commands = [c for c in result.get("commands") or [] if isinstance(c, dict)]
    rest = [c for c in commands if str(c.get("command")) not in acceptance_commands]
    wave_ids = [str(p) for p in wave.get("pbis") or []]
    cases = [str(c) for c in wave.get("cases") or []]
    verdict = acceptance.judge_wave_cases(run_root, run, groups, cases, dict(wave.get("assignments") or {}), wave_ids)
    kept = run.pop("wave_check", None) or {}
    lock_failures = kept.get("lock_failures") or {}
    by_pbi: dict[str, list[str]] = {}
    for pid, details in lock_failures.items():
        by_pbi.setdefault(pid, []).extend(f"鍵と違った: {d}" for d in details)
    for pid, reasons in verdict["by_pbi"].items():
        by_pbi.setdefault(pid, []).extend(reasons)
    check_id = str(pending.get("launch_id") or "")
    case_failed = bool(verdict["by_pbi"])
    # The cases no PBI of the wave holds, and that the failure owners' steps lay on none, are left unresolved.
    if verdict["wave_reasons"]:
        acceptance.add_unresolved(
            run,
            acceptance.WAVE_CASES_UNRESOLVED,
            "; ".join(verdict["wave_reasons"]),
            check=check_id,
            cases=list(verdict["unowned_missing"]),
        )
    if verdict["red_again"]:
        acceptance.add_unresolved(
            run,
            acceptance.WAVE_CASES_RED_UNRESOLVED,
            "; ".join(f"{cid}: 前の wave で通ったケースが落ちた（{verdict['failed'][cid]}）" for cid in verdict["red_again"]),
            check=check_id,
            cases=list(verdict["red_again"]),
        )
    failing = [c for c in rest if c.get("exit_code")]
    rules: list[str] = []
    if lock_failures:
        rules.append(locks.WAVE_RULE)
    if case_failed:
        rules.append(acceptance.WAVE_CASES_RULE)
    if failing:
        rules.append("G9")
    lines: list[str] = []
    if by_pbi:
        lines.append("wave の検査（受け入れのケースと鍵）で落ちた PBI:")
        lines += [f"- {pid}: {reason}" for pid, reasons in by_pbi.items() for reason in reasons]
    unrun = [*wave.get("unrun", []), *verdict["notes"]]
    if unrun:
        lines.append("流せなかった受け入れテスト:")
        lines += [f"- {note}" for note in unrun]
    output = "\n".join([*lines, str(result.get("output") or "")]).strip()
    exit_code = next((c["exit_code"] for c in failing), 1 if by_pbi else 0)
    run.setdefault("wave_cases", []).append({
        "check": check_id,
        "total": len(cases),
        "ran": list(verdict["ran"]),
        "missing": list(verdict["missing"]),
        "failed": dict(verdict["failed"]),
        "excused": list(verdict["excused"]),
        "passed": list(verdict["passed"]),
        "sent_back": sorted(by_pbi),
    })
    return {
        **result,
        "exit_code": exit_code,
        "output": output,
        "commands": rest,
        "case_failed_pbis": sorted(by_pbi),
        "rules": rules if exit_code else [],
    }


# --- Hidden cases: step (4) of a locked run's wave check -----------------------------------------------------------

HIDDEN_RULE = "hidden_cases"
HIDDEN_FAULT_RULE = "hidden_lock"
# What a carry-over and its fix PBI's ticket say about a hidden failure: never the values or the types.
HIDDEN_NOTE = "控えのケースで落ちた（値と型は見せない）"
HIDDEN_HEADER = "wave の検査（控え）で落ちた PBI:"
HIDDEN_AGAIN = (
    "控えのケースでもう一度落ちた（値と型は見せない）。控えによる差し戻しは 1 PBI に 1 回までなので、"
    "1 難度上の作り直しをせずに保留にした"
)
HIDDEN_STOP = "控えの仕組みの故障なので wave の検査を止めた（作業者への差し戻しにはしない）: "


def hidden_on(run: dict[str, Any]) -> bool:
    """True when the run writes and runs hidden cases: acceptance goes first and hidden_cases is on. A run saved
    without the field has them off."""
    return bool(run.get("acceptance_first")) and bool(run.get("hidden_cases"))


def hidden_types_file(run_root: Path, run: dict[str, Any]) -> Path | None:
    """Where the planner writes the hidden case types (outside the work tree, hidden.types_path), or None when the run
    has them off. The folder is made so that the planner can write the file."""
    if not hidden_on(run):
        return None
    path = hidden.types_path(Path(run_root), run["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def hidden_type_errors(run_root: Path, run: dict[str, Any], scenarios: Any) -> list[str]:
    """The planner's hidden case types against its plan's scenarios ([] when they are right). The errors name the
    requirement, the type and the column, never the type's content. A run with them off reads no types file, and each
    requirement's spare_count must be 0 (the planner is told so)."""
    if not hidden_on(run):
        return [
            f"要件 {sc.get('id')} の spare_count が {sc['spare_count']} です。この run は控え (hidden_cases) を使わないので、0 にしてください。"
            for sc in (scenarios if isinstance(scenarios, list) else [])
            if isinstance(sc, dict) and _is_count(sc.get("spare_count")) and sc["spare_count"] > 0
        ]
    return hidden.check_types_file(hidden.types_path(Path(run_root), run["run_id"]), scenarios)


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def hidden_targets(run: dict[str, Any], pending: dict[str, Any], passed: list[str]) -> list[dict[str, Any]]:
    """The requirements whose hidden cases a wave check runs after steps (0) to (3), each {"requirement", "file",
    "pbis"}: a requirement with a case assigned to a PBI of the wave that passed those steps (or carried to its fix
    PBI), in mode normal, locked and run by the wave check, not left unresolved, with spare_count 1 or more, and whose
    shown cases all passed in this check. pbis are the passed PBIs its cases are laid on."""
    if not hidden_on(run):
        return []
    wave = pending.get("wave") or {}
    wave_ids = [str(p) for p in wave.get("pbis") or []]
    check_id = str(pending.get("launch_id") or "")
    entry = next((e for e in reversed(run.get("wave_cases") or []) if e.get("check") == check_id), None)
    passed_cases = {str(c) for c in (entry or {}).get("passed") or []}
    file_of: dict[str, str] = {}
    for group in wave.get("groups") or []:
        for rid in group.get("requirements") or []:
            file_of.setdefault(str(rid), str(group.get("file") or ""))
    red = run.get("red") or {}
    out: list[dict[str, Any]] = []
    for sc in acceptance.scenarios(run):
        rid = sc["id"]
        spare = sc.get("spare_count")
        if sc.get("mode") != "normal" or sc.get("no_lock") or not file_of.get(rid):
            continue
        if (red.get(rid) or {}).get("status") == "unresolved" or not _is_count(spare) or spare < 1:
            continue
        cases = [c for c in sc.get("cases") or [] if isinstance(c, dict) and c.get("id")]
        if not cases or any(str(c["id"]) not in passed_cases for c in cases):
            continue
        holders = {acceptance.case_holder(run, c.get("pbi"), wave_ids) for c in cases}
        pbis = [pid for pid in wave_ids if pid in holders and pid in passed]
        if pbis:
            out.append({"requirement": rid, "file": file_of[rid], "pbis": pbis})
    return out


def _shown_cases(run: dict[str, Any], rid: str) -> list[dict[str, Any]]:
    sc = next((s for s in acceptance.scenarios(run) if s["id"] == rid), {})
    return [
        {"id": str(c["id"]), "values": dict(c.get("values") or {})}
        for c in sc.get("cases") or []
        if isinstance(c, dict) and c.get("id")
    ]


def _hidden_folder(path: str) -> str:
    return str(path).replace("\\", "/").rpartition("/")[0] or "."


def make_hidden_check(run_root: Path, run: dict[str, Any], targets: list[dict[str, Any]], wave_check: str) -> dict[str, Any]:
    """Step (4) of a locked run's wave check: the check that runs the hidden cases of the targets (hidden_targets).

    The values are drawn from the planner's types with a new seed and kept with the seed outside the work tree only
    (hidden.write_values). Each locked acceptance test file is copied to its hidden file in the same folder with the
    hidden rows in place of the shown rows, and run with the acceptance command; the check's result and JUnit XML go
    under hidden.base_dir, outside the work tree. The action carries no value: the hidden case ids are read back from
    the values file. A requirement whose hidden cases cannot be made is left out with the reason (in notes); the check
    may then have no command.
    """
    run_root = Path(run_root)
    check_id = state.next_launch_id(run, "hidden")
    base = hidden.base_dir(run_root, run["run_id"]).resolve()
    out_dir = base / check_id
    command = next(iter(run.get("acceptance_commands") or []), "")
    types_obj, type_errors = hidden.read_types(hidden.types_path(run_root, run["run_id"]))
    kinds_of = types_obj.get("requirements") if isinstance(types_obj, dict) else None
    kinds_of = kinds_of if isinstance(kinds_of, dict) else {}
    seed = hidden.new_seed()
    notes: list[str] = []
    rows: dict[str, list[dict[str, Any]]] = {}
    files: dict[str, list[str]] = {}
    for target in targets:
        rid = str(target["requirement"])
        if not command:
            notes.append(f"要件 {rid}: run に acceptance のコマンドが無いため作れなかった")
            continue
        if type_errors:
            notes.append(f"要件 {rid}: {type_errors[0].rstrip('。')}（作れなかった）")
            continue
        kinds = kinds_of.get(rid)
        if not isinstance(kinds, list) or not kinds:
            notes.append(f"要件 {rid}: 控えの型が無いため作れなかった")
            continue
        cases, problems = hidden.generate(kinds, _shown_cases(run, rid), f"{seed}:{rid}")
        notes += [f"要件 {rid}: {p}" for p in problems]
        if cases:
            rows[rid] = cases
            files.setdefault(str(target["file"]), []).append(rid)
    groups: list[dict[str, Any]] = []
    # Every folder's untracked files are taken before any copy is made, so that no copy is another's leftover.
    baselines: dict[str, list[str]] = {}
    for file in files:
        folder = _hidden_folder(file)
        if folder not in baselines:
            baselines[folder] = hidden.files_before(run_root, folder)
    # The copies this attempt made (one is listed before it is written, so that a partly written one goes too); a
    # file that was there before is never one of them (write_case_groups does not write over it).
    created: list[tuple[str, list[str]]] = []
    try:
        for file, rids in files.items():
            before = baselines[_hidden_folder(file)]
            dest = hidden.hidden_name(file)
            mine = not (run_root / dest).exists()
            if mine:
                created.append((dest, before))
            rel, problems, skipped = hidden.write_case_groups(run_root, file, [(_shown_cases(run, rid), rows[rid]) for rid in rids])
            for index in sorted(skipped):
                notes += [f"要件 {rids[index]}: {p}" for p in skipped[index]]
                rows.pop(rids[index], None)
            written = [rid for index, rid in enumerate(rids) if index not in skipped]
            label = "要件 " + ", ".join(written or rids)
            if rel is None:
                if mine:
                    created.pop()
                notes += [f"{label}: {p}" for p in problems]
                for rid in rids:
                    rows.pop(rid, None)
                continue
            junit = (out_dir / f"{len(groups) + 1}.xml").as_posix()
            unsafe = "".join(dict.fromkeys(acceptance.unsafe_path(rel) + acceptance.unsafe_path(junit)))
            if unsafe:
                hidden.remove_case_file(run_root, rel, before)
                if mine:
                    created.pop()
                notes.append(f"{label}: 控えのファイルか JUnit XML の置き先のパスに、シェルが読み替える文字 {unsafe} があるため流さなかった")
                for rid in written:
                    rows.pop(rid, None)
                continue
            groups.append({
                "file": rel,
                "locked": file,
                "junit": junit,
                "command": acceptance.fill_command(command, rel, junit),
                "requirements": written,
                "before": before,
            })
        out_dir.mkdir(parents=True, exist_ok=True)
        values = hidden.write_values(base, check_id, seed, rows) if rows else None
    except BaseException:
        # No check is kept for this attempt, so the hidden copies it wrote go too: a retry writes them anew.
        for dest, before in created:
            try:
                hidden.remove_case_file(run_root, dest, before)
            except (state.StateError, OSError):
                pass
        raise
    return {
        "action": "check",
        "commands": [g["command"] for g in groups],
        "result": str(out_dir / "result.json"),
        "launch_id": check_id,
        "stage": "hidden",
        "hidden": {
            "wave_check": wave_check,
            "values": str(values) if values else None,
            "groups": groups,
            "notes": notes,
            "targets": [dict(t) for t in targets],
        },
    }


def _hidden_ids(values_file: Any) -> dict[str, list[str]]:
    """Requirement id -> the ids of its hidden cases, from the values file outside the work tree."""
    if not isinstance(values_file, str) or not values_file:
        return {}
    try:
        data = json.loads(Path(values_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    kept = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(kept, dict):
        return {}
    return {
        str(rid): [str(c["id"]) for c in cases if isinstance(c, dict) and c.get("id")]
        for rid, cases in kept.items()
        if isinstance(cases, list)
    }


def judge_hidden(run_root: Path, run: dict[str, Any], pending: dict[str, Any]) -> dict[str, Any]:
    """A hidden check's verdict from its JUnit XML (not the exit codes), after its hidden files are removed.

    A hidden case that ran and did not pass (a failure or an error) failed; one that did not run (skipped, missing, no
    XML) is noted and fails nothing. Every hidden file is removed with the files that came from its name; the locked
    files are then compared with the lock commit. A file left over that could not be removed, or a locked file that
    differs (put back), is a fault of the mechanism ("fault"), not a worker's failure.

    A requirement's hidden cases run once, whichever of its PBIs they are laid on: their hidden and hidden_failed counts
    go on the first of those PBIs only, so the run's totals (the records, hidden.report_lines) count each case once. A
    failure fails every one of those PBIs.

    Returns {"fault", "pbis" (PBI -> shown, hidden, hidden_failed, for the PBIs whose hidden cases ran),
    "failed_pbis", "failed_requirements" (each failed PBI -> the requirements whose hidden cases it failed), "notes",
    "leftovers" (the files left over, relative to the work root)}. Nothing in it holds a value or a type.
    """
    run_root = Path(run_root)
    info = pending.get("hidden") or {}
    groups = [g for g in info.get("groups") or [] if isinstance(g, dict)]
    ids_of = _hidden_ids(info.get("values"))
    notes = [str(n) for n in info.get("notes") or []]
    ran: dict[str, int] = {}
    failed: dict[str, int] = {}
    for group in groups:
        reqs = [str(r) for r in group.get("requirements") or []]
        label = "要件 " + ", ".join(reqs)
        req_of = {cid: rid for rid in reqs for cid in ids_of.get(rid, [])}
        testcases, error = acceptance.read_junit(Path(str(group.get("junit") or "")))
        if error:
            notes.append(f"{label}: 控えの {error}")
            continue
        seen: dict[str, str] = {}
        for case in testcases:
            cid = acceptance.match_case_id(case.get("name", ""), list(req_of))
            if cid is None:
                continue
            kind = acceptance.failure_kind(case)
            if kind != "skipped" and seen.get(cid) in (None, "passed"):
                seen[cid] = kind
        missing = [cid for cid in req_of if cid not in seen]
        if missing:
            notes.append(f"{label}: 控えのケース {len(missing)} 件が流れなかった")
        for cid, kind in seen.items():
            rid = req_of[cid]
            ran[rid] = ran.get(rid, 0) + 1
            if kind != "passed":
                failed[rid] = failed.get(rid, 0) + 1
    found: list[str] = []
    for group in groups:
        found += hidden.remove_case_file(run_root, str(group["file"]), group.get("before") or [])
    # Compared once every copy is removed: a copy that another copy's removal found in the same folder is gone now.
    leftovers = sorted({p for p in found if (run_root / p).exists()})
    changed = locks.violated(locks.wave_changes(run_root, run)) if run.get("lock") else []
    restored = locks.restore(run_root, run, changed) if changed else []
    fault: list[str] = []
    if leftovers:
        fault.append("控えを流した後に、消せない余計なファイルが鍵のフォルダに残った: " + ", ".join(leftovers))
    if changed:
        fault.append("控えを流した後に、鍵のファイルが鍵のコミットと違った（鍵のコミットの中身に戻した）: " + ", ".join(restored or changed))
    pbis: dict[str, dict[str, int]] = {}
    failed_requirements: dict[str, list[str]] = {}
    for target in info.get("targets") or []:
        rid = str(target.get("requirement"))
        if not ran.get(rid):
            continue
        for index, pid in enumerate(str(p) for p in target.get("pbis") or []):
            entry = pbis.setdefault(pid, {"shown": 0, "hidden": 0, "hidden_failed": 0})
            entry["shown"] += len(_shown_cases(run, rid))
            if index == 0:
                entry["hidden"] += ran[rid]
                entry["hidden_failed"] += failed.get(rid, 0)
            if failed.get(rid) and rid not in failed_requirements.setdefault(pid, []):
                failed_requirements[pid].append(rid)
    failed_requirements = {pid: rids for pid, rids in failed_requirements.items() if rids}
    return {
        "fault": fault,
        "leftovers": leftovers,
        "pbis": pbis,
        "failed_pbis": [pid for pid in pbis if pid in failed_requirements],
        "failed_requirements": failed_requirements,
        "notes": notes,
    }


def record_hidden(run_root: Path, run: dict[str, Any], pending: dict[str, Any], verdict: dict[str, Any], sent_back: set[str]) -> None:
    """Keep a hidden check outside the work tree: one line per PBI in hidden.base_dir's record.jsonl (hardcoded is
    null within the run). The run keeps the counts and the notes only, for the report. A line already there for the
    PBI and the wave (an earlier try of the same completion) is not written again."""
    base = hidden.base_dir(Path(run_root), run["run_id"])
    wave = len(run.get("wave_cases") or [])
    written = {r.get("pbi") for r in hidden.read_records(base, run["run_id"]) if r.get("wave") == wave}
    for pid, entry in verdict["pbis"].items():
        if pid in written:
            continue
        hidden.append_record(base, {
            "run": run["run_id"],
            "wave": wave,
            "pbi": pid,
            **entry,
            "sent_back": pid in sent_back,
            "hardcoded": None,
        })
    run.setdefault("hidden_runs", []).append({
        "check": pending.get("launch_id"),
        "wave_check": (pending.get("hidden") or {}).get("wave_check"),
        "pbis": {pid: {**entry, "sent_back": pid in sent_back} for pid, entry in verdict["pbis"].items()},
        "notes": list(verdict.get("notes") or []),
    })


def hidden_report_lines(run_root: Path, run: dict[str, Any]) -> list[str]:
    """The report's lines on the hidden cases: the run's totals from the record outside the work tree, and the hidden
    cases that could not be made or run. No value and no type."""
    if not hidden_on(run):
        return []
    try:
        base = hidden.base_dir(Path(run_root), run["run_id"])
    except state.StateError:
        return ["- 控え: 記録の場所が分からない"]
    lines = hidden.report_lines(hidden.read_records(base, run["run_id"]))
    notes = [str(n) for entry in run.get("hidden_runs") or [] for n in entry.get("notes") or []]
    if notes:
        lines.append(f"- 控えを作れなかった・流れなかった: {len(notes)} 件（" + "; ".join(notes) + "）")
    return lines


REVIEW_SKILL_INSTRUCTIONS = (
    "Run the skill with the Skill tool on the diff from base to the working tree, with args. "
    "Write its findings to result as atelier.findings/1: id, file, line, severity (critical|major|minor), "
    "confidence (0-100), kind (correctness|spec|rule|style), why, fix; rule (where the rule is written) for kind rule. "
    "When the skill gives no confidence, use 90 for a finding you verified in the code and 50 for one you could not. "
    "Then run conductor.py done."
)


def _make_caller_action(run: dict[str, Any], run_root: Path, action: str, prefix: str, **fields: Any) -> dict[str, Any]:
    launch_id = state.next_launch_id(run, prefix)
    result_path = state.run_dir(run_root) / "results" / f"{launch_id}.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)
    return {"action": action, **fields, "result": str(result_path.resolve()), "launch_id": launch_id}


def _data_copies(run_root: Path, run: dict[str, Any]) -> list[dict[str, str]]:
    root = run_root.resolve()
    copies: list[dict[str, str]] = []
    for pbi in run.get("pbis", []):
        if pbi.get("status") == "passed":
            continue
        for need in pbi.get("data_needs") or []:
            copies.append({
                "pbi": pbi["id"],
                "source": need["source"],
                "dest": str((root / need["dest"]).resolve()),
                "why": need["why"],
            })
    return copies


def missing_data(run_root: Path, run: dict[str, Any]) -> list[str]:
    """Destinations of approved data that are not in place yet."""
    return [c["dest"] for c in _data_copies(run_root, run) if not Path(c["dest"]).exists()]


def _review_skill_action(run_root: Path, run: dict[str, Any]) -> dict[str, Any]:
    review = run["final_review"]
    tmpl = active_template(run)
    return _make_caller_action(
        run,
        run_root,
        "review_skill",
        "reviewer",
        role="reviewer",
        skill=review["skill"],
        args=review.get("args", ""),
        base=run.get("base_commit") or "HEAD",
        repository=str(run_root.resolve()),
        spec=str(Path(run.get("spec_file") or run["goal_file"]).resolve()),
        rule_docs=[str((run_root / d).resolve()) for d in rule_docs_for(run_root, run, tmpl)],
        instructions=REVIEW_SKILL_INSTRUCTIONS,
    )


def _make_ask(run_root: Path, kind: str, choices: list[dict[str, str]], body: str) -> dict[str, Any]:
    q_path = _write_question(run_root, kind, body)
    return {
        "action": "ask",
        "kind": kind,
        "question": str(q_path.resolve()),
        "page": None,
        "choices": choices,
    }


def _plan_sends(run: dict[str, Any]) -> dict[str, list[str]]:
    sends: dict[str, list[str]] = {}
    for pbi in run.get("pbis", []):
        runners_for_pbi: list[str] = []
        for step in pbi.get("route") or []:
            r = step.get("runner")
            if r and r != "agent" and r not in runners_for_pbi:
                runners_for_pbi.append(r)
        if runners_for_pbi:
            sends[pbi["id"]] = runners_for_pbi
    return sends


def _build_presentation(run: dict[str, Any], page_kind: str) -> tuple[dict[str, Any], list[str]]:
    tmpl = active_template(run)
    pbis = run.get("pbis", [])
    attachments: list[str] = []
    presentation: dict[str, Any] = {
        "template": tmpl,
        "pbis": pbis,
        "estimate": run.get("estimate") or f"PBI {len(pbis)} 件",
        "decisions": [],
    }
    if page_kind == "spec":
        spec_path = run.get("spec_file")
        spec_text = "未確認"
        if spec_path and Path(spec_path).is_file():
            spec_text = Path(spec_path).read_text(encoding="utf-8-sig")
            attachments.append(str(Path(spec_path).resolve()))
        presentation.update({
            "conclusion": "仕様をまとめました。内容を確認してください。",
            "before": "調べる・仕様を詰める",
            "after": "計画の作成（PBI 分割）→ 計画の承認",
            "spec": spec_text,
        })
    elif page_kind == "plan":
        decisions = [
            {
                "question": q,
                "options": [
                    {"label": "このまま進める", "note": "既定の解釈で進む", "recommended": True},
                    {"label": "修正で明記する", "note": "計画を直す"},
                ],
            }
            for q in (run.get("open_questions") or [])
        ]
        plan_file = state.run_dir(Path(run["root"])) / "plan.json"
        if plan_file.is_file():
            attachments.append(str(plan_file.resolve()))
        presentation.update({
            "plan_checks": list(run.get("plan_checks") or []),
            "plan_e2e": list(run.get("plan_e2e") or []),
            "final_review": run.get("final_review"),
            "acceptance_first": run.get("acceptance_first"),
            "acceptance_reason": run.get("acceptance_reason"),
            # A run saved without the field has hidden cases off; one with no survey decision yet shows 未確認.
            "hidden_cases": hidden_on(run) if "hidden_cases" in run or run.get("acceptance_first") is not None else None,
            "hidden_reason": run.get("hidden_reason"),
            # Mutation the same way: a run saved without the field has it off.
            "mutation_enabled": (
                flow.mutation_due(run) if "mutation_enabled" in run or run.get("acceptance_first") is not None else None
            ),
            "mutation_reason": run.get("mutation_reason"),
            "mutation_commands": list(run.get("mutation_commands") or []),
            "scenarios": list(run.get("scenarios") or []) if run.get("acceptance_first") else [],
            "interfaces": list(run.get("interfaces") or []),
            "conclusion": f"PBI {len(pbis)} 件の計画を作成しました。" + _backlog_note(run),
            "before": "仕様の承認",
            "after": ("受け入れテストを作る → Red の確認 → " if run.get("acceptance_first") else "")
            + "wave ごとの実装 → 機械の検査 → 最後の見直し → E2E → "
            + ("Mutation → " if flow.mutation_due(run) else "")
            + "振り返りの一覧の仕分け → 直す一覧の承認 → 報告",
            "decisions": decisions,
        })
    else:
        fixes = [_fix_page_item(run, f) for f in run.get("fix_list") or []]
        ask_items = run.get("triage_ask_items") or []
        decisions = [
            {
                "question": f"{item.get('id', '')}（{_kind_label(item)}）: {item.get('what') or item.get('title') or ''}。"
                f"{item.get('reason', '')}" + (f"。{unlock_text(item['unlock'])}" if plan.is_unlock(item) else ""),
                "options": [
                    {"label": "修正に含める", "note": "今回直す"},
                    {"label": "見送る", "note": "今回は直さない", "recommended": True},
                ],
            }
            for item in ask_items
        ]
        labels = {"skip": "見送ると仕分けた", "confidence": "確信度が 80 未満", "style": "書き方だけの指摘"}
        candidates = [
            {
                "id": f.get("id", ""),
                "kind": labels["skip"] + ("" if f.get("kind") in (None, "review") else f"（{_kind_label(f)}）"),
                "title": f.get("fix") or f.get("what") or f.get("why") or f.get("id", ""),
                "reason": f.get("reason") or "",
            }
            for f in run.get("triage_skipped") or []
        ] + [
            {
                "id": f.get("id", ""),
                "kind": labels.get(f.get("dropped_by"), f.get("dropped_by", "")),
                "title": f.get("fix") or f.get("why") or f.get("id", ""),
                "reason": f"{f.get('severity', '')}・確信度 {f.get('confidence', '')}・{f.get('why', '')}",
            }
            for f in run.get("findings_dropped") or []
        ]
        presentation.update({
            "candidates": candidates,
            "conclusion": f"修正対象 {len(fixes)} 件を確認してください。" if fixes else "修正対象の指摘はありません。",
            "before": "最後の見直し → E2E → 振り返りの一覧の仕分け",
            "after": "修正の実装と検査 → 報告" if fixes else "報告",
            "decisions": decisions,
            "fix_list": fixes,
            "ask_items": [_fix_page_item(run, f) for f in ask_items],
            "outside_tests": [e for e in run.get("outside_edits") or [] if guards.is_test_file(e["file"])],
        })
    return presentation, attachments


def _backlog_note(run: dict[str, Any]) -> str:
    """The plan page's note on the backlog entries the plan's PBIs take (承認すると取り込んだ run が記される)."""
    taken = backlog.named(run)
    if not taken:
        return ""
    listed = "、".join(f"{bid} → {'、'.join(pids)}" for bid, pids in taken.items())
    return f"backlog の {len(taken)} 件を取り込みます（{listed}）。承認すると、その件にこの run が取り込んだと記します。"


def _kind_label(item: dict[str, Any]) -> str:
    """The kind of an item of the fix list as the approval page shows it."""
    kind = str(item.get("kind") or "")
    if kind == "carry_over":
        return "持ち越し"
    if item.get("survivor") is True and item.get("gap") == "equivalent":
        # A mutation survivor the triage found equivalent keeps its provisional kind and is only skipped.
        return "等価（Mutation の生き残り）"
    return retro.KIND_LABELS.get(kind, kind or "見直しの指摘")


def _fix_page_item(run: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """An item of the fix list with the retrospective list's fields, as the approval page shows it.

    A carry-over skips triage; its fields come from the carry-over record. An item without the fields (a finding
    approved from an older run) shows what it has.
    """
    affects = item.get("affects") if isinstance(item.get("affects"), dict) else {}
    page = {
        "id": item.get("id", ""),
        "kind": _kind_label(item),
        "title": item.get("title") or item.get("fix") or item.get("summary") or item.get("what") or item.get("why") or item.get("id", ""),
        "what": item.get("what") or item.get("title") or item.get("fix") or "",
        "why": item.get("why") or item.get("summary") or "",
        "tried": item.get("tried") or "",
        "state": item.get("state") or "",
        "interpretation": item.get("interpretation") or "",
        "options": list(item.get("options") or []),
        "recommendation": item.get("recommendation") or "",
        "pbis": list(affects.get("pbis") or []),
        "files": list(affects.get("files") or item.get("files") or ([item["file"]] if item.get("file") else [])),
        "reason": item.get("reason") or "",
    }
    if plan.is_unlock(item):
        # The triage took the lock off cases: the page says which and what was decided.
        page["reason"] = "。".join(p for p in (page["reason"], unlock_text(item["unlock"])) if p)
        page["files"] = list(dict.fromkeys([*page["files"], *_group_files([item])]))
    if item.get("kind") == "carry_over":
        co = state.carry_over_of(run, str(item.get("id") or "")) or {}
        output = str(item.get("why") or co.get("output") or "")
        last = next((ln.strip() for ln in reversed(output.splitlines()) if ln.strip()), "")
        page.update({
            "what": item.get("title") or "",
            "why": f"wave の検査で落ちた。出力の最後の行: {last or '（出力なし）'}",
            "tried": (
                f"wave の検査で落ちて持ち越し、修正の PBI を {int(co['tries'])} 回作った"
                if co.get("tries") else "wave の検査で落ちて持ち越した（修正の PBI は作っていない）"
            ),
            "state": "落ちたまま（仕分けを通らずに直す一覧に入る）",
            "interpretation": "なし",
            "options": ["直す（元の PBI の目的は変えない）", "見送る（ID を外す）"],
            "recommendation": "直す",
            "pbis": list(co.get("pbis") or []),
        })
    return page


def _make_approval_ask(
    run_root: Path,
    run: dict[str, Any],
    page_kind: str,
    ask_kind: str,
    choices: list[dict[str, str]],
) -> dict[str, Any]:
    presentation, attachments = _build_presentation(run, page_kind)
    draft_path = state.run_dir(run_root) / "questions" / f"{ask_kind}.md"
    draft_path.parent.mkdir(parents=True, exist_ok=True)

    draft_res = pages.draft(page_kind, presentation)
    draft_path.write_text(draft_res["text"], encoding="utf-8")
    try:
        page_path = pages.render(draft_path)
    except pages.PageError:
        # Regenerate once before surfacing G10 refusal
        draft_res = pages.draft(page_kind, presentation)
        draft_path.write_text(draft_res["text"], encoding="utf-8")
        page_path = pages.render(draft_path)

    if page_kind == "plan":
        run["pending_plan_sends"] = _plan_sends(run)

    summary_lines = list(draft_res["summary"])
    q_path = _write_question(run_root, ask_kind, "\n".join(summary_lines))
    all_attachments = [str(draft_path.resolve()), *attachments]
    return {
        "action": "ask",
        "kind": ask_kind,
        "question": str(q_path.resolve()),
        "page": str(page_path.resolve()) if page_path else None,
        "draft": str(draft_path.resolve()),
        "summary": summary_lines,
        "chat": _chat_lines(summary_lines),
        "attachments": all_attachments,
        "choices": choices,
    }


def _chat_lines(summary_lines: list[str]) -> list[str]:
    """Return the lines the caller writes in chat: the conclusion and the decision only."""
    if len(summary_lines) <= 2:
        return list(summary_lines)
    return [summary_lines[0], summary_lines[-1]]


def _launch_for_state(
    run_root: Path,
    run: dict[str, Any],
    role: str,
    pbi_id: str | None = None,
    *,
    fix_group: int | None = None,
    alongside: list[dict[str, Any]] | None = None,
    check_budget: bool = True,
) -> dict[str, Any]:
    """One launch of role for the current state, after the checks that come before a launch.

    In a launch batch the caller checks the budget once for all its launches (check_budget False).
    """
    tmpl = active_template(run)
    step = _step_for_launch(run, tmpl, role, pbi_id)
    pbi_obj = state.get_pbi(run, pbi_id) if pbi_id else None
    level = (pbi_obj.get("level") if pbi_obj else None) or ("L2" if run["state"] == "fixing" else "none")
    runner = step["runner"]
    model = step.get("model", "")

    next_seq = run["counters"]["launch_seq"] + 1
    tentative_lid = f"{role}-{next_seq:04d}"
    result_path = (
        state.run_dir(run_root) / "results" / "survey.json"
        if run["state"] == "surveying"
        else state.run_dir(run_root) / "results" / f"{tentative_lid}.json"
    )
    final_prompt_path = (
        state.run_dir(run_root) / "prompts" / "survey.md"
        if run["state"] == "surveying"
        else state.run_dir(run_root) / "prompts" / f"{tentative_lid}.md"
    )

    with tempfile.TemporaryDirectory() as td:
        prompt_text, read_map, referenced = _compose_prompt_parts(
            run_root, run, tmpl, role, pbi_id, result_path, Path(td), fix_group=fix_group, alongside=alongside
        )

    def _cleanup_survey_prompt() -> None:
        if run["state"] == "surveying" and final_prompt_path.exists():
            final_prompt_path.unlink()

    if runner != "agent":
        # G3: external sends must be approved
        approved = (
            guards.sends_approved(run, pbi_obj or pbi_id, step)
            if pbi_id
            else (
                guards.sends_approved(run, role, step)
                or runner in (run.get("approvals", {}).get("role_sends") or {}).get(role, [])
            )
        )
        if not approved:
            _cleanup_survey_prompt()
            return _raise_prelaunch_guard(
                run_root,
                run,
                rule="G3",
                role=role,
                pbi_id=pbi_id,
                runner=runner,
                model=model,
                level=level,
                violations=[{"rule": "G3", "detail": f"external send to {runner} for {pbi_id or role} is not approved"}],
            )

        # G4: scan prompt and referenced files BEFORE writing prompt for external runner
        secret_hits = guards.scan_secrets(prompt_text)
        for ref in referenced:
            try:
                ref_hits = guards.scan_secrets(ref.read_text(encoding="utf-8-sig"))
                secret_hits.extend(ref_hits)
            except (OSError, UnicodeError):
                pass
        if secret_hits:
            _cleanup_survey_prompt()
            return _raise_prelaunch_guard(
                run_root,
                run,
                rule="G4",
                role=role,
                pbi_id=pbi_id,
                runner=runner,
                model=model,
                level=level,
                violations=[{"rule": "G4", "detail": f"secret ({h['kind']}) detected at line {h['line']}"} for h in secret_hits],
            )

        # G11: forbidden arguments configured on component
        spec_preview = runners.launch_spec(role, step, final_prompt_path, result_path, run_root, agents_path=run.get("agents_path"))
        blocked = _forbidden_args_for_launch(run, role, step, spec_preview)
        if blocked:
            _cleanup_survey_prompt()
            return _raise_prelaunch_guard(
                run_root,
                run,
                rule="G11",
                role=role,
                pbi_id=pbi_id,
                runner=runner,
                model=model,
                level=level,
                violations=[{"rule": "G11", "detail": f"forbidden args: {', '.join(blocked)}"}],
            )

    if check_budget and _budget_would_exceed(run, prompt_text):
        _cleanup_survey_prompt()
        flow.apply_event(run, "budget_exceeded")
        return ensure_pending_action(run_root, run)

    launch_id = state.next_launch_id(run, role)
    final_prompt_path.parent.mkdir(parents=True, exist_ok=True)
    if run["state"] != "surveying":
        final_prompt_path.write_text(prompt_text, encoding="utf-8")
    run.setdefault("launch_reads", {})[launch_id] = read_map
    return _make_launch(
        run_root,
        run,
        role,
        step=step,
        prompt_path=final_prompt_path,
        result_path=result_path,
        pbi_id=pbi_id,
        launch_id=launch_id,
        fix_group=fix_group,
    )


def _owned_paths(run: dict[str, Any], pbi: dict[str, Any] | None = None, fix_group: int | None = None) -> list[str]:
    """The files one launch changes, for the overlap check: a PBI's targets, or a fix group's files."""
    if pbi is not None:
        return [p for p in (allowed_paths_for(run, "worker", pbi["id"]) or []) if p != "docs/pbi/"]
    if fix_group is not None:
        return _group_files((run.get("fix_groups") or [])[fix_group])
    return []


def _runner_kind(step: dict[str, Any]) -> str:
    return "agent" if step.get("runner") == "agent" else "external"


def _pick_together(candidates: list[Any], owned, kind_of, limit: int) -> list[Any]:
    """The candidates to start together, in order: the first one, then each later one of the same kind of
    runner whose files overlap none already picked, up to limit. A candidate with no known files goes alone."""
    chosen: list[Any] = []
    kind = None
    for item in candidates:
        if len(chosen) >= limit:
            break
        item_kind = kind_of(item)
        if item_kind is None:
            continue
        paths = owned(item)
        if not chosen:
            chosen.append(item)
            kind = item_kind
            if not paths:
                break
            continue
        if item_kind != kind or not paths:
            continue
        if any(plan.targets_overlap(paths, owned(other)) for other in chosen):
            continue
        chosen.append(item)
    return chosen


def _pick_building(run: dict[str, Any], tmpl: dict[str, Any]) -> list[dict[str, Any]]:
    """The PBIs of the wave to start together next (see Launch batch in the glossary)."""

    def kind_of(pbi: dict[str, Any]) -> str | None:
        try:
            return _runner_kind(_step_for_launch(run, tmpl, "worker", pbi["id"]))
        except state.StateError:
            return None

    candidates = acceptance.stage_buildable(run) if run["state"] == "building_acceptance" else state.buildable_pbis(run)
    picked = _pick_together(candidates, lambda pbi: _owned_paths(run, pbi=pbi), kind_of, template.parallel_limit(run))
    return picked or candidates[:1]


def _pick_fixing(run: dict[str, Any]) -> list[int]:
    """The fix groups to start together next; every group runs the same worker route.

    The groups of unlocks go first, and only with each other: each unlock's lines are checked against the
    implementation as the build left it, before any other group changes it.
    """
    left = state.fix_groups_left(run)
    unlocks = [idx for idx in left if unlock_item(run, idx) is not None]
    return _pick_together(
        unlocks or left, lambda idx: _owned_paths(run, fix_group=idx), lambda idx: "worker", template.parallel_limit(run)
    )


def _member_label(run: dict[str, Any], pbi_id: str | None, fix_group: int | None) -> str:
    return pbi_id if pbi_id else f"FIX-{(fix_group or 0) + 1}"


def _drop_launches(run: dict[str, Any], launches: list[dict[str, Any]]) -> None:
    """Undo launches built for a launch batch that is not given out after all."""
    for act in launches:
        (run.get("launch_reads") or {}).pop(act["launch_id"], None)
        pbi = state.get_pbi(run, act["pbi"]) if act.get("pbi") else None
        if pbi is not None and pbi.get("status") == "building":
            pbi["status"] = "pending"


def _launch_batch(run_root: Path, run: dict[str, Any], members: list[tuple[str | None, int | None]]) -> dict[str, Any]:
    """One launch, or a launch batch of worker launches for members (PBI id or fix group index).

    Each launch passes the checks before a launch on its own. When one fails, the batch is undone and that
    failure's question comes next. The budget is checked once for the whole batch.
    """
    if len(members) == 1:
        pbi_id, group = members[0]
        return _launch_for_state(run_root, run, "worker", pbi_id, fix_group=group)
    owned = {
        _member_label(run, pbi_id, group): _owned_paths(run, pbi=state.get_pbi(run, pbi_id) if pbi_id else None, fix_group=group)
        for pbi_id, group in members
    }
    launches: list[dict[str, Any]] = []
    for pbi_id, group in members:
        me = _member_label(run, pbi_id, group)
        alongside = [{"id": label, "files": files} for label, files in owned.items() if label != me]
        act = _launch_for_state(run_root, run, "worker", pbi_id, fix_group=group, alongside=alongside, check_budget=False)
        if act.get("action") != "launch":
            _drop_launches(run, launches)
            return act
        pbi = state.get_pbi(run, pbi_id) if pbi_id else None
        if pbi is not None:
            pbi["status"] = "building"
        launches.append(act)
    texts = [Path(act["prompt"]).read_text(encoding="utf-8") for act in launches]
    if _budget_would_exceed(run, texts):
        _drop_launches(run, launches)
        flow.apply_event(run, "budget_exceeded")
        return ensure_pending_action(run_root, run)
    batch_id = state.next_launch_id(run, "batch")
    for act in launches:
        act["batch"] = batch_id
    return {
        "action": "launches",
        "launch_id": batch_id,
        "runner": _runner_kind(launches[0]),
        "launches": launches,
    }


def _guard_ask(run_root: Path, run: dict[str, Any]) -> dict[str, Any]:
    issue = run.get("guard_issue") or {}
    several = len(issue.get("launches") or []) > 1
    choices = [{"id": "retry", "label": "違反した起動をもう一度試す" if several else "同じ設定でもう 1 回試す"}]
    pbi_id = issue.get("pbi")
    pbi = state.get_pbi(run, pbi_id) if pbi_id else None
    if pbi and pbi.get("route") and (pbi.get("route_index", 0) + 1) < len(pbi["route"]):
        choices.append({"id": "next_step", "label": "経路の次の候補で試す"})
    choices.append({"id": "stop", "label": "止めて報告する"})
    detail = issue.get("detail") or "実行前後またはランナーの検査で問題が見つかりました。"
    return _make_ask(run_root, "guard", choices, detail)


def plan_return_question(run: dict[str, Any]) -> str:
    """The plan-return question: the stopped PBIs with their exceptions and reasons, the PBIs that are held, and what
    each answer does."""
    _, _, body = ASK_CHOICES["asking_plan_return"]
    lines = [body, "", "止めた PBI:"]
    for pbi in state.stopped_pbis(run):
        entry = state.stop_entry(pbi)
        lines.append(f"- {_pbi_label(pbi)}: 例外 {entry['exception']}（{entry['label']}） — {entry['reason']}")
        lines += [
            f"  異議 {o.get('case', '')}: {o.get('what', '')} — {o.get('why', '')}"
            for o in pbi.get("objections") or []
            if isinstance(o, dict)
        ]
    held = [p["id"] for p in state.stop_held_pbis(run)]
    lines += [f"止まっている PBI: {'、'.join(held) or 'なし'}", ""]
    lines.append(
        "- 計画を直す: planner が、止めた理由の公開の口とシナリオに関わる PBI だけを直します。"
        "合格済みの PBI は変えません。直した計画はもう一度承認してもらいます。"
    )
    if run.get("acceptance_first"):
        lines.append("  直した要件の受け入れの PBI を作り直し、Red の確認と planner の確認を経てから鍵をかけ直します。")
    lines.append(
        "- 異議として続ける: 止めた PBI は作業者が返したままで wave の検査に回し、止まっている PBI を戻して続けます。"
        "stop は途中の戻りとして振り返りに回します。"
    )
    lines.append(f"この run の途中の戻り: これまで {int((run.get('counters') or {}).get('plan_returns') or 0)} 回")
    return "\n".join(lines)


def ensure_pending_action(run_root: Path, run: dict[str, Any]) -> dict[str, Any]:
    """Build (if absent) and return the idempotent next action for run['state']."""
    if run.get("pending_action") is not None:
        return run["pending_action"]

    s = run["state"]
    sub = run.get("subphase")
    if s == "fixing":
        # Before the first fix launch is made: the copy of the work tree the final check's mutation run is compared with.
        snapshot_fix_tree(run_root, run)

    if s == "surveying":
        if run.get("omm") is None:
            run["omm"] = survey.omm_context(run_root, run.get("omm_cache_dir"))
        if run["omm"].get("source") == "miss" and not run.get("omm_asked"):
            run["omm_asked"] = True
            flow.apply_event(run, "omm_missing")
            return ensure_pending_action(run_root, run)
        action = _launch_for_state(run_root, run, "surveyor")
    elif s == "scanning_omm":
        action = _make_caller_action(
            run, run_root, "omm_scan", "omm", **survey.omm_scan_steps(run_root, run.get("omm_cache_dir"))
        )
    elif s == "preparing_data":
        action = _make_caller_action(run, run_root, "prepare", "prepare", copies=_data_copies(run_root, run))
    elif s == "asking_interview":
        q = interview.entry_question(run.get("spec_file"))
        action = _make_ask(run_root, q["kind"], q["choices"], q["question"])
    elif s == "interviewing":
        if sub == "ask":
            pending_iq = run.get("pending_interview_questions") or {}
            q_file = pending_iq.get("question_file")
            if q_file and Path(q_file).is_file():
                body = Path(q_file).read_text(encoding="utf-8")
            else:
                tree = interview.load_tree(run_root)
                frontier_qs = interview.frontier(tree)
                body = interview.format_questions(frontier_qs, run["counters"]["round"]) if frontier_qs else "詰める工程の質問に回答してください。"
            action = _make_ask(
                run_root,
                "interview_round",
                [{"id": "reply", "label": "回答する"}],
                body,
            )
            if q_file and Path(q_file).is_file():
                action["attachments"] = [str(Path(q_file).resolve())]
        else:
            action = _launch_for_state(run_root, run, "interviewer")
    elif s == "awaiting_spec_approval":
        kind, choices, _ = ASK_CHOICES[s]
        action = _make_approval_ask(run_root, run, "spec", kind, choices)
    elif s == "planning":
        action = _launch_for_state(run_root, run, "planner")
    elif s == "awaiting_plan_approval":
        kind, choices, _ = ASK_CHOICES[s]
        action = _make_approval_ask(run_root, run, "plan", kind, choices)
    elif s in ("building", "building_acceptance"):
        if s == "building" and locks.lock_pending(run):
            # The planner's review is done: lock the acceptance tests before any build or e2e PBI is launched.
            locks.lock(run_root, run)
        picked = _pick_building(run, active_template(run))
        pbi = picked[0] if picked else None
        if pbi is None and s == "building_acceptance":
            flow.apply_event(run, "acceptance_built")
            return ensure_pending_action(run_root, run)
        if pbi is None and any(p.get("status") == "built" for p in run.get("pbis", [])):
            # Nothing left to launch, but PBIs wait for the wave's check (for example ones a re-plan kept as built).
            flow.apply_event(run, "worker_stopped" if state.stopped_pbis(run) else "wave_built")
            return ensure_pending_action(run_root, run)
        if pbi is None:
            has_passed = any(p.get("status") == "passed" for p in run.get("pbis", []))
            if has_passed and run["counters"]["review_count"] == 0:
                flow.apply_event(run, "no_buildable_pbis_review")
            else:
                flow.apply_event(run, "no_buildable_pbis_report")
            return ensure_pending_action(run_root, run)
        for chosen in picked:
            if chosen.get("status") == "passed":
                raise state.StateError(f"G8: refusing to launch passed PBI {chosen['id']}")
        action = _launch_batch(run_root, run, [(chosen["id"], None) for chosen in picked])
        if action.get("action") == "launch":
            pbi["status"] = "building"
        # never BuildBeforeLock: a build or e2e PBI is not launched before the acceptance tests are locked.
        flow.check_invariants(run)
    elif s == "checking" and run.get("hidden_check"):
        # Step (4) of the wave check: its hidden cases. After a fault of the mechanism, a retry makes them anew.
        kept = run["hidden_check"]
        if not kept.get("action"):
            kept["action"] = make_hidden_check(run_root, run, list(kept.get("targets") or []), str(kept.get("wave_check") or ""))
        action = kept["action"]
    elif s == "checking":
        action = _make_wave_check(run_root, run)
    elif s == "checking_red":
        red_check = _make_red_check(run_root, run)
        if red_check is None:
            return ensure_pending_action(run_root, run)
        action = red_check
    elif s == "reviewing":
        if run.get("final_review"):
            action = _review_skill_action(run_root, run)
        else:
            action = _launch_for_state(run_root, run, "reviewer")
    elif s in ("triaging", "reviewing_acceptance"):
        action = _launch_for_state(run_root, run, "planner")
    elif s == "awaiting_fix_approval":
        kind, choices, _ = ASK_CHOICES[s]
        action = _make_approval_ask(run_root, run, "fix_list", kind, choices)
    elif s == "fixing" and run.get("unlock_checks"):
        # An unlock's fix worker returned: its lines are checked before any other launch.
        unlock_check = make_unlock_check(run_root, run)
        if unlock_check is None:
            return ensure_pending_action(run_root, run)
        action = unlock_check
    elif s == "fixing":
        groups = _pick_fixing(run) if run.get("fix_groups") and sub != "check" else []
        if not groups:
            # Every fix group is built (a run saved with the old fix check's subphase too): the final check, once.
            flow.apply_event(run, "fixes_built")
            return ensure_pending_action(run_root, run)
        action = _launch_batch(run_root, run, [(None, group) for group in groups])
    elif s == "final_checking":
        final_check = _make_final_check(run_root, run)
        if final_check is None:
            return ensure_pending_action(run_root, run)
        action = final_check
    elif s == "running_e2e":
        if not run.get("plan_e2e"):
            # No E2E commands: E2E is skipped (the report says so) and the run goes on as after any E2E.
            finish_e2e(run_root, run, None)
            return ensure_pending_action(run_root, run)
        action = _make_check(run_root, run, "e2e")
    elif s == "running_mutation":
        mutation_check = make_mutation_check(run_root, run)
        if mutation_check is None:
            # Nothing to run it on: skipped (the report says why), and the run went on to the triage.
            return ensure_pending_action(run_root, run)
        action = mutation_check
    elif s == "asking_guard":
        action = _guard_ask(run_root, run)
    elif s == "asking_plan_broken":
        kind, choices, body = ASK_CHOICES[s]
        if run.get("return_state") not in flow.REPLAN_FROM:
            choices = [c for c in choices if c["id"] != "replan"]
        change = run.get("pending_plan_change") or {}
        detail = "\n".join(
            line
            for line in (
                body,
                f"理由: {change['reason']}" if change.get("reason") else "",
                f"触る必要があったファイル: {', '.join(change['needed_files'])}" if change.get("needed_files") else "",
            )
            if line
        )
        action = _make_ask(run_root, kind, choices, detail)
    elif s == "asking_plan_return":
        kind, choices, _ = ASK_CHOICES[s]
        action = _make_ask(run_root, kind, choices, plan_return_question(run))
    elif s in ASK_CHOICES:
        kind, choices, body = ASK_CHOICES[s]
        action = _make_ask(run_root, kind, choices, body)
    elif s in ("reporting", "done"):
        report_path = _write_report(run_root, run)
        if s == "reporting":
            flow.apply_event(run, "report_written")
            report_path = _write_report(run_root, run)
        handoff_path = _write_handoff(run_root, run, report_path)
        unfinished = [p["id"] for p in state.unfinished_pbis(run)]
        left = [str(lo.get("id")) for lo in run.get("leftovers") or [] if isinstance(lo, dict)]
        kept = run.get("backlog") or {}
        action = {
            "action": "done",
            "report": str(report_path.resolve()),
            "handoff": str(handoff_path.resolve()),
            # Anything left over makes the run unfinished too: it went to the backlog for a later run.
            "complete": not unfinished and not left,
            "unfinished_pbis": unfinished,
            "leftovers": left,
            "backlog": kept.get("path") if kept.get("git") and not kept.get("error") else None,
        }
    else:
        raise state.StateError(f"unhandled state: {s}")

    run["pending_action"] = action
    return action
