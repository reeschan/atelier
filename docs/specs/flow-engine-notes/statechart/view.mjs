const LABELS = {
  survey: "調べる",
  ask_interview: "詰めるかを聞く",
  interview: "詰める",
  spec_approval: "仕様の承認",
  plan: "計画する",
  plan_approval: "計画の承認",
  prepare_data: "データを用意する",
  acceptance: "受け入れテストを作って鍵をかける",
  waves: "wave ごとに作って確かめる",
  review: "最後の見直し",
  e2e: "E2E を流す",
  mutation: "Mutation を当てる",
  triage: "振り返る",
  fix_approval: "直す一覧の承認",
  fix: "直す",
  final_check: "最後の検査",
  report: "報告する",
  end: "終わり",
};

// The interrupt (budget, broken plan, sensitive, template switch, guard) is shown as staying in the stage it came from.
export const state = (v) => LABELS[v.st === "asking" ? v.ret : v.st];

const PHASE = {
  survey: "入口", ask_interview: "入口", interview: "入口", spec_approval: "入口",
  plan: "計画", plan_approval: "計画", prepare_data: "計画",
  acceptance: "作る", waves: "作る",
  review: "最後の段", e2e: "最後の段", mutation: "最後の段", triage: "最後の段",
  fix_approval: "直す", fix: "直す", final_check: "直す",
  report: "報告", end: "報告",
};
export const group = (v) => PHASE[v.st === "asking" ? v.ret : v.st];
export const colors = { 入口: "blue", 計画: "purple", 作る: "teal", 最後の段: "orange", 直す: "pink", 報告: "tan" };
export const title = "Atelier の既定のフロー（整理案）";

const STEPS = {
  SurveyDone: "事実の束ができた",
  StartInterview: "詰めると答えた",
  SkipInterview: "今の仕様で進めると答えた",
  InterviewDone: "問いが尽きた",
  ReviseSpec: "直してと言われた",
  ApproveSpec: "承認された",
  PlanDone: "PBI ができた",
  RevisePlan: "直してと言われた",
  ApprovePlan: "承認された",
  DataReady: "データがそろった",
  Locked: "鍵をかけた",
  WavesBuilt: "作れる PBI が尽きた",
  WavesNothing: "通った PBI が無いまま尽きた",
  WavesReplan: "計画を直すと答えた",
  ReviewDone: "見直しが返った",
  E2EDone: "E2E が終わった",
  MutationDone: "Mutation が終わった",
  Triaged: "仕分けた",
  ApproveFix: "直す一覧が承認された",
  NothingToFix: "直すものが無い",
  FixesBuilt: "直すグループを作り終えた",
  FinalDone: "検査が終わった（落ちたものは残りへ）",
  ReportWritten: "報告を書いた",
  Replan: "計画を直すと答えた",
};

// Interrupt and Resume stay in one chart state. Stop (to the report from any stage) is hidden.
export const step = (action) => (action === "Stop" ? null : STEPS[action] ?? null);
