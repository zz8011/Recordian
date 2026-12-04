--------------------- MODULE SettingsDraftPersistence ----------------------
(***************************************************************************)
(* Formal TLA+ specification of Recordian's SettingsDraft validation and    *)
(* persistence state machine.                                              *)
(*                                                                         *)
(* Source mapping:                                                         *)
(*   - src/recordian/settings_draft.py (_parse_number, SettingsDraft)      *)
(*   - src/recordian/setting_effects.py (combined_setting_effect)          *)
(***************************************************************************)
EXTENDS Integers

CONSTANT FixEnabled

VARIABLES
    dictationStatus,        \* "idle" | "recording" | "transcribing" | "refining"
    draftValue,             \* "valid" | "bool_invalid" | "nan_invalid"
    effectRequired,         \* "immediate" | "next_session" | "restart_required"
    draftDirty,             \* draft differs from saved snapshot or holds new secret
    secretInOrdinaryValues, \* TRUE if secret leaked into ordinary saved/defaults map
    persistedValue,         \* value last written to config file
    restartDispatched,      \* whether persist's restart callback succeeded
    restartWhileBusy,       \* TRUE if restart fired during active dictation
    persistOutcome          \* "none" | "rejected" | "saved_applied" | "saved_manual_restart"

vars == <<dictationStatus, draftValue, effectRequired, draftDirty,
          secretInOrdinaryValues, persistedValue, restartDispatched,
          restartWhileBusy, persistOutcome>>

TypeOK ==
    /\ dictationStatus \in {"idle", "recording", "transcribing", "refining"}
    /\ draftValue \in {"valid", "bool_invalid", "nan_invalid"}
    /\ effectRequired \in {"immediate", "next_session", "restart_required"}
    /\ draftDirty \in BOOLEAN
    /\ secretInOrdinaryValues \in BOOLEAN
    /\ persistedValue \in {"valid", "bool_invalid", "nan_invalid"}
    /\ restartDispatched \in BOOLEAN
    /\ restartWhileBusy \in BOOLEAN
    /\ persistOutcome \in {"none", "rejected", "saved_applied", "saved_manual_restart"}

Init ==
    /\ dictationStatus = "idle"
    /\ draftValue = "valid"
    /\ effectRequired = "immediate"
    /\ draftDirty = FALSE
    /\ secretInOrdinaryValues = FALSE
    /\ persistedValue = "valid"
    /\ restartDispatched = FALSE
    /\ restartWhileBusy = FALSE
    /\ persistOutcome = "none"

ChangeDictationStatus ==
    /\ \E status \in {"idle", "recording", "transcribing", "refining"} :
           dictationStatus' = status
    /\ UNCHANGED <<draftValue, effectRequired, draftDirty, secretInOrdinaryValues,
                   persistedValue, restartDispatched, restartWhileBusy, persistOutcome>>

EditValidField ==
    /\ \E eff \in {"immediate", "next_session", "restart_required"} :
           effectRequired' = eff
    /\ draftValue' = "valid"
    /\ draftDirty' = TRUE
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, secretInOrdinaryValues, persistedValue, restartWhileBusy>>

EditBoolNumericField ==
    /\ draftValue' = "bool_invalid"
    /\ draftDirty' = TRUE
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, effectRequired, secretInOrdinaryValues,
                   persistedValue, restartWhileBusy>>

EditNanNumericField ==
    /\ draftValue' = "nan_invalid"
    /\ draftDirty' = TRUE
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, effectRequired, secretInOrdinaryValues,
                   persistedValue, restartWhileBusy>>

EditSecretKey ==
    /\ draftDirty' = TRUE
    /\ secretInOrdinaryValues' = ~FixEnabled
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, draftValue, effectRequired, persistedValue,
                   restartWhileBusy>>

CancelDraft ==
    /\ draftValue' = persistedValue
    /\ draftDirty' = FALSE
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, effectRequired, secretInOrdinaryValues,
                   persistedValue, restartWhileBusy>>

RestoreDefaults ==
    /\ draftValue' = "valid"
    /\ effectRequired' = "immediate"
    /\ draftDirty' = TRUE
    /\ secretInOrdinaryValues' = FALSE
    /\ restartDispatched' = FALSE
    /\ persistOutcome' = "none"
    /\ UNCHANGED <<dictationStatus, persistedValue, restartWhileBusy>>

Persist ==
    /\ \E apply \in BOOLEAN, restartCbFails \in BOOLEAN :
           IF draftValue = "nan_invalid"
           THEN /\ persistOutcome' = "rejected"
                /\ restartDispatched' = FALSE
                /\ UNCHANGED <<dictationStatus, draftValue, effectRequired, draftDirty,
                               secretInOrdinaryValues, persistedValue, restartWhileBusy>>
           ELSE IF FixEnabled /\ draftValue = "bool_invalid"
                THEN \* Fixed _parse_number rejects bool before persist
                     /\ persistOutcome' = "rejected"
                     /\ restartDispatched' = FALSE
                     /\ UNCHANGED <<dictationStatus, draftValue, effectRequired, draftDirty,
                                    secretInOrdinaryValues, persistedValue, restartWhileBusy>>
                ELSE IF FixEnabled /\ apply /\ dictationStatus # "idle" /\ effectRequired = "restart_required"
                     THEN \* Fixed persist refuses restart-required save while dictation busy
                          /\ persistOutcome' = "rejected"
                          /\ restartDispatched' = FALSE
                          /\ UNCHANGED <<dictationStatus, draftValue, effectRequired, draftDirty,
                                         secretInOrdinaryValues, persistedValue, restartWhileBusy>>
                     ELSE /\ persistedValue' = draftValue
                          /\ draftDirty' = FALSE
                          /\ IF apply /\ effectRequired = "restart_required"
                             THEN IF restartCbFails
                                  THEN /\ restartDispatched' = FALSE
                                       /\ persistOutcome' = "saved_manual_restart"
                                       /\ UNCHANGED <<dictationStatus, draftValue, effectRequired,
                                                      secretInOrdinaryValues, restartWhileBusy>>
                                  ELSE /\ restartDispatched' = TRUE
                                       /\ persistOutcome' = "saved_applied"
                                       /\ restartWhileBusy' = (restartWhileBusy \/ dictationStatus # "idle")
                                       /\ UNCHANGED <<dictationStatus, draftValue, effectRequired,
                                                      secretInOrdinaryValues>>
                             ELSE /\ restartDispatched' = FALSE
                                  /\ persistOutcome' = "saved_applied"
                                  /\ UNCHANGED <<dictationStatus, draftValue, effectRequired,
                                                 secretInOrdinaryValues, restartWhileBusy>>

Next ==
    \/ ChangeDictationStatus
    \/ EditValidField
    \/ EditBoolNumericField
    \/ EditNanNumericField
    \/ EditSecretKey
    \/ CancelDraft
    \/ RestoreDefaults
    \/ Persist

Spec ==
    /\ Init
    /\ [][Next]_vars

-----------------------------------------------------------------------------
\* Safety Invariants

PersistedAlwaysValid == persistedValue = "valid"

NoRestartDuringBusyDictation == ~restartWhileBusy

SecretNeverInOrdinarySnapshot == ~secretInOrdinaryValues

FailedRestartCallbackPreservesSavedConfig ==
    persistOutcome = "saved_manual_restart" =>
        (~restartDispatched /\ persistedValue = "valid" /\ ~draftDirty)

CleanAfterPersist ==
    persistOutcome \in {"saved_applied", "saved_manual_restart"} => ~draftDirty

=============================================================================
