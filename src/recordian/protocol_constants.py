"""Authoritative wire-protocol string vocabularies and immutable outcome/status sets.

Use plain ``str`` constants with ``frozenset[str]`` (never ``str, Enum``) so
formatting into f-strings, logs, and JSON payloads keeps exact wire identity
across Python 3.10+.
"""

from __future__ import annotations

DAEMON_STATUSES: frozenset[str] = frozenset({"idle", "recording", "transcribing", "stopped"})

TRAY_STATUSES: frozenset[str] = frozenset(
    {"idle", "starting", "warming", "recording", "processing", "busy", "error", "stopped"}
)

OVERLAY_STATUSES: frozenset[str] = frozenset({"idle", "recording", "processing", "error"})

DICTATION_BUSY_STATUSES: frozenset[str] = frozenset({"recording", "processing", "busy"})

# Terminal streaming outcomes that forbid any plain CommitText / clipboard fallback.
FALLBACK_SUPPRESSING_OUTCOMES: frozenset[str] = frozenset({"stale", "uncertain", "cancelled", "suppressed"})

# Outcomes treated by TrayApp as an incomplete/lost utterance when final text is empty.
# Note: "cancelled" is intentionally excluded here while AgentHub rejects it below.
INCOMPLETE_UI_OUTCOMES: frozenset[str] = frozenset({"uncertain", "stale", "suppressed"})

# Outcomes rejected by AgentHub before submitting captured voice instructions.
AGENT_REJECT_OUTCOMES: frozenset[str] = frozenset({"uncertain", "stale", "cancelled", "suppressed"})

# Continuous-dictation terminal outcomes that must never be downgraded by cancel_event
# and must retain recovery_text + incomplete=True.
CONTINUOUS_INCOMPLETE_OUTCOMES: frozenset[str] = frozenset({"stale", "uncertain"})

TASK_STATUSES: frozenset[str] = frozenset({"running", "completed", "failed", "cancelled", "interrupted"})

TERMINAL_TASK_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "interrupted"})
