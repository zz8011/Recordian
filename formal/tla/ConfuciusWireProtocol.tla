----------------------- MODULE ConfuciusWireProtocol -----------------------
(***************************************************************************)
(* Formal TLA+ specification of the Confucius v1 WebSocket streaming       *)
(* protocol between ConfuciusRealtimeSession (client) and                  *)
(* confucius_streaming_server.py (server).                                 *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/providers/confucius_asr.py                            *)
(*   - server/confucius_streaming_server.py                                *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    \* Client state
    cState,           \* "streaming" | "finishing" | "done" | "cancelled" | "error"
    cSendQ,           \* 0..2 frames queued in client _send_queue
    cEosSent,         \* client armed _eos_sent before sending EOS
    cFinalRecv,       \* _final_received (non-sticky: reset by later delta/keepalive)
    cCloseCode,       \* "none" | "1000" | "1008" | "1011" | "1006"
    cError,           \* _error # None
    cRecvDone,        \* _done event set
    cPushAfterClose,  \* TRUE if push_audio succeeded after receiver observed server CLOSE
    \* Server state
    sLockHeld,        \* server busy_lock held
    sQueue,           \* 0..2 frames in server queue
    sRecvDone,        \* server receiver_done event
    sTerminal,        \* "none" | "eos" | "overflow" | "disconnect"
    sInferring,       \* pending_infer running in executor
    sClosed,          \* server handler exited finally block
    \* Wire in-flight signals
    wClientEOS,       \* EOS frame on wire client -> server
    wServerReset,     \* "none" | "mid_reset" | "eos_reset" | "delta"
    wServerClose      \* "none" | "1000" | "1008" | "1011"

vars == <<
    cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
    sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
    wClientEOS, wServerReset, wServerClose
>>

TypeOK ==
    /\ cState \in {"streaming", "finishing", "done", "cancelled", "error"}
    /\ cSendQ \in 0..2
    /\ cEosSent \in BOOLEAN
    /\ cFinalRecv \in BOOLEAN
    /\ cCloseCode \in {"none", "1000", "1008", "1011", "1006"}
    /\ cError \in BOOLEAN
    /\ cRecvDone \in BOOLEAN
    /\ cPushAfterClose \in BOOLEAN
    /\ sLockHeld \in BOOLEAN
    /\ sQueue \in 0..2
    /\ sRecvDone \in BOOLEAN
    /\ sTerminal \in {"none", "eos", "overflow", "disconnect"}
    /\ sInferring \in BOOLEAN
    /\ sClosed \in BOOLEAN
    /\ wClientEOS \in BOOLEAN
    /\ wServerReset \in {"none", "mid_reset", "eos_reset", "delta"}
    /\ wServerClose \in {"none", "1000", "1008", "1011"}

Init ==
    /\ cState = "streaming"
    /\ cSendQ = 0
    /\ cEosSent = FALSE
    /\ cFinalRecv = FALSE
    /\ cCloseCode = "none"
    /\ cError = FALSE
    /\ cRecvDone = FALSE
    /\ cPushAfterClose = FALSE
    /\ sLockHeld = TRUE
    /\ sQueue = 0
    /\ sRecvDone = FALSE
    /\ sTerminal = "none"
    /\ sInferring = FALSE
    /\ sClosed = FALSE
    /\ wClientEOS = FALSE
    /\ wServerReset = "none"
    /\ wServerClose = "none"

-----------------------------------------------------------------------------
\* 1. Client caller calls push_audio() (confucius_asr.py:854-899)
ClientPushAudio ==
    /\ cState = "streaming"
    /\ IF cError
       THEN /\ cState' = "error"
            /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                           sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                           wClientEOS, wServerReset, wServerClose>>
       ELSE IF cSendQ < 2
            THEN /\ cSendQ' = cSendQ + 1
                 /\ cPushAfterClose' = (cPushAfterClose \/ (cCloseCode # "none"))
                 /\ UNCHANGED <<cState, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone,
                                sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                                wClientEOS, wServerReset, wServerClose>>
            ELSE \* Send queue overflow -> explicit error
                 /\ cError' = TRUE
                 /\ cState' = "error"
                 /\ cRecvDone' = TRUE
                 /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cPushAfterClose,
                                sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                                wClientEOS, wServerReset, wServerClose>>

\* 2. Client sender thread drains one audio frame to server
ClientSendFrameToServer ==
    /\ cSendQ > 0
    /\ cState \in {"streaming", "finishing"}
    /\ ~sRecvDone
    /\ cSendQ' = cSendQ - 1
    /\ IF sQueue < 2
       THEN /\ sQueue' = sQueue + 1
            /\ UNCHANGED <<sRecvDone, sTerminal>>
       ELSE \* Server queue full -> out-of-band overflow terminal
            /\ sRecvDone' = TRUE
            /\ sTerminal' = "overflow"
            /\ UNCHANGED <<sQueue>>
    /\ UNCHANGED <<cState, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sInferring, sClosed, wClientEOS, wServerReset, wServerClose>>

\* 3. Client caller invokes finish() -> sends EOS once sendQ drained (confucius_asr.py:900-957)
ClientStartFinish ==
    /\ cState = "streaming"
    /\ IF cError
       THEN /\ cState' = "error"
            /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                           sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                           wClientEOS, wServerReset, wServerClose>>
       ELSE /\ cState' = "finishing"
            /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                           sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                           wClientEOS, wServerReset, wServerClose>>

ClientSendEOS ==
    /\ cState = "finishing"
    /\ cSendQ = 0
    /\ ~cEosSent
    /\ ~cError
    /\ cEosSent' = TRUE
    /\ wClientEOS' = TRUE
    /\ UNCHANGED <<cState, cSendQ, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                   wServerReset, wServerClose>>

\* 4. Client caller invokes cancel() (confucius_asr.py:996-1025)
ClientCancel ==
    /\ cState \in {"streaming", "finishing"}
    /\ cState' = "cancelled"
    /\ cRecvDone' = TRUE
    /\ IF ~sRecvDone
       THEN /\ sRecvDone' = TRUE
            /\ sTerminal' = "disconnect"
       ELSE UNCHANGED <<sRecvDone, sTerminal>>
    /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cPushAfterClose,
                   sLockHeld, sQueue, sInferring, sClosed, wClientEOS, wServerReset, wServerClose>>

\* 5. Server receiver observes client EOS
ServerReceiveEOS ==
    /\ wClientEOS
    /\ ~sRecvDone
    /\ wClientEOS' = FALSE
    /\ sRecvDone' = TRUE
    /\ sTerminal' = "eos"
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sInferring, sClosed, wServerReset, wServerClose>>

\* 6. Server inference loop processes queued audio frames
ServerStartInfer ==
    /\ ~sClosed /\ ~sInferring
    /\ sQueue > 0
    /\ sQueue' = sQueue - 1
    /\ sInferring' = TRUE
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sRecvDone, sTerminal, sClosed, wClientEOS, wServerReset, wServerClose>>

ServerFinishInfer ==
    /\ sInferring
    /\ sInferring' = FALSE
    /\ wServerReset' \in IF wServerClose = "none" THEN {"delta", "mid_reset"} ELSE {wServerReset}
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sRecvDone, sTerminal, sClosed, wClientEOS, wServerClose>>

\* 7. Server sends terminal response & releases busy_lock (confucius_streaming_server.py:631-707)
ServerHandleTerminal ==
    /\ ~sClosed /\ ~sInferring
    /\ sRecvDone
    /\ sQueue = 0
    /\ sLockHeld' = FALSE
    /\ sClosed' = TRUE
    /\ IF sTerminal = "eos"
       THEN /\ wServerReset' = "eos_reset"
            /\ wServerClose' = "1000"
       ELSE IF sTerminal = "overflow"
            THEN /\ wServerClose' = "1008"
                 /\ UNCHANGED <<wServerReset>>
            ELSE /\ UNCHANGED <<wServerReset, wServerClose>>
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sQueue, sRecvDone, sTerminal, sInferring, wClientEOS>>

\* 7b. Server unexpected mid-stream error (sends CLOSE 1011 and releases lock)
ServerMidstreamError ==
    /\ ~sClosed /\ ~sInferring
    /\ wServerClose = "none"
    /\ sRecvDone' = TRUE
    /\ sTerminal' = "disconnect"
    /\ sLockHeld' = FALSE
    /\ sClosed' = TRUE
    /\ wServerClose' = "1011"
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sQueue, sInferring, wClientEOS, wServerReset>>

\* 8. Client _receiver_loop processes server text frames (confucius_asr.py:818-835)
ClientRecvDataFrame ==
    /\ ~cRecvDone
    /\ wServerReset # "none"
    /\ wServerReset' = "none"
    /\ IF wServerReset = "eos_reset" /\ cEosSent
       THEN cFinalRecv' = TRUE
       ELSE cFinalRecv' = FALSE
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                   wClientEOS, wServerClose>>

\* 9. Client _receiver_loop processes server CLOSE frame (confucius_asr.py:743-746)
ClientRecvCloseFrame ==
    /\ ~cRecvDone
    /\ wServerReset = "none"  \* FIFO: data frames before CLOSE are delivered first
    /\ wServerClose # "none"
    /\ cCloseCode' = wServerClose
    /\ cRecvDone' = TRUE
    /\ IF FixEnabled /\ (wServerClose # "1000" \/ ~cEosSent)
       THEN \* Fixed: any non-1000 close OR premature close before EOS sets _error immediately!
            cError' = TRUE
       ELSE \* Pre-fix bug: sets _close_code and exits receiver WITHOUT setting _error!
            UNCHANGED <<cError>>
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cPushAfterClose,
                   sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                   wClientEOS, wServerReset, wServerClose>>

\* 10. Client finish() evaluates termination contract once _done is set (confucius_asr.py:958-994)
ClientCompleteFinish ==
    /\ cState = "finishing"
    /\ cRecvDone
    /\ IF ~cError /\ cEosSent /\ cFinalRecv /\ cCloseCode = "1000"
       THEN cState' = "done"
       ELSE cState' = "error"
    /\ UNCHANGED <<cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sRecvDone, sTerminal, sInferring, sClosed,
                   wClientEOS, wServerReset, wServerClose>>

\* 11. Client errored while server still open -> TCP disconnect frees server
ClientErrorClosesSocket ==
    /\ cState = "error"
    /\ ~sRecvDone
    /\ sRecvDone' = TRUE
    /\ sTerminal' = "disconnect"
    /\ UNCHANGED <<cState, cSendQ, cEosSent, cFinalRecv, cCloseCode, cError, cRecvDone, cPushAfterClose,
                   sLockHeld, sQueue, sInferring, sClosed, wClientEOS, wServerReset, wServerClose>>

StutterTerminal ==
    /\ cState \in {"done", "cancelled", "error"}
    /\ sClosed
    /\ UNCHANGED vars

Next ==
    \/ ClientPushAudio
    \/ ClientSendFrameToServer
    \/ ClientStartFinish
    \/ ClientSendEOS
    \/ ClientCancel
    \/ ServerReceiveEOS
    \/ ServerStartInfer
    \/ ServerFinishInfer
    \/ ServerHandleTerminal
    \/ ServerMidstreamError
    \/ ClientRecvDataFrame
    \/ ClientRecvCloseFrame
    \/ ClientCompleteFinish
    \/ ClientErrorClosesSocket
    \/ StutterTerminal

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(ClientStartFinish)
    /\ WF_vars(ClientSendFrameToServer)
    /\ WF_vars(ClientSendEOS)
    /\ WF_vars(ServerReceiveEOS)
    /\ WF_vars(ServerStartInfer)
    /\ WF_vars(ServerFinishInfer)
    /\ WF_vars(ServerHandleTerminal)
    /\ WF_vars(ClientRecvDataFrame)
    /\ WF_vars(ClientRecvCloseFrame)
    /\ WF_vars(ClientCompleteFinish)
    /\ WF_vars(ClientErrorClosesSocket)

-----------------------------------------------------------------------------
\* Safety Invariants

NoPushAfterServerClose == ~cPushAfterClose

ServerLockReleasedWhenClosed ==
    sClosed => (~sLockHeld /\ ~sInferring)

StrictTerminationContract ==
    (cState = "done") => (cEosSent /\ cFinalRecv /\ cCloseCode = "1000" /\ ~cError)

\* Liveness: client and server always reach a clean terminal state with lock released
EventuallyTerminatesCleanly ==
    <>(cState \in {"done", "cancelled", "error"} /\ sClosed /\ ~sLockHeld)

=============================================================================
