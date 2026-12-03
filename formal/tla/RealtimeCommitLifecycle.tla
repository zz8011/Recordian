---------------------- MODULE RealtimeCommitLifecycle ----------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's Realtime ASR + Continuous      *)
(* Dictation + Fcitx5 Composition Session + Postprocess Pipeline commit    *)
(* lifecycle.                                                              *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/realtime_asr.py                                       *)
(*   - src/recordian/continuous_dictation.py                               *)
(*   - src/recordian/postprocess_pipeline.py                               *)
(*   - src/recordian/linux_commit.py (FcitxStreamingSession)               *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    mode,                   \* "short" | "continuous"
    step,                   \* "init" | "streaming" | "worker_done" | "pipeline_done"
    imeState,               \* "none" | "open" | "refused" | "stale" | "uncertain_err" | "committed" | "cancelled" | "released"
    preeditVisible,         \* TRUE while fcitx preedit is showing in target app
    segmentsCommitted,      \* 0..2 committed continuous prefix segments
    cancelSet,              \* controller cancel_event.is_set()
    compositionStarted,     \* irreversible: worker.composition_started
    compositionRefused,     \* irreversible: worker.composition_refused
    workerOutcome,          \* "" | "committed" | "suppressed" | "stale" | "uncertain" | "cancelled" | "released_for_refine"
    commitInfoOutcome,      \* "" | "committed" | "suppressed" | "stale" | "uncertain" | "cancelled" | "released_for_refine"
    recoveryTextPreserved,  \* commit_info["recovery_text"] preserved for stale/uncertain
    fallbackCommitted,      \* postprocess executed a plain CommitText/clipboard fallback
    finalCommits            \* 0..2 count of full-utterance final commits (must be <= 1)

vars == <<
    mode, step, imeState, preeditVisible, segmentsCommitted, cancelSet,
    compositionStarted, compositionRefused, workerOutcome, commitInfoOutcome,
    recoveryTextPreserved, fallbackCommitted, finalCommits
>>

Outcomes == {"", "committed", "suppressed", "stale", "uncertain", "cancelled", "released_for_refine"}

TypeOK ==
    /\ mode \in {"short", "continuous"}
    /\ step \in {"init", "streaming", "worker_done", "pipeline_done"}
    /\ imeState \in {"none", "open", "refused", "stale", "uncertain_err", "committed", "cancelled", "released"}
    /\ preeditVisible \in BOOLEAN
    /\ segmentsCommitted \in 0..2
    /\ cancelSet \in BOOLEAN
    /\ compositionStarted \in BOOLEAN
    /\ compositionRefused \in BOOLEAN
    /\ workerOutcome \in Outcomes
    /\ commitInfoOutcome \in Outcomes
    /\ recoveryTextPreserved \in BOOLEAN
    /\ fallbackCommitted \in BOOLEAN
    /\ finalCommits \in 0..2

Init ==
    /\ mode \in {"short", "continuous"}
    /\ step = "init"
    /\ imeState = "none"
    /\ preeditVisible = FALSE
    /\ segmentsCommitted = 0
    /\ cancelSet = FALSE
    /\ compositionStarted = FALSE
    /\ compositionRefused = FALSE
    /\ workerOutcome = ""
    /\ commitInfoOutcome = ""
    /\ recoveryTextPreserved = FALSE
    /\ fallbackCommitted = FALSE
    /\ finalCommits = 0

-----------------------------------------------------------------------------
\* 1. Begin composition session on Fcitx5 (realtime_asr.py:480-520, continuous_dictation.py)
OpenCompositionSuccess ==
    /\ step = "init"
    /\ step' = "streaming"
    /\ imeState' = "open"
    /\ compositionStarted' = TRUE
    /\ UNCHANGED <<mode, preeditVisible, segmentsCommitted, cancelSet, compositionRefused,
                   workerOutcome, commitInfoOutcome, recoveryTextPreserved, fallbackCommitted, finalCommits>>

OpenCompositionUnsupported ==
    /\ step = "init"
    /\ mode = "short"  \* continuous mode requires composition session
    /\ step' = "streaming"
    /\ imeState' = "none"
    /\ UNCHANGED <<mode, preeditVisible, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, workerOutcome, commitInfoOutcome, recoveryTextPreserved,
                   fallbackCommitted, finalCommits>>

OpenCompositionRefused ==
    /\ step = "init"
    /\ mode = "short"
    /\ step' = "streaming"
    /\ imeState' = "refused"
    /\ compositionRefused' = TRUE
    /\ workerOutcome' = "suppressed"
    /\ commitInfoOutcome' = "suppressed"
    /\ UNCHANGED <<mode, preeditVisible, segmentsCommitted, cancelSet, compositionStarted,
                   recoveryTextPreserved, fallbackCommitted, finalCommits>>

\* 2. Streaming partial updates preedit
UpdatePreeditOk ==
    /\ step = "streaming"
    /\ imeState = "open"
    /\ preeditVisible' = TRUE
    /\ UNCHANGED <<mode, step, imeState, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, workerOutcome, commitInfoOutcome, recoveryTextPreserved,
                   fallbackCommitted, finalCommits>>

UpdatePreeditStale ==
    /\ step = "streaming"
    /\ imeState = "open"
    /\ imeState' = "stale"
    /\ preeditVisible' = FALSE  \* addon invalidated session & cleared/committed preedit
    /\ UNCHANGED <<mode, step, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, workerOutcome, commitInfoOutcome, recoveryTextPreserved,
                   fallbackCommitted, finalCommits>>

\* 3. Continuous mode segment commit (continuous_dictation.py:154-260, linux_commit.py:310-405)
ContinuousCommitSegmentOk ==
    /\ step = "streaming"
    /\ mode = "continuous"
    /\ imeState = "open"
    /\ segmentsCommitted < 2
    /\ segmentsCommitted' = segmentsCommitted + 1
    /\ preeditVisible' = FALSE
    /\ UNCHANGED <<mode, step, imeState, cancelSet, compositionStarted, compositionRefused,
                   workerOutcome, commitInfoOutcome, recoveryTextPreserved, fallbackCommitted, finalCommits>>

ContinuousCommitSegmentUncertain ==
    /\ step = "streaming"
    /\ mode = "continuous"
    /\ imeState = "open"
    /\ imeState' = "uncertain_err"
    /\ preeditVisible' = FALSE  \* linux_commit.py sends best-effort CancelSession on uncertain
    /\ IF cancelSet /\ ~FixEnabled
       THEN \* Pre-fix bug (continuous_dictation.py:157): cancel_event overwrites "uncertain" with "cancelled"
            \* and wipes out recovery_text!
            /\ step' = "worker_done"
            /\ workerOutcome' = "cancelled"
            /\ commitInfoOutcome' = "cancelled"
            /\ recoveryTextPreserved' = FALSE
       ELSE \* Fixed: "uncertain" (like "stale") is never downgraded to "cancelled"; recovery_text preserved
            /\ step' = "worker_done"
            /\ workerOutcome' = "uncertain"
            /\ commitInfoOutcome' = "uncertain"
            /\ recoveryTextPreserved' = TRUE
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, fallbackCommitted, finalCommits>>

ContinuousCommitSegmentStale ==
    /\ step = "streaming"
    /\ mode = "continuous"
    /\ imeState = "open"
    /\ imeState' = "stale"
    /\ preeditVisible' = FALSE
    /\ step' = "worker_done"
    /\ workerOutcome' = "stale"
    /\ commitInfoOutcome' = "stale"
    /\ recoveryTextPreserved' = TRUE
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, fallbackCommitted, finalCommits>>

\* 4. Controller sets cancel_event (timeout / exit / stop abort)
ControllerCancel ==
    /\ step = "streaming"
    /\ ~cancelSet
    /\ cancelSet' = TRUE
    /\ UNCHANGED <<mode, step, imeState, preeditVisible, segmentsCommitted,
                   compositionStarted, compositionRefused, workerOutcome,
                   commitInfoOutcome, recoveryTextPreserved, fallbackCommitted, finalCommits>>

\* 5. Worker exits due to cancel_event or stale (realtime_asr.py:741-771)
WorkerExitCancelOrStale ==
    /\ step = "streaming"
    /\ (cancelSet \/ imeState = "stale")
    /\ step' = "worker_done"
    /\ preeditVisible' = FALSE
    /\ imeState' = IF imeState = "open" THEN "cancelled" ELSE imeState
    /\ IF imeState = "stale"
       THEN /\ workerOutcome' = "stale"
            /\ commitInfoOutcome' = "stale"
            /\ recoveryTextPreserved' = TRUE
       ELSE IF compositionRefused
            THEN IF FixEnabled
                 THEN \* Fixed: preserve "suppressed" outcome & commit_info set on CompositionRefusedError
                      /\ workerOutcome' = "suppressed"
                      /\ commitInfoOutcome' = "suppressed"
                      /\ recoveryTextPreserved' = FALSE
                 ELSE \* Pre-fix bug (realtime_asr.py:760-770): overwrites worker.outcome="cancelled"
                      \* while leaving worker.commit_info["outcome"]="suppressed"!
                      /\ workerOutcome' = "cancelled"
                      /\ commitInfoOutcome' = "suppressed"
                      /\ recoveryTextPreserved' = FALSE
            ELSE /\ workerOutcome' = "cancelled"
                 /\ commitInfoOutcome' = "cancelled"
                 /\ recoveryTextPreserved' = FALSE
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, fallbackCommitted, finalCommits>>

\* 6. Normal finish: CommitSession ok / uncertain / stale / released_for_refine / refused / no_session
WorkerFinishCommitOk ==
    /\ step = "streaming"
    /\ ~cancelSet
    /\ imeState = "open"
    /\ step' = "worker_done"
    /\ imeState' = "committed"
    /\ preeditVisible' = FALSE
    /\ workerOutcome' = "committed"
    /\ commitInfoOutcome' = "committed"
    /\ finalCommits' = finalCommits + 1
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, recoveryTextPreserved, fallbackCommitted>>

WorkerFinishCommitUncertain ==
    /\ step = "streaming"
    /\ ~cancelSet
    /\ imeState = "open"
    /\ step' = "worker_done"
    /\ imeState' = "uncertain_err"
    /\ preeditVisible' = FALSE
    /\ workerOutcome' = "uncertain"
    /\ commitInfoOutcome' = "uncertain"
    /\ recoveryTextPreserved' = TRUE
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, fallbackCommitted, finalCommits>>

WorkerFinishReleaseForRefine ==
    /\ step = "streaming"
    /\ ~cancelSet
    /\ mode = "short"
    /\ segmentsCommitted = 0
    /\ imeState = "open"
    /\ step' = "worker_done"
    /\ imeState' = "released"
    /\ preeditVisible' = TRUE  \* session stays open and carried to postprocess_pipeline
    /\ workerOutcome' = "released_for_refine"
    /\ commitInfoOutcome' = "released_for_refine"
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, recoveryTextPreserved, fallbackCommitted, finalCommits>>

WorkerFinishNoSessionOrRefused ==
    /\ step = "streaming"
    /\ ~cancelSet
    /\ imeState \in {"none", "refused"}
    /\ step' = "worker_done"
    /\ IF compositionRefused
       THEN /\ workerOutcome' = "suppressed"
            /\ commitInfoOutcome' = "suppressed"
       ELSE /\ workerOutcome' = ""
            /\ commitInfoOutcome' = ""
    /\ UNCHANGED <<mode, imeState, preeditVisible, segmentsCommitted, cancelSet,
                   compositionStarted, compositionRefused, recoveryTextPreserved,
                   fallbackCommitted, finalCommits>>

\* 7. Postprocess pipeline runs (postprocess_pipeline.py:1553-1630, recording_controller.py:1108-1117)
PipelineFinalize ==
    /\ step = "worker_done"
    /\ step' = "pipeline_done"
    /\ preeditVisible' = FALSE  \* either committed or cancelled defensively
    /\ IF commitInfoOutcome = "committed"
       THEN \* Already committed by realtime worker — no second commit!
            /\ UNCHANGED <<imeState, fallbackCommitted, finalCommits>>
       ELSE IF commitInfoOutcome = "released_for_refine"
            THEN \* Commit refined text through the carried FcitxStreamingSession (at most once)
                 /\ imeState' = "committed"
                 /\ finalCommits' = finalCommits + 1
                 /\ UNCHANGED <<fallbackCommitted>>
            ELSE IF commitInfoOutcome \in {"stale", "uncertain", "cancelled", "suppressed"}
                    \/ compositionStarted \/ compositionRefused \/ segmentsCommitted > 0
                 THEN \* Fallback SUPPRESSED! Never write to a potentially changed focus.
                      /\ UNCHANGED <<imeState, fallbackCommitted, finalCommits>>
                 ELSE \* Plain fallback commit (composition was never supported/opened/refused)
                      /\ fallbackCommitted' = TRUE
                      /\ finalCommits' = finalCommits + 1
                      /\ UNCHANGED <<imeState>>
    /\ UNCHANGED <<mode, segmentsCommitted, cancelSet, compositionStarted,
                   compositionRefused, workerOutcome, commitInfoOutcome, recoveryTextPreserved>>

StutterDone ==
    /\ step = "pipeline_done"
    /\ UNCHANGED vars

Next ==
    \/ OpenCompositionSuccess
    \/ OpenCompositionUnsupported
    \/ OpenCompositionRefused
    \/ UpdatePreeditOk
    \/ UpdatePreeditStale
    \/ ContinuousCommitSegmentOk
    \/ ContinuousCommitSegmentUncertain
    \/ ContinuousCommitSegmentStale
    \/ ControllerCancel
    \/ WorkerExitCancelOrStale
    \/ WorkerFinishCommitOk
    \/ WorkerFinishCommitUncertain
    \/ WorkerFinishReleaseForRefine
    \/ WorkerFinishNoSessionOrRefused
    \/ PipelineFinalize
    \/ StutterDone

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(OpenCompositionSuccess \/ OpenCompositionUnsupported \/ OpenCompositionRefused)
    /\ WF_vars(WorkerExitCancelOrStale \/ WorkerFinishCommitOk \/ WorkerFinishCommitUncertain
               \/ WorkerFinishReleaseForRefine \/ WorkerFinishNoSessionOrRefused)
    /\ WF_vars(PipelineFinalize)

-----------------------------------------------------------------------------
\* Safety Invariants

AtMostOnceFinalCommit == finalCommits <= 1

NoFallbackAfterCompositionOrRefusal ==
    (compositionStarted \/ compositionRefused \/ segmentsCommitted > 0) => ~fallbackCommitted

NoDanglingPreeditOnPipelineDone ==
    step = "pipeline_done" => ~preeditVisible

OutcomeMatchesCommitInfo ==
    (step \in {"worker_done", "pipeline_done"} /\ commitInfoOutcome # "") =>
        workerOutcome = commitInfoOutcome

UncertainNeverOverwrittenByCancel ==
    (imeState = "uncertain_err" /\ step \in {"worker_done", "pipeline_done"}) =>
        (workerOutcome = "uncertain" /\ commitInfoOutcome = "uncertain" /\ recoveryTextPreserved)

\* Liveness: every session reaches pipeline_done with clean preedit
EventuallyPipelineDone == <>(step = "pipeline_done" /\ ~preeditVisible)

=============================================================================
