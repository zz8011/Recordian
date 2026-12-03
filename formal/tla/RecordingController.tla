------------------------ MODULE RecordingController ------------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's capture / lock / hotkey /      *)
(* output-mute / VoiceWake / AgentHub.capture orchestrator.                *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/recording_controller.py                               *)
(*   - src/recordian/hotkey_dictate.py                                     *)
(*   - src/recordian/output_mute.py                                        *)
(*   - src/recordian/voice_wake.py                                         *)
(*                                                                         *)
(* Set FixEnabled = FALSE to verify the pre-fix implementation (TLC finds  *)
(* concrete counterexamples for every bug).                                *)
(* Set FixEnabled = TRUE  to verify the repaired state machine (TLC proves *)
(* 0 invariant violations and liveness across the full state space).       *)
(***************************************************************************)
EXTENDS Integers, Sequences

CONSTANT FixEnabled

VARIABLES
    recState,          \* "IDLE" | "RECORDING" | "PROCESSING"
    lockHeld,          \* threading.Lock acquired
    procHandle,        \* 0 = none, 1..2 = active recorder handle
    nextHandle,        \* 1..2 monotonic handle flip
    armedTimerHandle,  \* 0 = none, 1..2 handle bound to an asynchronous timer/fatal callback
    muted,             \* OutputMuteLease currently active
    workerAlive,       \* RealtimeASRWorker active
    agentCapture,      \* agent_hub.capture # None
    desktopStatus,     \* "idle" | "recording" | "transcribing"
    ownerMode,         \* "none" | "ptt" | "toggle" | "agent" | "wake"
    pttActive,         \* trigger_pressed["active"]
    pttStarted,        \* trigger_pressed["started"]
    toggleRec,         \* toggle_recording["active"]
    agentActive,       \* agent_pressed["active"]
    agentStarted,      \* agent_pressed["started"]
    awaitingHandoff,   \* session["awaiting_handoff"]
    voiceDirty,        \* voice_* / record_source left dirty after stop
    stage,             \* "steady" | "start_after_spawn" | "stop_proc" | "post_emitted" | "deadlocked"
    wakeRaceDetected   \* TRUE if VoiceWake sees desktopStatus="idle" while lockHeld

vars == <<
    recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted, workerAlive,
    agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
    toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty, stage, wakeRaceDetected
>>

FlipHandle(h) == IF h = 1 THEN 2 ELSE 1

TypeOK ==
    /\ recState \in {"IDLE", "RECORDING", "PROCESSING"}
    /\ lockHeld \in BOOLEAN
    /\ procHandle \in 0..2
    /\ nextHandle \in 1..2
    /\ armedTimerHandle \in 0..2
    /\ muted \in BOOLEAN
    /\ workerAlive \in BOOLEAN
    /\ agentCapture \in BOOLEAN
    /\ desktopStatus \in {"idle", "recording", "transcribing"}
    /\ ownerMode \in {"none", "ptt", "toggle", "agent", "wake"}
    /\ pttActive \in BOOLEAN
    /\ pttStarted \in BOOLEAN
    /\ toggleRec \in BOOLEAN
    /\ agentActive \in BOOLEAN
    /\ agentStarted \in BOOLEAN
    /\ awaitingHandoff \in BOOLEAN
    /\ voiceDirty \in BOOLEAN
    /\ stage \in {"steady", "start_after_spawn", "stop_proc", "post_emitted", "deadlocked"}
    /\ wakeRaceDetected \in BOOLEAN

Init ==
    /\ recState = "IDLE"
    /\ lockHeld = FALSE
    /\ procHandle = 0
    /\ nextHandle = 1
    /\ armedTimerHandle = 0
    /\ muted = FALSE
    /\ workerAlive = FALSE
    /\ agentCapture = FALSE
    /\ desktopStatus = "idle"
    /\ ownerMode = "none"
    /\ pttActive = FALSE
    /\ pttStarted = FALSE
    /\ toggleRec = FALSE
    /\ agentActive = FALSE
    /\ agentStarted = FALSE
    /\ awaitingHandoff = FALSE
    /\ voiceDirty = FALSE
    /\ stage = "steady"
    /\ wakeRaceDetected = FALSE

-----------------------------------------------------------------------------
\* 1. PTT key press starts ordinary dictation (hotkey_dictate.py:474-482)
PttPressStart ==
    /\ stage = "steady"
    /\ ~pttActive /\ ~toggleRec
    /\ IF awaitingHandoff
       THEN \* Latch key hold without starting during duration-limit handoff
            /\ pttActive' = TRUE
            /\ pttStarted' = FALSE
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, desktopStatus, ownerMode, toggleRec,
                           agentActive, agentStarted, awaitingHandoff, voiceDirty, stage, wakeRaceDetected>>
       ELSE /\ ~lockHeld /\ recState = "IDLE"
            /\ recState' = "RECORDING"
            /\ lockHeld' = TRUE
            /\ procHandle' = nextHandle
            /\ armedTimerHandle' = nextHandle
            /\ nextHandle' = FlipHandle(nextHandle)
            /\ muted' = TRUE
            /\ workerAlive' = TRUE
            /\ agentCapture' = TRUE
            /\ desktopStatus' = "recording"
            /\ ownerMode' = "ptt"
            /\ pttActive' = TRUE
            /\ pttStarted' = TRUE
            /\ voiceDirty' = FALSE
            /\ UNCHANGED <<toggleRec, agentActive, agentStarted, awaitingHandoff, stage, wakeRaceDetected>>

\* 1b. PTT press encounters exception right after start_record_process() succeeded
\*     and before state["process"] is set (recording_controller.py:553-562, 723-802).
PttPressStartPartialSpawn ==
    /\ stage = "steady"
    /\ ~pttActive /\ ~toggleRec /\ ~awaitingHandoff
    /\ ~lockHeld /\ recState = "IDLE"
    /\ recState' = "RECORDING"
    /\ lockHeld' = TRUE
    /\ procHandle' = 0
    /\ muted' = TRUE
    /\ workerAlive' = FALSE
    /\ agentCapture' = TRUE
    /\ desktopStatus' = "idle"
    /\ ownerMode' = "ptt"
    /\ pttActive' = TRUE
    /\ pttStarted' = FALSE
    /\ stage' = "start_after_spawn"
    /\ UNCHANGED <<nextHandle, armedTimerHandle, toggleRec, agentActive, agentStarted,
                   awaitingHandoff, voiceDirty, wakeRaceDetected>>

StartAbortAfterSpawn ==
    /\ stage = "start_after_spawn"
    /\ IF FixEnabled
       THEN \* Claim abort even when record_handle != None and state["process"] == None
            /\ recState' = "IDLE"
            /\ lockHeld' = FALSE
            /\ procHandle' = 0
            /\ muted' = FALSE
            /\ workerAlive' = FALSE
            /\ agentCapture' = FALSE
            /\ desktopStatus' = "idle"
            /\ ownerMode' = "none"
            /\ stage' = "steady"
            /\ UNCHANGED <<nextHandle, armedTimerHandle, pttActive, pttStarted, toggleRec,
                           agentActive, agentStarted, awaitingHandoff, voiceDirty, wakeRaceDetected>>
       ELSE \* Pre-fix: claimed=FALSE and record_handle!=None -> permanent lock/mute/capture leak!
            /\ stage' = "deadlocked"
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                           toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty, wakeRaceDetected>>

\* 2. Toggle key press starts recording (hotkey_dictate.py:459-470)
TogglePressStart ==
    /\ stage = "steady"
    /\ ~toggleRec /\ ~pttActive /\ ~awaitingHandoff
    /\ ~lockHeld /\ recState = "IDLE"
    /\ recState' = "RECORDING"
    /\ lockHeld' = TRUE
    /\ procHandle' = nextHandle
    /\ armedTimerHandle' = nextHandle
    /\ nextHandle' = FlipHandle(nextHandle)
    /\ muted' = TRUE
    /\ workerAlive' = TRUE
    /\ agentCapture' = TRUE
    /\ desktopStatus' = "recording"
    /\ ownerMode' = "toggle"
    /\ toggleRec' = TRUE
    /\ voiceDirty' = FALSE
    /\ UNCHANGED <<pttActive, pttStarted, agentActive, agentStarted, awaitingHandoff, stage, wakeRaceDetected>>

\* 2b. Agent F10 press starts agent recording (hotkey_dictate.py:365-380)
AgentPressStart ==
    /\ stage = "steady"
    /\ ~agentActive /\ ~awaitingHandoff
    /\ ~lockHeld /\ recState = "IDLE"
    /\ recState' = "RECORDING"
    /\ lockHeld' = TRUE
    /\ procHandle' = nextHandle
    /\ armedTimerHandle' = nextHandle
    /\ nextHandle' = FlipHandle(nextHandle)
    /\ muted' = TRUE
    /\ workerAlive' = TRUE
    /\ agentCapture' = TRUE
    /\ desktopStatus' = "recording"
    /\ ownerMode' = "agent"
    /\ agentActive' = TRUE
    /\ agentStarted' = TRUE
    /\ voiceDirty' = FALSE
    /\ UNCHANGED <<pttActive, pttStarted, toggleRec, awaitingHandoff, stage, wakeRaceDetected>>

\* 3. VoiceWake triggers when can_listen() (desktop_status == "idle")
VoiceWakeTrigger ==
    /\ stage \in {"steady", "post_emitted"}
    /\ desktopStatus = "idle"
    /\ IF lockHeld
       THEN \* Spurious fire into held lock -> busy event & cooldown burn!
            /\ wakeRaceDetected' = TRUE
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                           toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty, stage>>
       ELSE /\ recState = "IDLE"
            /\ recState' = "RECORDING"
            /\ lockHeld' = TRUE
            /\ procHandle' = nextHandle
            /\ armedTimerHandle' = nextHandle
            /\ nextHandle' = FlipHandle(nextHandle)
            /\ muted' = TRUE
            /\ workerAlive' = TRUE
            /\ agentCapture' = TRUE
            /\ desktopStatus' = "recording"
            /\ ownerMode' = "wake"
            /\ voiceDirty' = TRUE
            /\ UNCHANGED <<pttActive, pttStarted, toggleRec, agentActive, agentStarted,
                           awaitingHandoff, stage, wakeRaceDetected>>

\* 4. Concurrent Agent F10 press or secondary trigger error while another recording
\*    is active (hotkey_dictate.py:248, 329-335, 365-379).
ConcurrentRejectedStartError ==
    /\ stage = "steady"
    /\ recState = "RECORDING"
    /\ IF FixEnabled
       THEN \* Fixed: rejected secondary trigger error must NOT overwrite desktopStatus
            \* or clear the active recording's PTT/Toggle/Agent stop ownership.
            UNCHANGED vars
       ELSE \* Pre-fix: _emit({"event":"error"}) sets desktopStatus="idle",
            \* and _on_error clears pttStarted/toggleRec/agentStarted!
            /\ desktopStatus' = "idle"
            /\ pttStarted' = FALSE
            /\ toggleRec' = FALSE
            /\ agentStarted' = FALSE
            /\ awaitingHandoff' = FALSE
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, ownerMode, pttActive, agentActive,
                           voiceDirty, stage, wakeRaceDetected>>

\* 5. PTT release (hotkey_dictate.py:494-499)
PttRelease ==
    /\ stage = "steady"
    /\ pttActive
    /\ pttActive' = FALSE
    /\ pttStarted' = FALSE
    /\ IF pttStarted /\ ~toggleRec /\ recState = "RECORDING"
       THEN /\ recState' = "PROCESSING"
            /\ procHandle' = 0
            /\ muted' = FALSE
            /\ voiceDirty' = IF FixEnabled THEN FALSE ELSE voiceDirty
            /\ stage' = "stop_proc"
            /\ UNCHANGED <<lockHeld, nextHandle, armedTimerHandle, workerAlive, agentCapture,
                           desktopStatus, ownerMode, toggleRec, agentActive, agentStarted,
                           awaitingHandoff, wakeRaceDetected>>
       ELSE UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                        workerAlive, agentCapture, desktopStatus, ownerMode, toggleRec,
                        agentActive, agentStarted, awaitingHandoff, voiceDirty, stage, wakeRaceDetected>>

\* 5b. Agent F10 release (hotkey_dictate.py:381-388)
AgentRelease ==
    /\ stage = "steady"
    /\ agentActive
    /\ agentActive' = FALSE
    /\ agentStarted' = FALSE
    /\ IF agentStarted /\ recState = "RECORDING"
       THEN /\ recState' = "PROCESSING"
            /\ procHandle' = 0
            /\ muted' = FALSE
            /\ voiceDirty' = IF FixEnabled THEN FALSE ELSE voiceDirty
            /\ stage' = "stop_proc"
            /\ UNCHANGED <<lockHeld, nextHandle, armedTimerHandle, workerAlive, agentCapture,
                           desktopStatus, ownerMode, pttActive, pttStarted, toggleRec,
                           awaitingHandoff, wakeRaceDetected>>
       ELSE UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                        workerAlive, agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                        toggleRec, awaitingHandoff, voiceDirty, stage, wakeRaceDetected>>

\* 6. Toggle press to stop (hotkey_dictate.py:461-463)
TogglePressStop ==
    /\ stage = "steady"
    /\ toggleRec /\ recState = "RECORDING"
    /\ toggleRec' = FALSE
    /\ recState' = "PROCESSING"
    /\ procHandle' = 0
    /\ muted' = FALSE
    /\ voiceDirty' = IF FixEnabled THEN FALSE ELSE voiceDirty
    /\ stage' = "stop_proc"
    /\ UNCHANGED <<lockHeld, nextHandle, armedTimerHandle, workerAlive, agentCapture,
                   desktopStatus, ownerMode, pttActive, pttStarted, agentActive, agentStarted,
                   awaitingHandoff, wakeRaceDetected>>

\* 6b. Overlay SIGUSR1 click-to-stop (hotkey_dictate.py:390-396)
OverlayStopClick ==
    /\ stage = "steady"
    /\ recState = "RECORDING"
    /\ recState' = "PROCESSING"
    /\ procHandle' = 0
    /\ muted' = FALSE
    /\ pttStarted' = FALSE
    /\ toggleRec' = FALSE
    /\ agentStarted' = FALSE
    /\ voiceDirty' = IF FixEnabled THEN FALSE ELSE voiceDirty
    /\ stage' = "stop_proc"
    /\ UNCHANGED <<lockHeld, nextHandle, armedTimerHandle, workerAlive, agentCapture,
                   desktopStatus, ownerMode, pttActive, agentActive, awaitingHandoff, wakeRaceDetected>>

\* 7. Asynchronous timer/fatal stop bound to exact armedTimerHandle
\*    (recording_controller.py:485-496, 617-628, 877-888)
AsyncTimerOrFatalFire ==
    /\ stage = "steady"
    /\ armedTimerHandle # 0
    /\ armedTimerHandle' = 0
    /\ IF recState = "RECORDING" /\ procHandle = armedTimerHandle
       THEN /\ recState' = "PROCESSING"
            /\ procHandle' = 0
            /\ muted' = FALSE
            /\ pttStarted' = FALSE
            /\ toggleRec' = FALSE
            /\ agentStarted' = FALSE
            /\ awaitingHandoff' = TRUE
            /\ voiceDirty' = IF FixEnabled THEN FALSE ELSE voiceDirty
            /\ stage' = "stop_proc"
            /\ UNCHANGED <<lockHeld, nextHandle, workerAlive, agentCapture,
                           desktopStatus, ownerMode, pttActive, agentActive, wakeRaceDetected>>
       ELSE \* Stale handle mismatch -> safe no-op!
            UNCHANGED <<recState, lockHeld, procHandle, nextHandle, muted, workerAlive,
                        agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                        toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty,
                        stage, wakeRaceDetected>>

\* 8a. stop_record_process succeeds -> emits processing_started
StopProcSuccess ==
    /\ stage = "stop_proc"
    /\ desktopStatus' = "transcribing"
    /\ awaitingHandoff' = FALSE
    /\ workerAlive' = FALSE
    /\ stage' = "steady"
    /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                   agentCapture, ownerMode, pttActive, pttStarted, toggleRec,
                   agentActive, agentStarted, voiceDirty, wakeRaceDetected>>

\* 8a-err. stop_record_process succeeds, BUT _restore_output(output_mute) fails!
\*         (recording_controller.py:498-503, 895-897)
StopProcUnmuteFail ==
    /\ stage = "stop_proc"
    /\ IF FixEnabled
       THEN \* Fixed: unmute failure logs / emits non-status-clobbering warning while lock held
            /\ desktopStatus' = "transcribing"
            /\ awaitingHandoff' = FALSE
            /\ workerAlive' = FALSE
            /\ stage' = "steady"
       ELSE \* Pre-fix: _restore_output calls on_error -> flips desktopStatus="idle" while lockHeld!
            /\ desktopStatus' = "idle"
            /\ awaitingHandoff' = FALSE
            /\ workerAlive' = FALSE
            /\ stage' = "post_emitted"  \* window before processing_started where lockHeld & desktopStatus="idle"!
    /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                   agentCapture, ownerMode, pttActive, pttStarted, toggleRec,
                   agentActive, agentStarted, voiceDirty, wakeRaceDetected>>

\* 8b. stop_record_process raises (recording_controller.py:898-905)
StopProcFail ==
    /\ stage = "stop_proc"
    /\ IF FixEnabled
       THEN \* Fixed: cancels realtime_asr_worker, guards temp_dir cleanup,
            \* guarantees IDLE + end_capture + lock release before emitting error.
            /\ recState' = "IDLE"
            /\ lockHeld' = FALSE
            /\ workerAlive' = FALSE
            /\ agentCapture' = FALSE
            /\ desktopStatus' = "idle"
            /\ ownerMode' = "none"
            /\ awaitingHandoff' = FALSE
            /\ voiceDirty' = FALSE
            /\ stage' = "steady"
            /\ UNCHANGED <<procHandle, nextHandle, armedTimerHandle, muted, pttActive, pttStarted,
                           toggleRec, agentActive, agentStarted, wakeRaceDetected>>
       ELSE \* Pre-fix: realtime_asr_worker is NEVER cancelled on stop_record_process error!
            /\ recState' = "IDLE"
            /\ lockHeld' = FALSE
            /\ agentCapture' = FALSE
            /\ desktopStatus' = "idle"
            /\ ownerMode' = "none"
            /\ awaitingHandoff' = FALSE
            /\ voiceDirty' = FALSE
            /\ stage' = "steady"
            /\ UNCHANGED <<procHandle, nextHandle, armedTimerHandle, muted, workerAlive,
                           pttActive, pttStarted, toggleRec, agentActive, agentStarted, wakeRaceDetected>>

\* 8c. stop_record_process raises AND temp_dir.cleanup() raises OSError
StopProcTempDirFail ==
    /\ stage = "stop_proc"
    /\ IF FixEnabled
       THEN /\ recState' = "IDLE"
            /\ lockHeld' = FALSE
            /\ workerAlive' = FALSE
            /\ agentCapture' = FALSE
            /\ desktopStatus' = "idle"
            /\ ownerMode' = "none"
            /\ awaitingHandoff' = FALSE
            /\ voiceDirty' = FALSE
            /\ stage' = "steady"
            /\ UNCHANGED <<procHandle, nextHandle, armedTimerHandle, muted, pttActive, pttStarted,
                           toggleRec, agentActive, agentStarted, wakeRaceDetected>>
       ELSE /\ stage' = "deadlocked"
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                           toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty, wakeRaceDetected>>

\* 9. Postprocess worker completes (recording_controller.py:1058-1124)
PostprocessFinish ==
    /\ stage = "steady"
    /\ recState = "PROCESSING"
    /\ IF FixEnabled
       THEN \* Fixed: temp_dir cleanup guarded; release capture & lock BEFORE flipping desktopStatus="idle"
            /\ recState' = "IDLE"
            /\ lockHeld' = FALSE
            /\ agentCapture' = FALSE
            /\ desktopStatus' = "idle"
            /\ ownerMode' = "none"
            /\ voiceDirty' = FALSE
            /\ UNCHANGED <<procHandle, nextHandle, armedTimerHandle, muted, workerAlive,
                           pttActive, pttStarted, toggleRec, agentActive, agentStarted,
                           awaitingHandoff, stage, wakeRaceDetected>>
       ELSE \* Pre-fix: on_result emits desktopStatus="idle" BEFORE finally releases lock/capture!
            /\ desktopStatus' = "idle"
            /\ stage' = "post_emitted"
            /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                           workerAlive, agentCapture, ownerMode, pttActive, pttStarted, toggleRec,
                           agentActive, agentStarted, awaitingHandoff, voiceDirty, wakeRaceDetected>>

PostprocessFinallyClean ==
    /\ stage = "post_emitted"
    /\ recState' = "IDLE"
    /\ lockHeld' = FALSE
    /\ agentCapture' = FALSE
    /\ ownerMode' = "none"
    /\ voiceDirty' = FALSE
    /\ stage' = "steady"
    /\ UNCHANGED <<procHandle, nextHandle, armedTimerHandle, muted, workerAlive, desktopStatus,
                   pttActive, pttStarted, toggleRec, agentActive, agentStarted, awaitingHandoff, wakeRaceDetected>>

PostprocessFinallyTempDirFail ==
    /\ stage = "post_emitted"
    /\ ~FixEnabled
    /\ stage' = "deadlocked"
    /\ UNCHANGED <<recState, lockHeld, procHandle, nextHandle, armedTimerHandle, muted,
                   workerAlive, agentCapture, desktopStatus, ownerMode, pttActive, pttStarted,
                   toggleRec, agentActive, agentStarted, awaitingHandoff, voiceDirty, wakeRaceDetected>>

Next ==
    \/ PttPressStart
    \/ PttPressStartPartialSpawn
    \/ StartAbortAfterSpawn
    \/ TogglePressStart
    \/ AgentPressStart
    \/ VoiceWakeTrigger
    \/ ConcurrentRejectedStartError
    \/ PttRelease
    \/ AgentRelease
    \/ TogglePressStop
    \/ OverlayStopClick
    \/ AsyncTimerOrFatalFire
    \/ StopProcSuccess
    \/ StopProcUnmuteFail
    \/ StopProcFail
    \/ StopProcTempDirFail
    \/ PostprocessFinish
    \/ PostprocessFinallyClean
    \/ PostprocessFinallyTempDirFail

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(StartAbortAfterSpawn)
    /\ WF_vars(PttRelease)
    /\ WF_vars(AgentRelease)
    /\ WF_vars(TogglePressStop)
    /\ WF_vars(OverlayStopClick)
    /\ WF_vars(AsyncTimerOrFatalFire)
    /\ WF_vars(StopProcSuccess)
    /\ WF_vars(PostprocessFinish)
    /\ WF_vars(PostprocessFinallyClean)

-----------------------------------------------------------------------------
\* Safety Invariants

NoDeadlockLeak == stage # "deadlocked"

IdleHasNoLeakedResources ==
    recState = "IDLE" => (~lockHeld /\ ~muted /\ ~workerAlive /\ ~agentCapture)

NoDesktopStatusClobber ==
    (recState = "RECORDING" /\ stage = "steady") => desktopStatus = "recording"

NoLostStopOwnership ==
    /\ (recState = "RECORDING" /\ stage = "steady" /\ ownerMode = "ptt" /\ pttActive) => pttStarted
    /\ (recState = "RECORDING" /\ stage = "steady" /\ ownerMode = "agent" /\ agentActive) => agentStarted

NoWakeRaceIntoHeldLock == ~wakeRaceDetected

VoiceStateCleanWhenNotRecording ==
    (recState # "RECORDING" /\ stage # "start_after_spawn") => ~voiceDirty

\* Liveness: every recording eventually settles back to clean IDLE
EventuallyIdle ==
    [](recState # "IDLE" => <>(recState = "IDLE" /\ ~lockHeld /\ ~muted /\ ~workerAlive))

=============================================================================
