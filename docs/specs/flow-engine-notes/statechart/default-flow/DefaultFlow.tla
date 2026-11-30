---------------------------- MODULE DefaultFlow ----------------------------
\* The default flow definition (flows/default.json) as agreed in grill round 2:
\* the 24 states of flow.py that are not cross-cutting, plus "locking" cut out of building's entry.
\* Loops inside a stage kind (grill rounds, worker returns, hidden cases, fix groups) are not drawn.
\* The 5 cross-cutting questions are one engine interrupt ("asking").
EXTENDS Naturals

VARIABLES st, acc, mut, specOk, planOk, fixOk, needData, dataReady, locked,
          ommAsked, nReview, nFix, nMut, finalStarted, ret, replanOk

vars == <<st, acc, mut, specOk, planOk, fixOk, needData, dataReady, locked,
          ommAsked, nReview, nFix, nMut, finalStarted, ret, replanOk>>

Stages == {"surveying", "asking_omm", "scanning_omm", "asking_interview", "interviewing",
           "awaiting_spec_approval", "planning", "awaiting_plan_approval", "preparing_data",
           "building_acceptance", "checking_red", "reviewing_acceptance", "locking",
           "building", "checking", "asking_plan_return", "reviewing", "running_e2e",
           "running_mutation", "triaging", "awaiting_fix_approval", "fixing", "final_checking",
           "reporting", "done", "asking"}

\* The interrupt's "fix the plan" is offered only from these stages (REPLAN_FROM).
ReplanFrom == {"building", "checking"}

Init ==
  /\ st = "surveying"
  /\ acc \in BOOLEAN
  /\ mut \in BOOLEAN
  /\ specOk = FALSE /\ planOk = FALSE /\ fixOk = FALSE
  /\ needData = FALSE /\ dataReady = FALSE /\ locked = FALSE
  /\ ommAsked = FALSE
  /\ nReview = 0 /\ nFix = 0 /\ nMut = 0
  /\ finalStarted = FALSE
  /\ ret = "none"
  /\ replanOk = FALSE

\* Move to stage s.
\*   rp: the outcome is one its kind declares as "the user decided to (re)write the plan".
\*   sp, pl, fx: approvals after the move; nd: whether the approved plan needs outside data.
\* Entering a stage that gives an artifact takes off that artifact and what is made from it:
\* interviewing -> the spec's approval; planning -> the plan's approval, the data and the lock.
Move(s, rp, sp, pl, fx, nd) ==
  /\ st' = s
  /\ replanOk' = rp
  /\ specOk' = (IF s = "interviewing" THEN FALSE ELSE sp)
  /\ planOk' = (IF s = "planning" THEN FALSE ELSE pl)
  /\ fixOk' = fx
  /\ needData' = nd
  /\ dataReady' = (IF s = "planning" THEN FALSE ELSE IF s = "preparing_data" THEN TRUE ELSE dataReady)
  /\ locked' = (IF s = "planning" THEN FALSE ELSE IF s = "locking" THEN TRUE ELSE locked)
  /\ nReview' = nReview + (IF s = "reviewing" THEN 1 ELSE 0)
  /\ nFix' = nFix + (IF s = "fixing" THEN 1 ELSE 0)
  /\ nMut' = nMut + (IF s = "running_mutation" THEN 1 ELSE 0)
  /\ finalStarted' = (finalStarted \/ s = "final_checking")
  /\ ret' = "none"
  /\ ommAsked' = (ommAsked \/ s = "asking_omm")
  /\ UNCHANGED <<acc, mut>>

Go(s) == Move(s, FALSE, specOk, planOk, fixOk, needData)
Replan(s) == Move(s, TRUE, specOk, planOk, fixOk, needData)

\* Surveying, with the OMM question asked at most once.
OmmMissing     == st = "surveying" /\ ~ommAsked /\ Go("asking_omm")
SurveyDone     == st = "surveying" /\ Go("asking_interview")
OmmScan        == st = "asking_omm" /\ Go("scanning_omm")
OmmSkip        == st = "asking_omm" /\ Go("surveying")
OmmScanned     == st = "scanning_omm" /\ Go("surveying")
StartInterview == st = "asking_interview" /\ Go("interviewing")
SkipInterview  == st = "asking_interview" /\ Move("planning", TRUE, TRUE, planOk, fixOk, needData)
InterviewDone  == st = "interviewing" /\ Go("awaiting_spec_approval")
ReviseSpec     == st = "awaiting_spec_approval" /\ Go("interviewing")
SpecApproved   == st = "awaiting_spec_approval" /\ Move("planning", TRUE, TRUE, planOk, fixOk, needData)
PlanDone       == st = "planning" /\ Go("awaiting_plan_approval")
RevisePlan     == st = "awaiting_plan_approval" /\ Replan("planning")
PlanApproved   ==
  /\ st = "awaiting_plan_approval"
  /\ \/ Move("preparing_data", FALSE, specOk, TRUE, fixOk, TRUE)
     \/ (acc /\ Move("building_acceptance", FALSE, specOk, TRUE, fixOk, FALSE))
     \/ (~acc /\ Move("building", FALSE, specOk, TRUE, fixOk, FALSE))
DataReady      ==
  /\ st = "preparing_data"
  /\ \/ (acc /\ Go("building_acceptance"))
     \/ (~acc /\ Go("building"))
AcceptanceBuilt == st = "building_acceptance" /\ Go("checking_red")
RedRebuild      == st = "checking_red" /\ Go("building_acceptance")
RedDoneReview   == st = "checking_red" /\ Go("reviewing_acceptance")
RedDoneLock     == st = "checking_red" /\ Go("locking")
AcceptanceRebuild  == st = "reviewing_acceptance" /\ Go("building_acceptance")
AcceptanceReviewed == st = "reviewing_acceptance" /\ Go("locking")
LockDone        == st = "locking" /\ Go("building")
WaveBuilt       == st = "building" /\ Go("checking")
NothingReview   == st = "building" /\ Go("reviewing")
NothingReport   == st = "building" /\ Go("reporting")
WorkerStopped   == st = "building" /\ Go("asking_plan_return")
ReturnContinue  ==
  /\ st = "asking_plan_return"
  /\ \/ Go("checking")
     \/ Go("building")
ReturnReplan    == st = "asking_plan_return" /\ specOk /\ Replan("planning")
WaveNext        == st = "checking" /\ Go("building")
WavesDone       == st = "checking" /\ Go("reviewing")
ReviewReturned  == st = "reviewing" /\ Go("running_e2e")
E2EDone         ==
  /\ st = "running_e2e"
  /\ \/ (mut /\ Go("running_mutation"))
     \/ (~mut /\ Go("triaging"))
MutationDone    == st = "running_mutation" /\ Go("triaging")
Triaged         == st = "triaging" /\ Go("awaiting_fix_approval")
FixApproved     == st = "awaiting_fix_approval" /\ Move("fixing", FALSE, specOk, planOk, TRUE, needData)
NothingToFix    == st = "awaiting_fix_approval" /\ Go("reporting")
FixesBuilt      == st = "fixing" /\ Go("final_checking")
FinalDone       == st = "final_checking" /\ Go("reporting")
ReportWritten   == st = "reporting" /\ Go("done")

\* Engine interrupt: budget, broken plan, sensitive, template switch, guard.
Interrupt ==
  /\ st \notin {"asking", "reporting", "done"}
  /\ st' = "asking"
  /\ ret' = st
  /\ UNCHANGED <<acc, mut, specOk, planOk, fixOk, needData, dataReady, locked, ommAsked,
                 nReview, nFix, nMut, finalStarted, replanOk>>
\* "Go on" goes back to the same stage. It is not an entry: the way the stage was entered stays as it was,
\* and it never enters a stage anew (ret is the stage the interrupt left).
Resume ==
  /\ st = "asking"
  /\ st' = ret
  /\ ret' = "none"
  /\ UNCHANGED <<acc, mut, specOk, planOk, fixOk, needData, dataReady, locked, ommAsked,
                 nReview, nFix, nMut, finalStarted, replanOk>>
Stop            == st = "asking" /\ Go("reporting")
InterruptReplan == st = "asking" /\ ret \in ReplanFrom /\ specOk /\ Replan("planning")

Done == st = "done" /\ UNCHANGED vars

Next ==
  \/ OmmMissing \/ SurveyDone \/ OmmScan \/ OmmSkip \/ OmmScanned
  \/ StartInterview \/ SkipInterview \/ InterviewDone \/ ReviseSpec \/ SpecApproved
  \/ PlanDone \/ RevisePlan \/ PlanApproved \/ DataReady
  \/ AcceptanceBuilt \/ RedRebuild \/ RedDoneReview \/ RedDoneLock
  \/ AcceptanceRebuild \/ AcceptanceReviewed \/ LockDone
  \/ WaveBuilt \/ NothingReview \/ NothingReport \/ WorkerStopped \/ ReturnContinue \/ ReturnReplan
  \/ WaveNext \/ WavesDone
  \/ ReviewReturned \/ E2EDone \/ MutationDone \/ Triaged \/ FixApproved \/ NothingToFix
  \/ FixesBuilt \/ FinalDone \/ ReportWritten
  \/ Interrupt \/ Resume \/ Stop \/ InterruptReplan
  \/ Done

Spec == Init /\ [][Next]_vars

TypeOK == st \in Stages

\* Engine rules: declared by stage kinds, not removable from a flow definition.
PlanWithoutSpec     == st = "planning" => specOk
BuildWithoutPlan    == st \in {"building_acceptance", "building"} => planOk
FixWithoutList      == st = "fixing" => fixOk
ReturnWithoutAsking == st = "planning" => replanOk
BuildBeforeData     == st \in {"building_acceptance", "building"} => (~needData \/ dataReady)
BuildBeforeLock     == st = "building" => (~acc \/ locked)
AcceptanceWithoutToggle == st \in {"building_acceptance", "checking_red", "reviewing_acceptance", "locking"} => acc
MutationWithoutToggle   == st = "running_mutation" => mut
\* Flow rules: written in the flow definition (max_entries, not_after).
SecondReview        == nReview <= 1
SecondFixStage      == nFix <= 1
SecondMutation      == nMut <= 1
FixAfterFinalCheck  == st = "fixing" => ~finalStarted
=============================================================================
