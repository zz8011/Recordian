------------------------ MODULE StreamingCorrection ------------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's StreamingHotwordCorrector and  *)
(* ParticleCorrector background judgment worker, generation/epoch fence,   *)
(* subprocess tracking, and partial-cache timeout contract.                *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/streaming_correction.py                               *)
(*   - src/recordian/particle_correction.py                                *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    gen,                    \* 0..2 generation counter (incremented on cancel/close)
    epoch,                  \* 0..3 epoch counter (incremented on submit/cancel)
    nextId,                 \* 0..3 monotonic request ID
    acceptedId,             \* 0..3 latest accepted request ID
    closed,                 \* _closed flag
    stopped,                \* _stopped flag
    threadAlive,            \* background _loop thread alive
    pendingValid,           \* _pending # None
    pendingGen,
    pendingEpoch,
    pendingId,
    pendingText,            \* 1 | 2
    pendingDropped,
    inflightValid,          \* _inflight # None
    inflightGen,
    inflightEpoch,
    inflightId,
    inflightText,           \* 1 | 2
    inflightDropped,
    inflightPartial,
    procState,              \* "none" | "spawning" | "registered" | "killed"
    cacheGen,               \* [ {1, 2} -> -1..2 ] (-1 = not cached)
    finishWaiting,          \* caller blocked in finish() waiting on _cv
    finishText,             \* 1 | 2
    finishGen,
    finishEpoch,
    staleCacheWrite,        \* TRUE if a stale/dropped/wrong-gen job wrote to cache
    finishStranded          \* TRUE if finish() is waiting while worker thread died

vars == <<
    gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
    pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
    inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
    inflightDropped, inflightPartial, procState, cacheGen,
    finishWaiting, finishText, finishGen, finishEpoch,
    staleCacheWrite, finishStranded
>>

TypeOK ==
    /\ gen \in 0..3
    /\ epoch \in 0..3
    /\ nextId \in 0..3
    /\ acceptedId \in 0..3
    /\ closed \in BOOLEAN
    /\ stopped \in BOOLEAN
    /\ threadAlive \in BOOLEAN
    /\ pendingValid \in BOOLEAN
    /\ pendingGen \in 0..3
    /\ pendingEpoch \in 0..3
    /\ pendingId \in 0..3
    /\ pendingText \in 1..2
    /\ pendingDropped \in BOOLEAN
    /\ inflightValid \in BOOLEAN
    /\ inflightGen \in 0..3
    /\ inflightEpoch \in 0..3
    /\ inflightId \in 0..3
    /\ inflightText \in 1..2
    /\ inflightDropped \in BOOLEAN
    /\ inflightPartial \in BOOLEAN
    /\ procState \in {"none", "spawning", "registered", "killed"}
    /\ cacheGen \in [1..2 -> -1..3]
    /\ finishWaiting \in BOOLEAN
    /\ finishText \in 1..2
    /\ finishGen \in 0..3
    /\ finishEpoch \in 0..3
    /\ staleCacheWrite \in BOOLEAN
    /\ finishStranded \in BOOLEAN

Init ==
    /\ gen = 0
    /\ epoch = 0
    /\ nextId = 0
    /\ acceptedId = 0
    /\ closed = FALSE
    /\ stopped = FALSE
    /\ threadAlive = FALSE
    /\ pendingValid = FALSE
    /\ pendingGen = 0
    /\ pendingEpoch = 0
    /\ pendingId = 0
    /\ pendingText = 1
    /\ pendingDropped = FALSE
    /\ inflightValid = FALSE
    /\ inflightGen = 0
    /\ inflightEpoch = 0
    /\ inflightId = 0
    /\ inflightText = 1
    /\ inflightDropped = FALSE
    /\ inflightPartial = FALSE
    /\ procState = "none"
    /\ cacheGen = [t \in 1..2 |-> -1]
    /\ finishWaiting = FALSE
    /\ finishText = 1
    /\ finishGen = 0
    /\ finishEpoch = 0
    /\ staleCacheWrite = FALSE
    /\ finishStranded = FALSE

JobMatches(t, g, e) ==
    \/ (pendingValid /\ ~pendingDropped /\ pendingText = t /\ pendingGen = g /\ pendingEpoch = e)
    \/ (inflightValid /\ ~inflightDropped /\ inflightText = t /\ inflightGen = g /\ inflightEpoch = e)

-----------------------------------------------------------------------------
\* 1. submit(t) enqueues a new judgment job (streaming_correction.py:597-638)
Submit(t) ==
    /\ ~closed
    /\ ~finishWaiting
    /\ epoch < 3 /\ nextId < 3
    /\ cacheGen[t] # gen
    /\ ~JobMatches(t, gen, epoch)
    /\ epoch' = epoch + 1
    /\ nextId' = nextId + 1
    /\ acceptedId' = nextId + 1
    /\ pendingValid' = TRUE
    /\ pendingGen' = gen
    /\ pendingEpoch' = epoch + 1
    /\ pendingId' = nextId + 1
    /\ pendingText' = t
    /\ pendingDropped' = FALSE
    /\ inflightDropped' = IF inflightValid THEN TRUE ELSE inflightDropped
    /\ procState' = IF inflightValid /\ procState = "registered" THEN "killed" ELSE procState
    /\ threadAlive' = TRUE
    /\ stopped' = FALSE
    /\ UNCHANGED <<gen, closed, inflightValid, inflightGen, inflightEpoch, inflightId,
                   inflightText, inflightPartial, cacheGen, finishWaiting, finishText,
                   finishGen, finishEpoch, staleCacheWrite, finishStranded>>

\* 2. Worker _loop dequeues _pending -> _inflight (streaming_correction.py:898-913)
WorkerDequeue ==
    /\ threadAlive
    /\ pendingValid
    /\ ~inflightValid
    /\ pendingValid' = FALSE
    /\ inflightValid' = TRUE
    /\ inflightGen' = pendingGen
    /\ inflightEpoch' = pendingEpoch
    /\ inflightId' = pendingId
    /\ inflightText' = pendingText
    /\ inflightDropped' = pendingDropped
    /\ inflightPartial' = FALSE
    /\ procState' = "none"
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   cacheGen, finishWaiting, finishText, finishGen, finishEpoch,
                   staleCacheWrite, finishStranded>>

\* 3. Worker spawns subprocess & registers via _register_proc (streaming_correction.py:1086-1091)
WorkerSpawnProc ==
    /\ threadAlive /\ inflightValid
    /\ ~inflightDropped
    /\ procState = "none"
    /\ procState' = "spawning"
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, inflightPartial, cacheGen, finishWaiting, finishText,
                   finishGen, finishEpoch, staleCacheWrite, finishStranded>>

WorkerRegisterProc ==
    /\ threadAlive /\ inflightValid
    /\ procState = "spawning"
    /\ IF inflightDropped \/ closed
       THEN procState' = "killed"
       ELSE procState' = "registered"
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, inflightPartial, cacheGen, finishWaiting, finishText,
                   finishGen, finishEpoch, staleCacheWrite, finishStranded>>

\* 4. Worker publishes partial verdict mid-job (streaming_correction.py:850-861)
WorkerPublishPartial ==
    /\ threadAlive /\ inflightValid
    /\ ~inflightDropped /\ inflightGen = gen /\ inflightEpoch = epoch
    /\ ~inflightPartial
    /\ inflightPartial' = TRUE
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, procState, cacheGen, finishWaiting, finishText,
                   finishGen, finishEpoch, staleCacheWrite, finishStranded>>

\* 5a. Worker completes _judge() normally (streaming_correction.py:935-945)
WorkerCompleteNormal ==
    /\ threadAlive /\ inflightValid
    /\ procState \in {"none", "registered", "killed"}
    /\ LET canStore == (~inflightDropped /\ inflightGen = gen /\ inflightEpoch = epoch /\ inflightId = acceptedId)
       IN /\ cacheGen' = IF canStore THEN [cacheGen EXCEPT ![inflightText] = gen] ELSE cacheGen
          /\ staleCacheWrite' = (staleCacheWrite \/ (canStore /\ (closed \/ inflightDropped)))
    /\ inflightValid' = FALSE
    /\ procState' = "none"
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightGen, inflightEpoch, inflightId, inflightText, inflightDropped,
                   inflightPartial, finishWaiting, finishText, finishGen, finishEpoch, finishStranded>>

\* 5b. Worker _judge() raises an unexpected exception! (streaming_correction.py:925)
WorkerJudgeRaises ==
    /\ threadAlive /\ inflightValid
    /\ procState \in {"none", "registered", "killed"}
    /\ IF FixEnabled
       THEN \* Fixed: try/except/finally clears _inflight and _proc, notifies _cv, keeps worker alive!
            /\ inflightValid' = FALSE
            /\ procState' = "none"
            /\ UNCHANGED <<threadAlive, finishStranded>>
       ELSE \* Pre-fix bug: unhandled exception kills worker thread, leaves _inflight stuck,
            \* never notifies _cv -> finish() stranded until timeout!
            /\ threadAlive' = FALSE
            /\ finishStranded' = (finishStranded \/ finishWaiting)
            /\ UNCHANGED <<inflightValid, procState>>
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightGen, inflightEpoch, inflightId, inflightText, inflightDropped,
                   inflightPartial, cacheGen, finishWaiting, finishText, finishGen, finishEpoch,
                   staleCacheWrite>>

\* 6. Caller enters finish(t) waiting on _cv (streaming_correction.py:648-680)
FinishEnter(t) ==
    /\ ~closed /\ ~finishWaiting
    /\ JobMatches(t, gen, epoch)
    /\ finishWaiting' = TRUE
    /\ finishText' = t
    /\ finishGen' = gen
    /\ finishEpoch' = epoch
    /\ finishStranded' = (finishStranded \/ ~threadAlive)
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, inflightPartial, procState, cacheGen, staleCacheWrite>>

FinishReturnReady ==
    /\ finishWaiting
    /\ (cacheGen[finishText] = finishGen \/ closed \/ gen # finishGen \/ ~JobMatches(finishText, finishGen, finishEpoch))
    /\ finishWaiting' = FALSE
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, inflightPartial, procState, cacheGen,
                   finishText, finishGen, finishEpoch, staleCacheWrite, finishStranded>>

FinishTimeout ==
    /\ finishWaiting
    /\ JobMatches(finishText, finishGen, finishEpoch)
    /\ ~closed /\ gen = finishGen
    /\ LET hasPartial == (inflightValid /\ ~inflightDropped /\ inflightPartial /\
                          inflightText = finishText /\ inflightGen = finishGen /\ inflightEpoch = finishEpoch)
       IN cacheGen' = IF hasPartial THEN [cacheGen EXCEPT ![finishText] = gen] ELSE cacheGen
    /\ pendingDropped' = IF pendingValid /\ pendingText = finishText /\ pendingGen = finishGen /\ pendingEpoch = finishEpoch
                         THEN TRUE ELSE pendingDropped
    /\ inflightDropped' = IF inflightValid /\ inflightText = finishText /\ inflightGen = finishGen /\ inflightEpoch = finishEpoch
                          THEN TRUE ELSE inflightDropped
    /\ procState' = IF procState = "registered" THEN "killed" ELSE procState
    /\ finishWaiting' = FALSE
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped, threadAlive,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightPartial, finishText, finishGen, finishEpoch, staleCacheWrite, finishStranded>>

\* 7. cancel() bumps generation & epoch, drops pending/inflight, kills proc, clears cache
Cancel ==
    /\ ~closed
    /\ gen < 2 /\ epoch < 3
    /\ gen' = gen + 1
    /\ epoch' = epoch + 1
    /\ acceptedId' = 0
    /\ pendingValid' = FALSE
    /\ inflightDropped' = IF inflightValid THEN TRUE ELSE inflightDropped
    /\ procState' = IF procState = "registered" THEN "killed" ELSE procState
    /\ cacheGen' = [t \in 1..2 |-> -1]
    /\ UNCHANGED <<nextId, closed, stopped, threadAlive,
                   pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightPartial, finishWaiting, finishText, finishGen, finishEpoch,
                   staleCacheWrite, finishStranded>>

\* 8. close() permanently stops worker & clears state (streaming_correction.py:702-724)
Close ==
    /\ ~closed
    /\ closed' = TRUE
    /\ stopped' = TRUE
    /\ gen' = gen + 1
    /\ pendingValid' = FALSE
    /\ inflightDropped' = IF inflightValid THEN TRUE ELSE inflightDropped
    /\ procState' = IF procState = "registered" THEN "killed" ELSE procState
    /\ cacheGen' = [t \in 1..2 |-> -1]
    /\ UNCHANGED <<epoch, nextId, acceptedId, threadAlive,
                   pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightPartial, finishWaiting, finishText, finishGen, finishEpoch,
                   staleCacheWrite, finishStranded>>

WorkerExitStopped ==
    /\ threadAlive /\ stopped /\ ~pendingValid /\ ~inflightValid
    /\ threadAlive' = FALSE
    /\ UNCHANGED <<gen, epoch, nextId, acceptedId, closed, stopped,
                   pendingValid, pendingGen, pendingEpoch, pendingId, pendingText, pendingDropped,
                   inflightValid, inflightGen, inflightEpoch, inflightId, inflightText,
                   inflightDropped, inflightPartial, procState, cacheGen,
                   finishWaiting, finishText, finishGen, finishEpoch, staleCacheWrite, finishStranded>>

StutterClosed ==
    /\ closed /\ ~threadAlive /\ ~finishWaiting /\ ~inflightValid
    /\ UNCHANGED vars

Next ==
    \/ (\E t \in 1..2 : Submit(t))
    \/ WorkerDequeue
    \/ WorkerSpawnProc
    \/ WorkerRegisterProc
    \/ WorkerPublishPartial
    \/ WorkerCompleteNormal
    \/ WorkerJudgeRaises
    \/ (\E t \in 1..2 : FinishEnter(t))
    \/ FinishReturnReady
    \/ FinishTimeout
    \/ Cancel
    \/ Close
    \/ WorkerExitStopped
    \/ StutterClosed

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(WorkerDequeue)
    /\ WF_vars(WorkerRegisterProc)
    /\ WF_vars(WorkerCompleteNormal)
    /\ WF_vars(FinishReturnReady)
    /\ WF_vars(WorkerExitStopped)

-----------------------------------------------------------------------------
\* Safety Invariants

NoStaleCacheWrite == ~staleCacheWrite

CacheOnlyCurrentGen ==
    \A t \in 1..2 : cacheGen[t] = -1 \/ cacheGen[t] = gen

NoLeakedInflightWhenWorkerDead ==
    ~threadAlive => ~inflightValid

NoOrphanProcWhenIdle ==
    ~inflightValid => procState = "none"

NoFinishStrandedOnDeadWorker == ~finishStranded

\* Liveness: any waiting finish() eventually returns
FinishAlwaysBounded ==
    [](finishWaiting => <>(~finishWaiting))

=============================================================================
