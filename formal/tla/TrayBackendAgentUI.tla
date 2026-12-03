------------------------ MODULE TrayBackendAgentUI -------------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's Desktop UI & Lifecycle Layer:  *)
(*   - BackendManager + TrayApp event-queue generation & restart           *)
(*   - AgentHub capture & phase consistency                                *)
(*   - AgentResponseOverlay multi-task dismiss & user-drag placement       *)
(*   - WaveformRenderer visibility & adaptive FPS tick loop                *)
(*   - TraySpeakerWizard recording, mic-error surfacing, cancel & next     *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/backend_manager.py                                    *)
(*   - src/recordian/tray_app.py                                           *)
(*   - src/recordian/agent_entry.py                                        *)
(*   - src/recordian/agent_response_overlay.py                             *)
(*   - src/recordian/waveform_renderer.py                                  *)
(*   - src/recordian/tray_speaker_wizard.py                                *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    \* 1. BackendManager + TrayApp
    beGen,                  \* 1..2 active backend generation
    beAlive,                \* current backend proc alive
    trayStatus,             \* "starting" | "idle" | "recording" | "stopped"
    staleStopQueued,        \* queued {"event": "stopped"} from older generation
    staleExitQueued,        \* queued {"event": "backend_exited"} from older generation
    clobberedByStaleExit,   \* TRUE if old generation event overwrote active new backend status

    \* 2. AgentHub
    hubCapture,             \* agent_hub.capture # None
    hubPhase,               \* "idle" | "recording" | "transcribing"

    \* 3. AgentResponseOverlay
    ovVisible,              \* overlay window shown
    ovTask,                 \* "none" | "A" | "B"
    ovDismissedA,           \* ground truth: user dismissed Task A
    ovDismissedB,           \* ground truth: user dismissed Task B
    ovDismissedSingle,      \* pre-fix single string self.dismissed_id
    ovUserMoved,            \* user dragged window to custom coordinates
    ovPositionReset,        \* TRUE if a new task update snapped user-dragged card back to default corner
    dismissedResurrected,   \* TRUE if a dismissed task popped back up on screen

    \* 4. WaveformRenderer
    wfState,                \* "idle" | "recording" | "processing" | "error"
    wfVisible,              \* pyglet window.visible
    wfDeadlineSet,          \* self.hide_deadline # None
    wfTickActive,           \* desired_tick_interval_seconds == ACTIVE_TICK_S

    \* 5. TraySpeakerWizard
    wizRecording,           \* wizard_state["recording"]
    wizMicError,            \* _worker recorded an audio device exception
    wizErrorShown,          \* UI surfaced the mic error to the user
    wizSpuriousSample,      \* Cancel while recording saved a sample before destroy
    wizThreadLeaked         \* Next clicked while recording left worker thread alive

vars == <<
    beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
    hubCapture, hubPhase,
    ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
    ovUserMoved, ovPositionReset, dismissedResurrected,
    wfState, wfVisible, wfDeadlineSet, wfTickActive,
    wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked
>>

ComputeWfTick(st, dl, vis) ==
    IF FixEnabled
    THEN (vis /\ (st \in {"recording", "processing", "error"} \/ dl))
    ELSE (st \in {"recording", "processing", "error"} \/ dl)

TypeOK ==
    /\ beGen \in 1..2
    /\ beAlive \in BOOLEAN
    /\ trayStatus \in {"starting", "idle", "recording", "stopped"}
    /\ staleStopQueued \in BOOLEAN
    /\ staleExitQueued \in BOOLEAN
    /\ clobberedByStaleExit \in BOOLEAN
    /\ hubCapture \in BOOLEAN
    /\ hubPhase \in {"idle", "recording", "transcribing"}
    /\ ovVisible \in BOOLEAN
    /\ ovTask \in {"none", "A", "B"}
    /\ ovDismissedA \in BOOLEAN
    /\ ovDismissedB \in BOOLEAN
    /\ ovDismissedSingle \in {"none", "A", "B"}
    /\ ovUserMoved \in BOOLEAN
    /\ ovPositionReset \in BOOLEAN
    /\ dismissedResurrected \in BOOLEAN
    /\ wfState \in {"idle", "recording", "processing", "error"}
    /\ wfVisible \in BOOLEAN
    /\ wfDeadlineSet \in BOOLEAN
    /\ wfTickActive \in BOOLEAN
    /\ wizRecording \in BOOLEAN
    /\ wizMicError \in BOOLEAN
    /\ wizErrorShown \in BOOLEAN
    /\ wizSpuriousSample \in BOOLEAN
    /\ wizThreadLeaked \in BOOLEAN

Init ==
    /\ beGen = 1
    /\ beAlive = TRUE
    /\ trayStatus = "idle"
    /\ staleStopQueued = FALSE
    /\ staleExitQueued = FALSE
    /\ clobberedByStaleExit = FALSE
    /\ hubCapture = FALSE
    /\ hubPhase = "idle"
    /\ ovVisible = FALSE
    /\ ovTask = "none"
    /\ ovDismissedA = FALSE
    /\ ovDismissedB = FALSE
    /\ ovDismissedSingle = "none"
    /\ ovUserMoved = FALSE
    /\ ovPositionReset = FALSE
    /\ dismissedResurrected = FALSE
    /\ wfState = "idle"
    /\ wfVisible = FALSE
    /\ wfDeadlineSet = FALSE
    /\ wfTickActive = FALSE
    /\ wizRecording = FALSE
    /\ wizMicError = FALSE
    /\ wizErrorShown = FALSE
    /\ wizSpuriousSample = FALSE
    /\ wizThreadLeaked = FALSE

-----------------------------------------------------------------------------
\* === Subsystem 1: BackendManager.restart() & TrayApp._handle_event() ===

BackendRestart ==
    /\ beGen = 1
    /\ beAlive
    /\ beGen' = 2
    /\ beAlive' = TRUE
    /\ trayStatus' = "starting"
    /\ staleStopQueued' = TRUE
    /\ staleExitQueued' = TRUE
    /\ UNCHANGED <<clobberedByStaleExit, hubCapture, hubPhase,
                   ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
                   ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

BackendBecomesReady ==
    /\ beAlive /\ trayStatus = "starting"
    /\ trayStatus' = "idle"
    /\ UNCHANGED <<beGen, beAlive, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

BackendStartsRecording ==
    /\ beAlive /\ trayStatus = "idle"
    /\ trayStatus' = "recording"
    /\ UNCHANGED <<beGen, beAlive, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

TrayPollStaleStopOrExit ==
    /\ (staleStopQueued \/ staleExitQueued)
    /\ staleStopQueued' = IF staleStopQueued THEN FALSE ELSE staleStopQueued
    /\ staleExitQueued' = IF staleStopQueued THEN staleExitQueued ELSE FALSE
    /\ IF FixEnabled
       THEN \* Fixed: superseded stop/exit while new backend is alive does NOT overwrite
            \* starting/recording status or reset overlay to "Stopped"!
            UNCHANGED <<trayStatus, clobberedByStaleExit>>
       ELSE \* Pre-fix (tray_app.py:479): alive=True -> sets trayStatus="idle" unconditionally!
            /\ clobberedByStaleExit' = (clobberedByStaleExit \/ (beAlive /\ trayStatus \in {"starting", "recording"}))
            /\ trayStatus' = IF beAlive THEN "idle" ELSE "stopped"
    /\ UNCHANGED <<beGen, beAlive, hubCapture, hubPhase,
                   ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
                   ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

-----------------------------------------------------------------------------
\* === Subsystem 2: AgentHub capture/observe phase consistency ===

HubBeginCapture ==
    /\ ~hubCapture
    /\ hubCapture' = TRUE
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
                   ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

HubObserveRecordingStarted ==
    /\ IF FixEnabled
       THEN /\ hubCapture  \* Only transition phase when a capture is actually active
            /\ hubPhase' = "recording"
       ELSE \* Pre-fix (agent_entry.py:676): observe sets phase="recording" even if capture is None!
            /\ hubPhase' = "recording"
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
                   ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

HubEndCapture ==
    /\ hubCapture
    /\ hubCapture' = FALSE
    /\ hubPhase' = "idle"
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   ovVisible, ovTask, ovDismissedA, ovDismissedB, ovDismissedSingle,
                   ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

-----------------------------------------------------------------------------
\* === Subsystem 3: AgentResponseOverlay multi-task dismiss & placement ===

OverlayShowTask(t) ==
    /\ t \in {"A", "B"}
    /\ LET isDismissedFixed == (t = "A" /\ ovDismissedA) \/ (t = "B" /\ ovDismissedB)
           isDismissedBuggy == (t = ovDismissedSingle)
       IN IF FixEnabled
          THEN IF isDismissedFixed
               THEN UNCHANGED <<ovVisible, ovTask, ovDismissedSingle, ovPositionReset, dismissedResurrected>>
               ELSE /\ ovVisible' = TRUE
                    /\ ovTask' = t
                    /\ UNCHANGED <<ovDismissedSingle, ovPositionReset, dismissedResurrected>>
          ELSE IF isDismissedBuggy
               THEN UNCHANGED <<ovVisible, ovTask, ovDismissedSingle, ovPositionReset, dismissedResurrected>>
               ELSE /\ ovVisible' = TRUE
                    /\ ovTask' = t
                    /\ ovDismissedSingle' = IF t # ovTask THEN "none" ELSE ovDismissedSingle
                    /\ ovPositionReset' = (ovPositionReset \/ (t # ovTask /\ ovUserMoved))
                    /\ dismissedResurrected' = (dismissedResurrected \/ isDismissedFixed)
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovDismissedA, ovDismissedB, ovUserMoved,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

OverlayDismiss ==
    /\ ovVisible /\ ovTask \in {"A", "B"}
    /\ ovVisible' = FALSE
    /\ ovDismissedSingle' = ovTask
    /\ ovDismissedA' = (ovDismissedA \/ ovTask = "A")
    /\ ovDismissedB' = (ovDismissedB \/ ovTask = "B")
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovTask, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

OverlayUserDrag ==
    /\ ovVisible /\ ~ovUserMoved
    /\ ovUserMoved' = TRUE
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

-----------------------------------------------------------------------------
\* === Subsystem 4: WaveformRenderer visibility & adaptive FPS tick ===

WaveformSetState(st) ==
    /\ st \in {"idle", "recording", "processing", "error"}
    /\ LET nextVis == IF st \in {"recording", "error"} THEN TRUE
                      ELSE IF st = "processing" THEN (IF FixEnabled THEN TRUE ELSE wfVisible)
                      ELSE wfVisible
           nextDl  == IF st = "recording" THEN FALSE ELSE TRUE
       IN /\ wfState' = st
          /\ wfVisible' = nextVis
          /\ wfDeadlineSet' = nextDl
          /\ wfTickActive' = ComputeWfTick(st, nextDl, nextVis)
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

WaveformHideDeadlineExpires ==
    /\ wfDeadlineSet
    /\ wfVisible' = FALSE
    /\ wfDeadlineSet' = FALSE
    /\ wfState' = IF FixEnabled THEN "idle" ELSE wfState
    /\ wfTickActive' = ComputeWfTick(IF FixEnabled THEN "idle" ELSE wfState, FALSE, FALSE)
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wizRecording, wizMicError, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

-----------------------------------------------------------------------------
\* === Subsystem 5: TraySpeakerWizard recording / mic error / cancel / next ===

WizardStartRecording ==
    /\ ~wizRecording
    /\ wizRecording' = TRUE
    /\ wizMicError' = FALSE
    /\ wizErrorShown' = FALSE
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizSpuriousSample, wizThreadLeaked>>

WizardMicFails ==
    /\ wizRecording /\ ~wizMicError
    /\ wizMicError' = TRUE
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizRecording, wizErrorShown, wizSpuriousSample, wizThreadLeaked>>

WizardStopRecording ==
    /\ wizRecording
    /\ wizRecording' = FALSE
    /\ wizErrorShown' = IF wizMicError THEN FixEnabled ELSE wizErrorShown
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizMicError, wizSpuriousSample, wizThreadLeaked>>

WizardCancelWhileRecording ==
    /\ wizRecording
    /\ wizRecording' = FALSE
    /\ wizMicError' = FALSE
    /\ wizSpuriousSample' = (wizSpuriousSample \/ ~FixEnabled)
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizErrorShown, wizThreadLeaked>>

WizardNextWhileRecording ==
    /\ wizRecording
    /\ IF FixEnabled
       THEN /\ wizRecording' = FALSE
            /\ wizMicError' = FALSE
            /\ UNCHANGED <<wizThreadLeaked>>
       ELSE \* Pre-fix: _next_step advances step without stopping active recording thread!
            /\ wizThreadLeaked' = TRUE
            /\ UNCHANGED <<wizRecording, wizMicError>>
    /\ UNCHANGED <<beGen, beAlive, trayStatus, staleStopQueued, staleExitQueued, clobberedByStaleExit,
                   hubCapture, hubPhase, ovVisible, ovTask, ovDismissedA, ovDismissedB,
                   ovDismissedSingle, ovUserMoved, ovPositionReset, dismissedResurrected,
                   wfState, wfVisible, wfDeadlineSet, wfTickActive,
                   wizErrorShown, wizSpuriousSample>>

Next ==
    \/ BackendRestart
    \/ BackendBecomesReady
    \/ BackendStartsRecording
    \/ TrayPollStaleStopOrExit
    \/ HubBeginCapture
    \/ HubObserveRecordingStarted
    \/ HubEndCapture
    \/ OverlayShowTask("A")
    \/ OverlayShowTask("B")
    \/ OverlayDismiss
    \/ OverlayUserDrag
    \/ (\E st \in {"idle", "recording", "processing", "error"} : WaveformSetState(st))
    \/ WaveformHideDeadlineExpires
    \/ WizardStartRecording
    \/ WizardMicFails
    \/ WizardStopRecording
    \/ WizardCancelWhileRecording
    \/ WizardNextWhileRecording

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
\* Safety Invariants

NoStaleExitClobber == ~clobberedByStaleExit

AgentHubPhaseConsistent == (~hubCapture) => (hubPhase = "idle")

DismissedTaskNeverResurrects == ~dismissedResurrected

UserDraggedOverlayNotReset == ~ovPositionReset

NoHiddenActiveWaveformSpin == (~wfVisible) => (~wfTickActive)

ProcessingOverlayVisible == (wfState = "processing" /\ wfDeadlineSet) => wfVisible

WizardSafety ==
    /\ ~wizSpuriousSample
    /\ ~wizThreadLeaked
    /\ (wizMicError /\ ~wizRecording) => wizErrorShown

=============================================================================
