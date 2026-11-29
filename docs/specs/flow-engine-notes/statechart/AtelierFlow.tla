---------------------------- MODULE AtelierFlow ----------------------------
\* The proposed default flow of Atelier after the engine / flow-definition split.
\* 29 states of flow.py become 17 stages; loops inside a stage (grill rounds, wave launches,
\* acceptance rebuilds, hidden cases, fix groups, OMM scan) are not drawn.
\* The 5 cross-cutting questions are one engine interrupt (asking).
EXTENDS Naturals

VARIABLES st, acc, mut, specOk, planOk, fixOk, needData, dataReady,
          nReview, nFix, nMut, finalStarted, ret, byAnswer

vars == <<st, acc, mut, specOk, planOk, fixOk, needData, dataReady,
          nReview, nFix, nMut, finalStarted, ret, byAnswer>>

Stages == {"survey", "ask_interview", "interview", "spec_approval", "plan", "plan_approval",
           "prepare_data", "acceptance", "waves", "review", "e2e", "mutation", "triage",
           "fix_approval", "fix", "final_check", "report", "end", "asking"}

\* Stages a broken plan can be rebuilt from (REPLAN_FROM).
ReplanFrom == {"waves"}

Init ==
  /\ st = "survey"
  /\ acc \in BOOLEAN
  /\ mut \in BOOLEAN
  /\ specOk = FALSE /\ planOk = FALSE /\ fixOk = FALSE
  /\ needData = FALSE /\ dataReady = FALSE
  /\ nReview = 0 /\ nFix = 0 /\ nMut = 0
  /\ finalStarted = FALSE
  /\ ret = "none"
  /\ byAnswer = FALSE

\* Move to stage s. ans: the outcome came from the user's answer.
\* Entering a stage that gives an artifact takes that artifact's approval off (interview -> spec, plan -> plan).
Move(s, ans, sp, pl, fx, nd, dr) ==
  /\ st' = s
  /\ byAnswer' = ans
  /\ specOk' = (IF s = "interview" THEN FALSE ELSE sp)
  /\ planOk' = (IF s = "plan" THEN FALSE ELSE pl)
  /\ fixOk' = fx
  /\ needData' = nd
  /\ dataReady' = (IF s = "plan" THEN FALSE ELSE dr)
  /\ nReview' = nReview + (IF s = "review" THEN 1 ELSE 0)
  /\ nFix' = nFix + (IF s = "fix" THEN 1 ELSE 0)
  /\ nMut' = nMut + (IF s = "mutation" THEN 1 ELSE 0)
  /\ finalStarted' = (finalStarted \/ s = "final_check")
  /\ ret' = "none"
  /\ UNCHANGED <<acc, mut>>

Go(s, ans) == Move(s, ans, specOk, planOk, fixOk, needData, dataReady)

SurveyDone      == st = "survey" /\ Go("ask_interview", FALSE)
StartInterview  == st = "ask_interview" /\ Go("interview", TRUE)
SkipInterview   == st = "ask_interview" /\ Move("plan", TRUE, TRUE, planOk, fixOk, needData, dataReady)
InterviewDone   == st = "interview" /\ Go("spec_approval", FALSE)
ReviseSpec      == st = "spec_approval" /\ Go("interview", TRUE)
ApproveSpec     == st = "spec_approval" /\ Move("plan", TRUE, TRUE, planOk, fixOk, needData, dataReady)
PlanDone        == st = "plan" /\ Go("plan_approval", FALSE)
RevisePlan      == st = "plan_approval" /\ Go("plan", TRUE)
ApprovePlan     ==
  /\ st = "plan_approval"
  /\ \/ Move("prepare_data", TRUE, specOk, TRUE, fixOk, TRUE, FALSE)
     \/ (acc /\ Move("acceptance", TRUE, specOk, TRUE, fixOk, FALSE, FALSE))
     \/ (~acc /\ Move("waves", TRUE, specOk, TRUE, fixOk, FALSE, FALSE))
DataReady       ==
  /\ st = "prepare_data"
  /\ \/ (acc /\ Move("acceptance", FALSE, specOk, planOk, fixOk, needData, TRUE))
     \/ (~acc /\ Move("waves", FALSE, specOk, planOk, fixOk, needData, TRUE))
Locked          == st = "acceptance" /\ Go("waves", FALSE)
WavesBuilt      == st = "waves" /\ Go("review", FALSE)
WavesNothing    == st = "waves" /\ Go("report", FALSE)
\* A worker stopped its PBI and the user chose to fix the plan.
WavesReplan     == st = "waves" /\ specOk /\ Go("plan", TRUE)
ReviewDone      == st = "review" /\ Go("e2e", FALSE)
E2EDone         ==
  /\ st = "e2e"
  /\ \/ (mut /\ Go("mutation", FALSE))
     \/ (~mut /\ Go("triage", FALSE))
MutationDone    == st = "mutation" /\ Go("triage", FALSE)
Triaged         == st = "triage" /\ Go("fix_approval", FALSE)
ApproveFix      == st = "fix_approval" /\ Move("fix", TRUE, specOk, planOk, TRUE, needData, dataReady)
NothingToFix    == st = "fix_approval" /\ Go("report", TRUE)
FixesBuilt      == st = "fix" /\ Go("final_check", FALSE)
FinalDone       == st = "final_check" /\ Go("report", FALSE)
ReportWritten   == st = "report" /\ Go("end", FALSE)

\* Engine interrupt: budget, broken plan, sensitive, template switch, guard.
Interrupt ==
  /\ st \notin {"asking", "report", "end"}
  /\ st' = "asking"
  /\ ret' = st
  /\ UNCHANGED <<acc, mut, specOk, planOk, fixOk, needData, dataReady,
                 nReview, nFix, nMut, finalStarted, byAnswer>>
Resume ==
  /\ st = "asking"
  /\ st' = ret
  /\ ret' = "none"
  /\ byAnswer' = TRUE
  /\ UNCHANGED <<acc, mut, specOk, planOk, fixOk, needData, dataReady,
                 nReview, nFix, nMut, finalStarted>>
Stop   == st = "asking" /\ Go("report", TRUE)
Replan == st = "asking" /\ ret \in ReplanFrom /\ specOk /\ Go("plan", TRUE)

Done == st = "end" /\ UNCHANGED vars

Next ==
  \/ SurveyDone \/ StartInterview \/ SkipInterview \/ InterviewDone \/ ReviseSpec \/ ApproveSpec
  \/ PlanDone \/ RevisePlan \/ ApprovePlan \/ DataReady \/ Locked
  \/ WavesBuilt \/ WavesNothing \/ WavesReplan
  \/ ReviewDone \/ E2EDone \/ MutationDone \/ Triaged \/ ApproveFix \/ NothingToFix
  \/ FixesBuilt \/ FinalDone \/ ReportWritten
  \/ Interrupt \/ Resume \/ Stop \/ Replan
  \/ Done

Spec == Init /\ [][Next]_vars

TypeOK == st \in Stages

\* Engine rules (stage kinds declare the approvals they need; the planner comes back only on an answer).
PlanWithoutSpec     == st = "plan" => specOk
BuildWithoutPlan    == st \in {"acceptance", "waves"} => planOk
FixWithoutList      == st = "fix" => fixOk
ReturnWithoutAsking == st = "plan" => byAnswer
BuildBeforeData     == st \in {"acceptance", "waves"} => (~needData \/ dataReady)
\* Flow rules (written in the flow definition).
SecondReview        == nReview <= 1
SecondFixStage      == nFix <= 1
SecondMutation      == nMut <= 1
FixAfterFinalCheck  == st = "fix" => ~finalStarted
AcceptanceWithoutToggle == st = "acceptance" => acc
MutationWithoutToggle   == st = "mutation" => mut
=============================================================================
