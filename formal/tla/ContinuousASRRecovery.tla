----------------------- MODULE ContinuousASRRecovery -----------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's mid-stream ASR recovery and     *)
(* bounded retry state machine across continuous_dictation.py and          *)
(* confucius_streaming_server.py.                                          *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/continuous_dictation.py (_open_asr, _push,            *)
(*     _finish_asr, _recover_mid_stream_asr, _rotate)                      *)
(*   - server/confucius_streaming_server.py (_Utf8SafeGenerateProxy)       *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    phase,                   \* "streaming" | "done_ok" | "done_cancelled" | "done_uncertain"
    socketState,             \* "closed" | "open"
    pendingFrames,           \* 0..2 captured PCM chunks awaiting enqueue
    heldHasPartial,          \* TRUE when held_raw holds preserved uncommitted partial
    partialBuffered,         \* TRUE when current socket emitted segment_raw_partial
    consecutiveFailures,     \* 0..3 consecutive mid-stream recovery count (budget = 2)
    cancelSet,               \* controller cancel_event.is_set()
    eof,                     \* capture reader hit EOF
    busyEncountered,         \* permanent ConfuciusBusyRejected occurred
    lostPartial,             \* TRUE if segment_raw_partial was dropped on failure
    danglingSocketOnAbort,   \* TRUE if aborted leaving socket open
    recoveredWhileCancelled  \* TRUE if recovery ran despite cancelSet

vars == <<phase, socketState, pendingFrames, heldHasPartial, partialBuffered,
          consecutiveFailures, cancelSet, eof, busyEncountered, lostPartial,
          danglingSocketOnAbort, recoveredWhileCancelled>>

TypeOK ==
    /\ phase \in {"streaming", "done_ok", "done_cancelled", "done_uncertain"}
    /\ socketState \in {"closed", "open"}
    /\ pendingFrames \in 0..2
    /\ heldHasPartial \in BOOLEAN
    /\ partialBuffered \in BOOLEAN
    /\ consecutiveFailures \in 0..3
    /\ cancelSet \in BOOLEAN
    /\ eof \in BOOLEAN
    /\ busyEncountered \in BOOLEAN
    /\ lostPartial \in BOOLEAN
    /\ danglingSocketOnAbort \in BOOLEAN
    /\ recoveredWhileCancelled \in BOOLEAN

Init ==
    /\ phase = "streaming"
    /\ socketState = "closed"
    /\ pendingFrames = 0
    /\ heldHasPartial = FALSE
    /\ partialBuffered = FALSE
    /\ consecutiveFailures = 0
    /\ cancelSet = FALSE
    /\ eof = FALSE
    /\ busyEncountered = FALSE
    /\ lostPartial = FALSE
    /\ danglingSocketOnAbort = FALSE
    /\ recoveredWhileCancelled = FALSE

ReceiveAudio ==
    /\ phase = "streaming"
    /\ ~eof
    /\ ~cancelSet
    /\ pendingFrames < 2
    /\ pendingFrames' = pendingFrames + 1
    /\ UNCHANGED <<phase, socketState, heldHasPartial, partialBuffered,
                   consecutiveFailures, cancelSet, eof, busyEncountered,
                   lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>

OpenSocket ==
    /\ phase = "streaming"
    /\ socketState = "closed"
    /\ pendingFrames > 0
    /\ ~cancelSet
    /\ socketState' = "open"
    /\ UNCHANGED <<phase, pendingFrames, heldHasPartial, partialBuffered,
                   consecutiveFailures, cancelSet, eof, busyEncountered,
                   lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>

PushSuccess ==
    /\ phase = "streaming"
    /\ socketState = "open"
    /\ pendingFrames > 0
    /\ ~cancelSet
    /\ pendingFrames' = pendingFrames - 1
    /\ consecutiveFailures' = 0
    /\ \E gotPartial \in {FALSE, TRUE} :
           partialBuffered' = (partialBuffered \/ gotPartial)
    /\ UNCHANGED <<phase, socketState, heldHasPartial, cancelSet, eof,
                   busyEncountered, lostPartial, danglingSocketOnAbort,
                   recoveredWhileCancelled>>

PushTransientDrop ==
    /\ phase = "streaming"
    /\ socketState = "open"
    /\ pendingFrames > 0
    /\ IF FixEnabled
       THEN IF cancelSet
            THEN /\ phase' = "done_cancelled"
                 /\ socketState' = "closed"
                 /\ heldHasPartial' = (heldHasPartial \/ partialBuffered)
                 /\ partialBuffered' = FALSE
                 /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                                busyEncountered, lostPartial, danglingSocketOnAbort,
                                recoveredWhileCancelled>>
            ELSE IF ~(eof /\ pendingFrames = 0) /\ consecutiveFailures < 2
                 THEN \* Recover mid-stream: close dead socket, fold partial into held_raw, re-offer pending frame
                      /\ socketState' = "closed"
                      /\ consecutiveFailures' = consecutiveFailures + 1
                      /\ heldHasPartial' = (heldHasPartial \/ partialBuffered)
                      /\ partialBuffered' = FALSE
                      /\ UNCHANGED <<phase, pendingFrames, cancelSet, eof, busyEncountered,
                                     lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>
                 ELSE /\ phase' = "done_uncertain"
                      /\ socketState' = "closed"
                      /\ heldHasPartial' = (heldHasPartial \/ partialBuffered)
                      /\ partialBuffered' = FALSE
                      /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                                     busyEncountered, lostPartial, danglingSocketOnAbort,
                                     recoveredWhileCancelled>>
       ELSE \* Pre-fix: no cancel guard on transient drop, and abort drops partial
            /\ IF cancelSet
               THEN /\ socketState' = "closed"
                    /\ recoveredWhileCancelled' = TRUE
                    /\ UNCHANGED <<phase, pendingFrames, heldHasPartial, partialBuffered,
                                   consecutiveFailures, cancelSet, eof, busyEncountered,
                                   lostPartial, danglingSocketOnAbort>>
               ELSE /\ phase' = "done_uncertain"
                    /\ socketState' = "closed"
                    /\ lostPartial' = (lostPartial \/ partialBuffered)
                    /\ UNCHANGED <<pendingFrames, heldHasPartial, partialBuffered,
                                   consecutiveFailures, cancelSet, eof, busyEncountered,
                                   danglingSocketOnAbort, recoveredWhileCancelled>>

FinishTransientError ==
    /\ phase = "streaming"
    /\ socketState = "open"
    /\ IF FixEnabled
       THEN /\ socketState' = "closed"
            /\ heldHasPartial' = (heldHasPartial \/ partialBuffered)
            /\ partialBuffered' = FALSE
            /\ IF cancelSet
               THEN /\ phase' = "done_cancelled"
                    /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                                   busyEncountered, lostPartial, danglingSocketOnAbort,
                                   recoveredWhileCancelled>>
               ELSE IF ~eof /\ consecutiveFailures < 2
                    THEN /\ consecutiveFailures' = consecutiveFailures + 1
                         /\ UNCHANGED <<phase, pendingFrames, cancelSet, eof,
                                        busyEncountered, lostPartial, danglingSocketOnAbort,
                                        recoveredWhileCancelled>>
                    ELSE /\ phase' = "done_uncertain"
                         /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                                        busyEncountered, lostPartial, danglingSocketOnAbort,
                                        recoveredWhileCancelled>>
       ELSE \* Pre-fix: no finally socket cleanup and drops segment_raw_partial
            /\ phase' = "done_uncertain"
            /\ danglingSocketOnAbort' = TRUE
            /\ lostPartial' = (lostPartial \/ partialBuffered)
            /\ UNCHANGED <<socketState, pendingFrames, heldHasPartial, partialBuffered,
                           consecutiveFailures, cancelSet, eof, busyEncountered,
                           recoveredWhileCancelled>>

PushBusyRejected ==
    /\ phase = "streaming"
    /\ socketState = "open"
    /\ ~cancelSet
    /\ busyEncountered' = TRUE
    /\ phase' = "done_uncertain"
    /\ IF FixEnabled
       THEN /\ socketState' = "closed"
            /\ heldHasPartial' = (heldHasPartial \/ partialBuffered)
            /\ partialBuffered' = FALSE
            /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                           lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>
       ELSE /\ danglingSocketOnAbort' = TRUE
            /\ UNCHANGED <<socketState, pendingFrames, heldHasPartial, partialBuffered,
                           consecutiveFailures, cancelSet, eof, lostPartial,
                           recoveredWhileCancelled>>

RotateSuccess ==
    /\ phase = "streaming"
    /\ socketState = "open"
    /\ ~eof
    /\ ~cancelSet
    /\ socketState' = "closed"
    /\ consecutiveFailures' = 0
    /\ heldHasPartial' = FALSE
    /\ partialBuffered' = FALSE
    /\ UNCHANGED <<phase, pendingFrames, cancelSet, eof, busyEncountered,
                   lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>

UserEof ==
    /\ phase = "streaming"
    /\ ~eof
    /\ eof' = TRUE
    /\ UNCHANGED <<phase, socketState, pendingFrames, heldHasPartial, partialBuffered,
                   consecutiveFailures, cancelSet, busyEncountered, lostPartial,
                   danglingSocketOnAbort, recoveredWhileCancelled>>

FinalRotateOk ==
    /\ phase = "streaming"
    /\ eof
    /\ pendingFrames = 0
    /\ ~cancelSet
    /\ phase' = "done_ok"
    /\ socketState' = "closed"
    /\ heldHasPartial' = FALSE
    /\ partialBuffered' = FALSE
    /\ UNCHANGED <<pendingFrames, consecutiveFailures, cancelSet, eof,
                   busyEncountered, lostPartial, danglingSocketOnAbort,
                   recoveredWhileCancelled>>

Cancel ==
    /\ phase = "streaming"
    /\ ~cancelSet
    /\ cancelSet' = TRUE
    /\ UNCHANGED <<phase, socketState, pendingFrames, heldHasPartial, partialBuffered,
                   consecutiveFailures, eof, busyEncountered, lostPartial,
                   danglingSocketOnAbort, recoveredWhileCancelled>>

AbortOnCancel ==
    /\ phase = "streaming"
    /\ cancelSet
    /\ phase' = "done_cancelled"
    /\ socketState' = "closed"
    /\ UNCHANGED <<pendingFrames, heldHasPartial, partialBuffered,
                   consecutiveFailures, cancelSet, eof, busyEncountered,
                   lostPartial, danglingSocketOnAbort, recoveredWhileCancelled>>

StutterDone ==
    /\ phase # "streaming"
    /\ UNCHANGED vars

Next ==
    \/ ReceiveAudio
    \/ OpenSocket
    \/ PushSuccess
    \/ PushTransientDrop
    \/ FinishTransientError
    \/ PushBusyRejected
    \/ RotateSuccess
    \/ UserEof
    \/ FinalRotateOk
    \/ Cancel
    \/ AbortOnCancel
    \/ StutterDone

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(OpenSocket)
    /\ WF_vars(PushSuccess)
    /\ WF_vars(FinalRotateOk)
    /\ WF_vars(AbortOnCancel)

-----------------------------------------------------------------------------
\* Safety Invariants

RecoveryBudgetBounded == consecutiveFailures <= 2

BusyAlwaysFailsClosed == busyEncountered => phase = "done_uncertain"

NoDanglingSocketWhenStopped ==
    phase # "streaming" => (socketState = "closed" /\ ~danglingSocketOnAbort)

NoPartialLossOnRecovery == ~lostPartial

NoRecoveryAfterCancel == ~recoveredWhileCancelled

\* Liveness: once user stops (EOF) or cancels, worker always terminates
EventuallyStopsAfterEofOrCancel == (eof \/ cancelSet) ~> (phase # "streaming")

=============================================================================
