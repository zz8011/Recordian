from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from ctypes.util import find_library
from dataclasses import dataclass
from shutil import which
from typing import cast

from . import native_bus
from .exceptions import CommitError

logger = logging.getLogger(__name__)

_CLIPBOARD_SETTLE_DELAY_S = 0.22
_POST_PASTE_OWNER_HOLD_S = 0.18
_PASTE_TO_ENTER_DELAY_S = 0.12
_PASTE_TO_ENTER_DELAY_TERMINAL_S = 0.0
_PASTE_TO_ENTER_DELAY_ELECTRON_S = 0.22
_XTEST_LOOKUP_UNSET = object()
_XTEST_LIBS: tuple[ctypes.CDLL, ctypes.CDLL] | None | object = _XTEST_LOOKUP_UNSET


@dataclass(slots=True)
class CommitResult:
    backend: str
    committed: bool
    detail: str = ""
    # Structured terminal state for streaming composition sessions:
    # ""         - not a composition-session result (plain commit path)
    # "committed"  - the write was confirmed by the addon
    # "stale"      - session invalidated (focus lost / reset / user typed /
    #                foreign preedit / destroyed); nothing was written by us
    # "uncertain"  - transport failure after a possibly-applied write
    #                (timeout, lost reply); the write state is unknown
    # "cancelled"  - preedit cleared without committing (our own choice)
    # "buffered"   - segment write was refused before any write; the bound
    #                composition remains live for one final CommitSession
    outcome: str = ""


class TextCommitter:
    backend_name = "base"

    def commit(self, text: str) -> CommitResult:
        raise NotImplementedError


class NoopCommitter(TextCommitter):
    backend_name = "none"

    def commit(self, text: str) -> CommitResult:
        return CommitResult(backend=self.backend_name, committed=False, detail="disabled")


class StdoutCommitter(TextCommitter):
    backend_name = "stdout"

    def commit(self, text: str) -> CommitResult:
        print(text, file=sys.stderr)
        return CommitResult(backend=self.backend_name, committed=False, detail="printed_to_stderr")

    def delete_chars(self, count: int) -> CommitResult:
        n = max(0, int(count))
        return CommitResult(backend=self.backend_name, committed=False, detail=f"backspace:{n}")


_FCITX_SERVICE = "org.fcitx.Fcitx5"
_FCITX_PATH = "/recordian"
_FCITX_INTERFACE = "org.fcitx.Fcitx.Recordian1"
_FCITX_CALL_TIMEOUT_S = 2.0

# Machine-recognizable DBus error names used by the Recordian fcitx addon.
# ``busctl`` strips the structured error name from its stderr (it only prints
# ``Call failed: <message>``), so the addon embeds the full error name in the
# message text itself and this parser recovers it from any transport
# (busctl message text, gdbus ``GDBus.Error:<name>:`` lines, or legacy
# stderr that still contained the name). Safety decisions below NEVER rely
# on guessing English prose — only on this token or on fail-closed defaults.
_DBUS_ERROR_NAME_RE = re.compile(
    r"(?<![A-Za-z0-9_.])org\.fcitx\.Fcitx\.Recordian\.Error\."
    r"([A-Za-z0-9_]+)(?![A-Za-z0-9_.])"
)


def _parse_dbus_error_name(message: str) -> str:
    """Return the short Recordian addon error name embedded in *message*.

    Returns "" when no structured name is present (older addon or a plain
    transport failure). Callers must treat "" as "unknown" and fail closed.
    """
    match = _DBUS_ERROR_NAME_RE.search(str(message or ""))
    return match.group(1) if match else ""


def _dbus_exception_error_name(error: Exception) -> str:
    """Prefer the structured error name; only legacy errors use message text.

    A present but empty, foreign or invalid structured field is unknown. It
    must never inherit a safety classification from words in the message.
    """
    if hasattr(error, "dbus_error_name"):
        name = error.dbus_error_name
        prefix = "org.fcitx.Fcitx.Recordian.Error."
        if isinstance(name, str) and name.startswith(prefix):
            short = name[len(prefix) :]
            if re.fullmatch(r"[A-Za-z0-9_]+", short):
                return short
        return ""
    return _parse_dbus_error_name(str(error))


def _fcitx_channel_available() -> bool:
    """Return True when the Recordian fcitx addon is answering on the session bus."""
    transport = native_bus.get_transport()
    if transport is not None:
        try:
            return transport.call("Ping", "", [], timeout_ms=400) == "ok"
        except (CommitError, OSError):
            return False
    if not which("busctl"):
        return False
    try:
        result = subprocess.run(
            ["busctl", "--user", "call", _FCITX_SERVICE, _FCITX_PATH, _FCITX_INTERFACE, "Ping"],
            capture_output=True,
            text=True,
            timeout=0.4,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "ok" in result.stdout


def _parse_busctl_string(output: str) -> str:
    """Decode the string value from a ``busctl call`` reply.

    ``busctl --user call ... Ping`` prints the return value in its typed
    display format, e.g. ``s "ok"`` (signature letter, then a C-style
    quoted string). JSON replies (``--json=short``) look like
    ``{"type":"s","data":"committed ..."}``. Plain quoted values without
    the signature prefix are accepted too, so hand-crafted stubs keep
    working.

    Returns the decoded string; never raises.
    """
    import json
    import re

    text = str(output or "").strip()
    if not text:
        return ""
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return text
        if isinstance(payload, dict) and payload.get("type") == "s":
            data = payload.get("data", "")
            return data if isinstance(data, str) else text
        return text
    match = re.match(r"^([a-z]{1,3})\s+(.*)$", text, re.S)
    if match and match.group(2).startswith('"'):
        # Typed display format: 's "value"'. The quoted part is a C-style
        # string; json.loads handles \", \\, \uXXXX escapes the same way.
        text = match.group(2).strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
        return text[1:-1]
    return text


def _fcitx_busctl_call(method: str, signature: str, args: Sequence[str]) -> str:
    """Call a method on the Recordian fcitx addon and return its stdout string."""
    transport = native_bus.get_transport()
    if transport is not None:
        return transport.call(method, signature, args, timeout_ms=int(_FCITX_CALL_TIMEOUT_S * 1000))
    if not which("busctl"):
        raise CommitError("busctl not found")
    cmd = ["busctl", "--user", "call", _FCITX_SERVICE, _FCITX_PATH, _FCITX_INTERFACE, method]
    if signature:
        cmd.append(signature)
    cmd.extend(str(arg) for arg in args)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_FCITX_CALL_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommitError(f"{method}: timed out after {_FCITX_CALL_TIMEOUT_S}s") from exc
    except OSError as exc:
        raise CommitError(f"{method}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "fcitx call failed").strip()
        raise CommitError(f"{method}: {detail}")
    return _parse_busctl_string(result.stdout or "")


class FcitxStreamingSession:
    """Explicit composition session bound to one focused InputContext.

    Created by :meth:`FcitxCommitter.begin_composition`. Updates replace the
    client preedit of the *bound* context only; commit writes the final text
    exactly once; cancel clears the preedit without committing. The fcitx
    addon invalidates the session on focus loss, context destruction, user
    key input, or sensitive-capability changes — in that case ``active``
    goes False and further calls are safe no-ops that report the failure.
    """

    def __init__(
        self,
        committer: FcitxCommitter,
        token: str,
        *,
        preedit_capable: bool,
        info: str = "",
        supports_segments: bool = False,
        supports_buffered_continuous: bool = False,
    ) -> None:
        self.committer = committer
        self.token = token
        self.preedit_capable = preedit_capable
        self.info = info
        # True only when BeginSession's descriptor carried segments=1.
        # Older bridges omit the marker and keep the short-session API.
        self.supports_segments = bool(supports_segments)
        self.supports_buffered_continuous = bool(supports_buffered_continuous)
        self.stale_reason = ""
        self._closed = False
        self._next_segment = 1
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return not self._closed

    def _mark_stale(self, reason: str) -> None:
        if not self.stale_reason:
            self.stale_reason = reason

    def update_preedit(self, text: str) -> CommitResult:
        with self._lock:
            if self._closed:
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail=f"preedit_stale:{self.stale_reason or 'closed'}",
                    outcome="stale",
                )
        try:
            detail = _fcitx_busctl_call("UpdatePreedit", "ss", [self.token, str(text)])
        except (CommitError, OSError) as exc:
            # Fail closed on EVERY failure: real ``busctl`` strips the DBus
            # error name from stderr (only "Call failed: unknown session"
            # survives), so string-matching "StaleSession" is unreliable.
            # A preedit update that could not be confirmed means the liveness
            # of the bound context is unknown — the session is invalidated
            # and no later commit / fallback may write anywhere.
            message = str(exc)
            reason = _dbus_exception_error_name(exc) or "session_invalidated"
            with self._lock:
                self._closed = True
            self._mark_stale(reason)
            # Best-effort cleanup of the addon-side session: the update may
            # have been APPLIED before the reply was lost, so the server-side
            # preedit would linger until its 120 s TTL (and GTK toolkits may
            # auto-commit it on focus-out). Cancel the ORIGINAL token once,
            # exactly like commit() does on an uncertain failure — the
            # session is never reopened and the commit is never retried.
            # If the cleanup itself fails the diagnostics keep the
            # uncertainty: not every toolkit rolls back, so this is a best
            # effort, not a guarantee.
            try:
                _fcitx_busctl_call("CancelSession", "s", [self.token])
                message = f"{message};preedit_cancelled"
            except (CommitError, OSError):
                message = f"{message};preedit_may_linger"
            return CommitResult(
                backend="fcitx",
                committed=False,
                detail=f"preedit_stale:{reason}:{message}",
                outcome="stale",
            )
        if "segments=0" in detail.split():
            # The Wayland client revealed a composition echo that cannot
            # prove intermediate writes. This is a one-way capability change.
            with self._lock:
                self.supports_segments = False
                self.supports_buffered_continuous = self.preedit_capable
        return CommitResult(backend="fcitx", committed=True, detail=detail, outcome="committed")

    def commit_segment(self, text: str) -> CommitResult:
        """Commit one continuous chunk on the original token.

        Sequence starts at 1 and increases only for a call this client
        actually sends. The addon accepts only that exact next sequence.
        A duplicate, a skip, a stale guard, or a lost reply closes this
        client. Nothing is retried, the session is not reopened, and
        CommitText / CommitSession are not used as a fallback. A confirmed
        segment leaves the same token active for a later final commit.
        """
        with self._lock:
            if self._closed:
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail=f"segment_stale:{self.stale_reason or 'closed'}",
                    outcome="stale",
                )
            if not self.supports_segments:
                # Short-session bridges have no CommitSegment. Leave this
                # client open so CommitSession can still finish the utterance.
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail="segments_unsupported",
                    outcome="stale",
                )
            sequence = self._next_segment
            # Reserve the sequence before the call. On failure the client
            # closes, so the number is never reused and never skipped ahead
            # by a follow-up call.
            self._next_segment = sequence + 1
        try:
            detail = _fcitx_busctl_call("CommitSegment", "sus", [self.token, str(sequence), str(text)])
        except (CommitError, OSError) as exc:
            message = str(exc)
            error_name = _dbus_exception_error_name(exc)
            if error_name == "SegmentsUnsafe":
                # The addon rejected this segment BEFORE commitString and
                # retained the token. Keep the shown preedit and finish in
                # buffered mode; a lost/unknown reply never takes this path.
                with self._lock:
                    self.supports_segments = False
                    self.supports_buffered_continuous = self.preedit_capable
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail="segments_unsafe_buffered",
                    outcome="buffered",
                )
            stale = error_name == "StaleSession"
            with self._lock:
                self._closed = True
            if stale:
                self._mark_stale("session_invalidated")
            elif error_name == "BadSequence":
                self._mark_stale("bad_sequence")
            else:
                # Timeout or a reply with no structured name: the segment
                # may already have been written. Terminal uncertain.
                self._mark_stale("segment_failed")
            if not stale:
                try:
                    _fcitx_busctl_call("CancelSession", "s", [self.token])
                    message = f"{message};preedit_cancelled"
                except (CommitError, OSError):
                    message = f"{message};preedit_may_linger"
            outcome = "stale" if (stale or error_name == "BadSequence") else "uncertain"
            return CommitResult(
                backend="fcitx",
                committed=False,
                detail=f"segment_failed:{message}",
                outcome=outcome,
            )
        # The addon names the sequence it accepted: "segment <n> ".
        # "segment 1 " must not accept "segment 12 " or "segment 2 ".
        ack_prefix = f"segment {sequence} "
        if not str(detail).startswith(ack_prefix):
            with self._lock:
                self._closed = True
            self._mark_stale("segment_unconfirmed")
            try:
                _fcitx_busctl_call("CancelSession", "s", [self.token])
                detail = f"{detail};preedit_cancelled"
            except (CommitError, OSError):
                detail = f"{detail};preedit_may_linger"
            return CommitResult(
                backend="fcitx",
                committed=False,
                detail=f"segment_failed:{detail}",
                outcome="uncertain",
            )
        return CommitResult(
            backend="fcitx",
            committed=True,
            detail=detail,
            outcome="committed",
        )

    def commit(self, text: str) -> CommitResult:
        with self._lock:
            if self._closed:
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail=f"commit_stale:{self.stale_reason or 'closed'}",
                    outcome="stale",
                )
            self._closed = True
        try:
            detail = _fcitx_busctl_call("CommitSession", "ss", [self.token, str(text)])
        except (CommitError, OSError) as exc:
            message = str(exc)
            # Native structured names are authoritative. Legacy busctl uses
            # the exact addon name embedded in its message. Without
            # a recognizable name the outcome stays "uncertain" — the reply
            # may have been lost after the write was applied — which
            # suppresses every fallback just like "stale".
            stale = _dbus_exception_error_name(exc) == "StaleSession"
            self._mark_stale("session_invalidated" if stale else "commit_failed")
            if not stale:
                # Uncertain transport failure: the addon-side session may
                # still be alive with our preedit showing. Cancel it so no
                # residue is left behind; never retry with a plain commit.
                try:
                    _fcitx_busctl_call("CancelSession", "s", [self.token])
                    message = f"{message};preedit_cancelled"
                except (CommitError, OSError):
                    message = f"{message};preedit_may_linger"
            return CommitResult(
                backend="fcitx",
                committed=False,
                detail=f"commit_failed:{message}",
                outcome="stale" if stale else "uncertain",
            )
        committed = detail.startswith("committed") or detail == "cleared"
        if not committed:
            self._mark_stale(detail or "no_commit")
        return CommitResult(
            backend="fcitx",
            committed=committed,
            detail=detail,
            outcome="committed" if committed else "uncertain",
        )

    def cancel(self) -> CommitResult:
        with self._lock:
            if self._closed:
                # A closed session already sent its one best-effort
                # CancelSession (uncertain commit / failed preedit update) or
                # was consumed server-side (committed / definitively stale):
                # never resend, never reopen.
                return CommitResult(
                    backend="fcitx",
                    committed=False,
                    detail="cancel_noop:closed",
                    outcome="cancelled",
                )
            self._closed = True
        try:
            detail = _fcitx_busctl_call("CancelSession", "s", [self.token])
        except (CommitError, OSError) as exc:
            return CommitResult(
                backend="fcitx",
                committed=False,
                detail=f"cancel_failed:{exc}",
                outcome="uncertain",
            )
        return CommitResult(backend="fcitx", committed=True, detail=detail, outcome="cancelled")


class CompositionRefusedError(CommitError):
    """A composition-capable backend refused to start a session.

    Raised when the fcitx addon is present (the channel answered Ping) but
    BeginSession failed — the focused context shows a user composition
    (ExistingPreedit), there is no focused/non-sensitive context
    (NoInputContext), the session table is full (SessionBusy), or the
    transport failed mid-call (timeout: a session may even have been
    created we no longer control). In ALL of these cases the backend
    *does* support composition; falling back to a plain CommitText /
    clipboard commit would write over the user's preedit or into a new
    focus, so callers must treat this as terminal ("suppressed"): zero
    commits, zero backspaces, no local fallback for this utterance.
    """

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason or _parse_dbus_error_name(message)


class FcitxCommitter(TextCommitter):
    """Commit a finished string through the fcitx Recordian addon.

    The addon calls InputContext::commitString on the focused context. This
    bypasses Rime, so it does not update the Rime user dictionary.

    Streaming callers should use :meth:`begin_composition` instead of
    repeated ``commit``: it binds one focused InputContext, streams preedit
    updates to it and commits exactly once, without re-focusing windows.
    """

    backend_name = "fcitx"

    def __init__(
        self,
        target_window_id: int | None = None,
        *,
        streaming: bool = False,
        target_window_address: str = "",
        target_xwayland: bool | None = None,
    ) -> None:
        self.target_window_id = target_window_id
        self.streaming = bool(streaming)
        self.target_window_address = target_window_address
        self.target_xwayland = target_xwayland
        self._focused_once = False

    def begin_composition(self, initial_preview: str = "") -> FcitxStreamingSession:
        """Bind a streaming composition session to the focused InputContext.

        Raises :class:`CompositionRefusedError` (a ``CommitError``) when the
        addon refuses or the call fails: fcitx has no focused non-sensitive
        input context, the context already shows the user's own preedit, the
        session table is full, or the reply was lost. All of these mean the
        backend supports composition but will not serve this utterance —
        callers must suppress every fallback write, not degrade to plain
        CommitText.
        """
        try:
            descriptor = _fcitx_busctl_call("BeginSession", "s", [str(initial_preview)])
        except CommitError as exc:
            raise CompositionRefusedError(
                f"fcitx BeginSession refused: {exc}", reason=_dbus_exception_error_name(exc)
            ) from exc
        parts = descriptor.split()
        if not parts:
            raise CompositionRefusedError("fcitx BeginSession returned empty descriptor")
        token = parts[0]
        preedit_capable = "preedit=1" in parts[1:]
        # Exact field. Older bridges omit it; "segments=10" must not match.
        supports_segments = "segments=1" in parts[1:]
        supports_buffered_continuous = "segments=0" in parts[1:] and preedit_capable
        return FcitxStreamingSession(
            self,
            token,
            preedit_capable=preedit_capable,
            supports_segments=supports_segments,
            supports_buffered_continuous=supports_buffered_continuous,
            info=descriptor,
        )

    def commit(self, text: str) -> CommitResult:
        if text == "":
            return CommitResult(backend=self.backend_name, committed=True, detail="empty")
        if native_bus.get_transport() is None and not which("busctl"):
            raise CommitError("busctl not found")
        if isinstance(self.target_window_id, int) and which("xdotool") and not (self.streaming and self._focused_once):
            # Focus once. Repeating it on every partial makes the caret stutter.
            _xdotool_focus_window(self.target_window_id)
            time.sleep(0.05)
            self._focused_once = True
        try:
            detail = _fcitx_busctl_call("CommitText", "s", [text])
        except CommitError:
            raise
        return CommitResult(backend=self.backend_name, committed=True, detail=detail or "committed")

    def delete_chars(self, count: int) -> CommitResult:
        n = max(0, int(count))
        if n <= 0:
            return CommitResult(backend=self.backend_name, committed=True, detail="backspace:0")

        address = self.target_window_address
        if isinstance(address, str) and address:
            from .wayland_desktop import desktop_query

            try:
                active = desktop_query("activewindow")
            except (CommitError, OSError, ValueError, subprocess.SubprocessError) as exc:
                return CommitResult(backend=self.backend_name, committed=False, detail=f"backspace_failed:{exc}")
            if active.get("address") != address:
                return CommitResult(backend=self.backend_name, committed=False, detail="backspace_failed:focus_changed")
            if not active.get("xwayland", True):
                return WTypeCommitter().delete_chars(n)
            return XDoToolCommitter(
                target_window_id=self.target_window_id if isinstance(self.target_window_id, int) else None,
                streaming=True,
            ).delete_chars(n)

        is_explicit_xwayland = self.target_xwayland is True
        is_native_wayland = self.target_xwayland is False or (
            not is_explicit_xwayland and _is_wayland_session() and bool(which("wtype"))
        )
        if is_native_wayland and not is_explicit_xwayland:
            return WTypeCommitter().delete_chars(n)
        return XDoToolCommitter(
            target_window_id=self.target_window_id if isinstance(self.target_window_id, int) else None,
            streaming=True,
        ).delete_chars(n)


class WTypeCommitter(TextCommitter):
    backend_name = "wtype"

    def commit(self, text: str) -> CommitResult:
        if not which("wtype"):
            raise CommitError("wtype not found in PATH")
        _run_command(["wtype", "--", text])
        return CommitResult(backend=self.backend_name, committed=True)

    def delete_chars(self, count: int) -> CommitResult:
        n = max(0, int(count))
        if n <= 0:
            return CommitResult(backend=self.backend_name, committed=True, detail="backspace:0")
        if not which("wtype"):
            raise CommitError("wtype not found in PATH")
        cmd = ["wtype"]
        for _ in range(n):
            cmd.extend(["-k", "BackSpace"])
        _run_command(cmd)
        return CommitResult(backend=self.backend_name, committed=True, detail=f"backspace:{n}")


class XDoToolCommitter(TextCommitter):
    """xdotool type — fallback for apps that don't handle clipboard paste well."""

    backend_name = "xdotool"

    def __init__(self, target_window_id: int | None = None, *, streaming: bool = False) -> None:
        self.target_window_id = target_window_id
        self.streaming = bool(streaming)
        self._focused_once = False

    def _ensure_focus(self) -> None:
        if not isinstance(self.target_window_id, int):
            return
        if self.streaming and self._focused_once:
            return
        _xdotool_focus_window(self.target_window_id)
        time.sleep(0.04 if self.streaming else 0.12)
        self._focused_once = True

    def commit(self, text: str) -> CommitResult:
        if not which("xdotool"):
            raise CommitError("xdotool not found in PATH")
        self._ensure_focus()
        delay = "0" if self.streaming else "1"
        _run_command(["xdotool", "type", "--delay", delay, "--clearmodifiers", "--", text])
        return CommitResult(backend=self.backend_name, committed=True)

    def delete_chars(self, count: int) -> CommitResult:
        n = max(0, int(count))
        if n <= 0:
            return CommitResult(backend=self.backend_name, committed=True, detail="backspace:0")
        if not which("xdotool"):
            raise CommitError("xdotool not found in PATH")
        self._ensure_focus()
        if _send_backspaces_via_xtest(n, window_id=None):
            return CommitResult(backend=self.backend_name, committed=True, detail=f"backspace:{n}:xtest")
        _run_command(["xdotool", "key", "--clearmodifiers", "--repeat", str(n), "--delay", "0", "BackSpace"])
        return CommitResult(backend=self.backend_name, committed=True, detail=f"backspace:{n}")


def send_paste_shortcut(*, target_window_id: int | None = None) -> CommitResult:
    if not which("xdotool"):
        raise CommitError("xdotool not found in PATH")
    shortcut = _resolve_paste_shortcut()
    if shortcut == "ctrl+v" and target_window_id is not None and _is_terminal_window(target_window_id):
        shortcut = "ctrl+shift+v"
    _xdotool_key(shortcut, window_id=target_window_id)
    detail = f"paste_only:{shortcut}"
    if target_window_id is not None:
        detail += f" wid:{target_window_id}"
    return CommitResult(backend="paste-only", committed=True, detail=detail)


def send_hard_enter(committer: TextCommitter) -> CommitResult:
    """Send a real Enter key event (not text newline) via current commit backend."""
    backend = getattr(committer, "backend_name", "unknown")
    try:
        target_committer = _resolve_hard_enter_committer(committer)
        target_backend = str(getattr(target_committer, "backend_name", backend)).strip().lower()

        if target_backend in {"none", "stdout"}:
            return CommitResult(backend=backend, committed=False, detail="hard_enter_unsupported_backend")
        if target_backend == "macos-pasteboard":
            from .macos.commit import MacPasteboardCommitter

            if isinstance(target_committer, MacPasteboardCommitter):
                return target_committer.send_enter()

        address = getattr(target_committer, "target_window_address", "")
        if not address and target_backend == "wayland-clipboard":
            address = getattr(target_committer, "address", "")
        if isinstance(address, str) and address:
            from .wayland_desktop import desktop_query

            active = desktop_query("activewindow")
            if active.get("address") != address:
                return CommitResult(backend=backend, committed=False, detail="hard_enter_failed:focus_changed")
            if target_backend in {"fcitx", "wayland-clipboard"}:
                # Rich editors finish composition asynchronously after the
                # Fcitx commit call. Enter during that interval selects an
                # IME candidate or inserts a line break instead of submitting.
                time.sleep(0.12)
                active = desktop_query("activewindow")
                if active.get("address") != address:
                    return CommitResult(backend=backend, committed=False, detail="hard_enter_failed:focus_changed")
            if not active.get("xwayland", True):
                if not which("wtype"):
                    raise CommitError("wtype not found in PATH")
                _run_command(["wtype", "-k", "Return"])
                return CommitResult(backend=backend, committed=True, detail="hard_enter_sent:wayland")

        if target_backend == "wtype":
            if not which("wtype"):
                raise CommitError("wtype not found in PATH")
            _run_command(["wtype", "-k", "Return"])
            return CommitResult(backend=backend, committed=True, detail="hard_enter_sent")

        if target_backend == "fcitx" and not (isinstance(address, str) and address):
            is_explicit_xwayland = getattr(target_committer, "target_xwayland", None) is True
            is_native_wayland = getattr(target_committer, "target_xwayland", None) is False or (
                not is_explicit_xwayland and _is_wayland_session()
            )
            if is_native_wayland and not is_explicit_xwayland:
                if which("wtype"):
                    time.sleep(0.12)
                    _run_command(["wtype", "-k", "Return"])
                    return CommitResult(backend=backend, committed=True, detail="hard_enter_sent:wayland")
                if getattr(target_committer, "target_xwayland", None) is False:
                    raise CommitError("wtype not found in PATH")

        if (
            target_backend == "fcitx"
            or target_backend.startswith("xdotool")
            or target_backend in {"auto", "auto-fallback", "fallback"}
        ):
            if not which("xdotool"):
                raise CommitError("xdotool not found in PATH")
            wid = getattr(target_committer, "target_window_id", None)
            focused_before = get_focused_window_id()
            _xdotool_hard_return(window_id=wid if isinstance(wid, int) else None)
            detail = "hard_enter_sent"
            if isinstance(wid, int):
                detail += f" wid:{wid}"
            if isinstance(focused_before, int):
                detail += f" focus_before:{focused_before}"
            return CommitResult(backend=backend, committed=True, detail=detail)

        # Wayland 原生窗口不接收 X 服务器（XTEST）按键，pynput 会报告成功却送不到编辑器，
        # 因此 Wayland 会话优先用 wtype；pynput 只作为无 wtype 时的 XWayland 兜底。
        if _is_wayland_session() and which("wtype"):
            _run_command(["wtype", "-k", "Return"])
            return CommitResult(backend=backend, committed=True, detail="hard_enter_sent:wayland-fallback")

        # Fall back to a global physical-like keypress only when backend-specific
        # injection is unavailable. This avoids focus/race issues after paste.
        if _send_hard_enter_via_pynput():
            return CommitResult(backend=backend, committed=True, detail="hard_enter_sent:pynput")

        return CommitResult(backend=backend, committed=False, detail="hard_enter_unsupported_backend")
    except Exception as exc:  # noqa: BLE001
        return CommitResult(backend=backend, committed=False, detail=f"hard_enter_failed:{exc}")


def _resolve_hard_enter_committer(committer: TextCommitter) -> TextCommitter:
    """Pick the concrete committer that should inject Enter for wrapped backends."""
    committers = getattr(committer, "committers", None)
    if isinstance(committers, list):
        for entry in committers:
            if not isinstance(entry, tuple) or not entry:
                continue
            candidate: TextCommitter = entry[0]
            backend = str(getattr(candidate, "backend_name", "")).strip().lower()
            if backend == "wtype" or backend.startswith("xdotool"):
                return candidate
        if committers and isinstance(committers[0], tuple) and committers[0]:
            first = committers[0][0]
            if isinstance(first, TextCommitter):
                return first
    return committer


def requires_paste_to_enter_delay(result: CommitResult) -> bool:
    """Return True when Enter should wait for a preceding paste to settle."""
    backend = str(getattr(result, "backend", "")).strip().lower()
    detail = str(getattr(result, "detail", "")).strip().lower()
    if backend == "xdotool-clipboard":
        return True
    return "paste:" in detail


def paste_to_enter_delay_seconds(result: CommitResult) -> float:
    """Delay between paste-style commit and hard Enter to avoid event reordering."""
    if requires_paste_to_enter_delay(result):
        wid = _extract_window_id_from_detail(str(getattr(result, "detail", "")))
        if isinstance(wid, int):
            if _is_terminal_window(wid):
                return _PASTE_TO_ENTER_DELAY_TERMINAL_S
            if _is_electron_window(wid):
                return _PASTE_TO_ENTER_DELAY_ELECTRON_S
        return _PASTE_TO_ENTER_DELAY_S
    return 0.0


def _extract_window_id_from_detail(detail: str) -> int | None:
    token = str(detail or "")
    for marker in (" wid:", ";wid:"):
        idx = token.find(marker)
        if idx < 0:
            continue
        start = idx + len(marker)
        digits: list[str] = []
        while start < len(token) and token[start].isdigit():
            digits.append(token[start])
            start += 1
        if digits:
            try:
                return int("".join(digits))
            except ValueError:
                return None
    return None


def _is_wayland_session() -> bool:
    return os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


def _send_hard_enter_via_pynput() -> bool:
    try:
        from pynput.keyboard import Controller, Key

        kb = Controller()
        kb.press(Key.enter)
        kb.release(Key.enter)
        return True
    except Exception:
        return False


def _parse_clipboard_timeout_ms(env_value: str | None) -> int:
    """Parse and validate clipboard timeout from environment variable.

    Returns 0 (disabled) if invalid or out of range.
    Valid range: 0-60000ms (0-60 seconds).
    """
    if not env_value:
        return 0
    try:
        timeout_ms = int(env_value)
        if timeout_ms < 0 or timeout_ms > 60000:
            return 0
        return timeout_ms
    except ValueError:
        return 0


class XdotoolClipboardCommitter(TextCommitter):
    """Write to clipboard via xclip, then simulate paste with xdotool.

    More reliable than xdotool type for CJK text and Electron apps (Obsidian etc.).
    """

    backend_name = "xdotool-clipboard"

    def __init__(
        self,
        target_window_id: int | None = None,
        clipboard_timeout_ms: int = 0,
    ) -> None:
        self.target_window_id = target_window_id
        self.clipboard_timeout_ms = clipboard_timeout_ms
        self._clear_timer: threading.Timer | None = None
        self._timer_lock = threading.Lock()
        self._transient_owner: subprocess.Popen[str] | None = None

    def _cleanup_timer_and_owner_locked(self) -> None:
        if self._clear_timer is not None:
            self._clear_timer.cancel()
            self._clear_timer = None
        owner = self._transient_owner
        self._transient_owner = None
        if owner is not None:
            _stop_transient_clipboard_owner(owner)

    def commit(self, text: str) -> CommitResult:
        if not which("xdotool"):
            raise CommitError("xdotool not found in PATH")

        owner: subprocess.Popen[str] | None = None
        timer: threading.Timer | None = None
        with self._timer_lock:
            self._cleanup_timer_and_owner_locked()

            if self.clipboard_timeout_ms <= 0:
                _set_clipboard_text(text)
            else:
                try:
                    owner = _start_transient_clipboard_owner(text)
                    self._transient_owner = owner
                    if owner is None:
                        _set_clipboard_text(text)

                    def _clear_clipboard():
                        with self._timer_lock:
                            if self._clear_timer is not timer:
                                return
                            self._clear_timer = None
                            cur_owner = self._transient_owner
                            self._transient_owner = None
                            if cur_owner is not None:
                                _stop_transient_clipboard_owner(cur_owner)
                            try:
                                _set_clipboard_text("")
                            except (subprocess.SubprocessError, OSError):
                                pass

                    timer = threading.Timer(
                        self.clipboard_timeout_ms / 1000.0,
                        _clear_clipboard,
                    )
                    timer.daemon = True
                    self._clear_timer = timer
                except Exception:
                    self._cleanup_timer_and_owner_locked()
                    raise

        try:
            time.sleep(_CLIPBOARD_SETTLE_DELAY_S)
            result = send_paste_shortcut(target_window_id=self.target_window_id)
            if owner is not None:
                time.sleep(_POST_PASTE_OWNER_HOLD_S)

            if timer is not None:
                with self._timer_lock:
                    if self._clear_timer is timer:
                        timer.start()

            detail = str(result.detail).replace("paste_only:", "paste:", 1)
            if self.clipboard_timeout_ms > 0:
                detail += f" clear_after:{self.clipboard_timeout_ms}ms"
            return CommitResult(backend=self.backend_name, committed=True, detail=detail)
        except Exception:
            with self._timer_lock:
                if self._clear_timer is timer and timer is not None:
                    timer.cancel()
                    self._clear_timer = None
                    if self._transient_owner is owner:
                        self._transient_owner = None
                    if owner is not None:
                        _stop_transient_clipboard_owner(owner)
                    else:
                        try:
                            _set_clipboard_text("")
                        except (subprocess.SubprocessError, OSError):
                            pass
            raise


class CommitterWithFallback(TextCommitter):
    """Wrapper that tries multiple committers with automatic fallback on failure.

    Attempts committers in order until one succeeds or all fail.
    Useful for handling environments where certain tools may be unavailable.

    Args:
        committers: List of (committer, description) tuples to try in order
        notify_on_fallback: Whether to send desktop notification on fallback
        max_timeout_per_attempt: Maximum time to wait for each attempt (seconds)
    """

    backend_name = "fallback"

    def __init__(
        self,
        committers: Sequence[tuple[TextCommitter, str]],
        notify_on_fallback: bool = True,
        max_timeout_per_attempt: float = 2.0,
    ) -> None:
        if not committers:
            raise ValueError("CommitterWithFallback requires at least one committer")
        self.committers = committers
        self.notify_on_fallback = notify_on_fallback
        self.max_timeout_per_attempt = max_timeout_per_attempt
        # Use first committer's name as primary backend
        self.backend_name = f"{committers[0][0].backend_name}-fallback"

    def commit(self, text: str) -> CommitResult:
        """Try each committer in order until one succeeds."""
        last_error = None
        attempts = []

        for i, (committer, description) in enumerate(self.committers):
            try:
                # Try to commit with timeout protection
                result = committer.commit(text)

                # If this is not the first committer, we fell back
                if i > 0:
                    logger.warning(
                        f"Fallback to {committer.backend_name} succeeded after {i} failed attempt(s): {description}"
                    )
                    if self.notify_on_fallback:
                        try:
                            from .linux_notify import Notification, resolve_notifier

                            notifier = resolve_notifier("auto")
                            notifier.notify(
                                Notification(
                                    title="Recordian 输入降级",
                                    body=f"使用备用方式: {description}",
                                    urgency="low",
                                )
                            )
                        except Exception as e:
                            logger.debug(f"Failed to send fallback notification: {e}")

                # Add fallback info to result detail
                if i > 0:
                    detail = f"fallback:{i + 1}/{len(self.committers)} {result.detail}"
                    return CommitResult(
                        backend=self.backend_name,
                        committed=result.committed,
                        detail=detail,
                    )
                return result

            except Exception as e:
                last_error = e
                attempts.append(f"{committer.backend_name}:{type(e).__name__}")
                logger.debug(f"Committer {committer.backend_name} failed ({description}): {e}")
                continue

        # All committers failed
        error_msg = f"All {len(self.committers)} committers failed: {', '.join(attempts)}"
        logger.error(error_msg)

        if self.notify_on_fallback:
            try:
                from .linux_notify import Notification, resolve_notifier

                notifier = resolve_notifier("auto")
                notifier.notify(
                    Notification(
                        title="Recordian 输入失败",
                        body="所有输入方式均失败，请检查系统配置",
                        urgency="critical",
                    )
                )
            except Exception as e:
                logger.debug(f"Failed to send error notification: {e}")

        raise CommitError(error_msg) from last_error


def _fcitx_committer_from(committer: TextCommitter) -> FcitxCommitter | None:
    if isinstance(committer, FcitxCommitter):
        return committer
    committers = getattr(committer, "committers", None)
    if not isinstance(committers, list):
        return None
    for entry in committers:
        if not isinstance(entry, tuple) or not entry:
            continue
        candidate = entry[0]
        if isinstance(candidate, FcitxCommitter):
            return candidate
    return None


def resolve_streaming_committer(committer: TextCommitter) -> TextCommitter:
    """Pick the committer used for streaming (preedit) updates when possible.

    The fcitx channel supports bound composition sessions, so streaming keeps
    it instead of any clipboard fallback. Legacy backends (xdotool-clipboard,
    wtype, …) are returned unchanged: streaming on them is preview-only and
    the final text is committed once at the end. Converting a clipboard
    backend into per-keystroke synthetic typing would be a dangerous key
    stream, so that path is deliberately gone.
    """
    fcitx_committer = _fcitx_committer_from(committer)
    if fcitx_committer is not None:
        return FcitxCommitter(
            target_window_id=fcitx_committer.target_window_id
            if isinstance(fcitx_committer.target_window_id, int)
            else None,
            streaming=True,
            target_window_address=fcitx_committer.target_window_address,
            target_xwayland=fcitx_committer.target_xwayland,
        )
    return committer


def open_composition_session(committer: TextCommitter) -> FcitxStreamingSession | None:
    """Open an explicit preedit composition session if the backend supports it.

    Returns the session object, or ``None`` when the backend has no
    composition API (legacy one-shot commit semantics apply — this is the
    ONLY None case: a backend that never had composition support).

    Raises :class:`CompositionRefusedError` when a composition-capable
    backend refused or failed to start a session (user preedit present,
    no focused context, sensitive field, session table full, lost reply).
    That is fundamentally different from "no composition support": the
    backend is up and protecting a context the caller must not touch, so
    the whole utterance is suppressed instead of falling back to a plain
    commit that would clobber the user's preedit or hit a new focus.
    """
    fcitx_committer = _fcitx_committer_from(committer)
    if fcitx_committer is not None:
        # begin_composition raises CompositionRefusedError on any failure.
        return fcitx_committer.begin_composition("")
    begin = getattr(committer, "begin_composition", None)
    if callable(begin):
        return cast("FcitxStreamingSession | None", begin(""))
    return None


def resolve_committer(backend: str, *, target_window_id: int | None = None) -> TextCommitter:
    """Resolve text output backend for Linux desktop integration.

    Args:
        backend: Backend name (auto, auto-fallback, fcitx, xdotool, xdotool-clipboard, wtype, stdout, none)
        target_window_id: Optional X11 window ID for window-specific routing

    Returns:
        Configured TextCommitter instance

    Note:
        In 'auto' mode with target_window_id:
        - Electron apps (WeChat, VS Code, etc.) → xdotool-clipboard (required)
        - Terminal windows → xdotool-clipboard (Ctrl+Shift+V support)
        - Other windows → xdotool-clipboard (preferred for CJK)

        In 'auto-fallback' mode:
        - Same as 'auto' but with automatic fallback on failure
        - Tries: xdotool-clipboard → xdotool → wtype → stdout
    """
    normalized = backend.strip().lower()
    if sys.platform == "darwin" and normalized in {"auto", "auto-fallback", "macos-pasteboard"}:
        # macOS has none of the X11/Wayland tools below; pasteboard + ⌘V is the native path.
        from .macos.commit import MacPasteboardCommitter

        return MacPasteboardCommitter()
    if normalized == "none":
        return NoopCommitter()
    if normalized == "stdout":
        return StdoutCommitter()
    if normalized == "fcitx":
        return FcitxCommitter(target_window_id=target_window_id)
    if normalized == "wtype":
        return WTypeCommitter()
    if normalized == "xdotool":
        return XDoToolCommitter(target_window_id=target_window_id)
    if normalized == "xdotool-clipboard":
        timeout_ms = _parse_clipboard_timeout_ms(os.environ.get("RECORDIAN_CLIPBOARD_TIMEOUT_MS"))
        return XdotoolClipboardCommitter(target_window_id=target_window_id, clipboard_timeout_ms=timeout_ms)
    if normalized in ("auto", "auto-fallback"):
        # Auto mode: intelligent backend selection based on window type
        is_electron = False
        is_terminal = False

        if target_window_id is not None:
            # Detect window type for smart routing
            is_electron = _is_electron_window(target_window_id)
            is_terminal = _is_terminal_window(target_window_id)

            # Log detection results for debugging
            if is_electron:
                logger.debug(f"Detected Electron app (wid={target_window_id}), using xdotool-clipboard")
            elif is_terminal:
                logger.debug(f"Detected terminal (wid={target_window_id}), using xdotool-clipboard")

        # Build committer list for fallback mode
        if normalized == "auto-fallback":
            committers: list[tuple[TextCommitter, str]] = []
            timeout_ms = _parse_clipboard_timeout_ms(os.environ.get("RECORDIAN_CLIPBOARD_TIMEOUT_MS"))

            if _fcitx_channel_available():
                committers.append(
                    (
                        FcitxCommitter(target_window_id=target_window_id),
                        "fcitx",
                    )
                )

            # Try xdotool-clipboard first (best for CJK and Electron)
            if which("xdotool") and (which("xclip") or which("xsel")):
                committers.append(
                    (
                        XdotoolClipboardCommitter(target_window_id=target_window_id, clipboard_timeout_ms=timeout_ms),
                        "xdotool-clipboard",
                    )
                )

            # Fallback to xdotool type
            if which("xdotool"):
                committers.append((XDoToolCommitter(target_window_id=target_window_id), "xdotool"))

            # Fallback to wtype (Wayland)
            if which("wtype"):
                committers.append((WTypeCommitter(), "wtype"))

            # Last resort: stdout
            committers.append((StdoutCommitter(), "stdout"))

            if len(committers) > 1:
                return CommitterWithFallback(committers=committers, notify_on_fallback=True)
            elif committers:
                return committers[0][0]
            else:
                raise CommitError("No text commit backend available")

        # Regular auto mode. When the fcitx channel is up, commit through it
        # and keep clipboard paste behind it.
        chosen: TextCommitter | None = None
        if which("xdotool") and (which("xclip") or which("xsel")):
            timeout_ms = _parse_clipboard_timeout_ms(os.environ.get("RECORDIAN_CLIPBOARD_TIMEOUT_MS"))
            chosen = XdotoolClipboardCommitter(target_window_id=target_window_id, clipboard_timeout_ms=timeout_ms)
        elif which("wtype"):
            chosen = WTypeCommitter()
        elif which("xdotool"):
            chosen = XDoToolCommitter()
        if chosen is not None and _fcitx_channel_available():
            return CommitterWithFallback(
                committers=[
                    (FcitxCommitter(target_window_id=target_window_id), "fcitx"),
                    (chosen, chosen.backend_name),
                ],
                notify_on_fallback=False,
            )
        if chosen is not None:
            return chosen
        raise CommitError(
            "No text commit backend available. Please install xdotool+xclip or wtype:\n"
            "  sudo apt install xdotool xclip  # for X11\n"
            "  sudo apt install wtype          # for Wayland"
        )
    raise ValueError(f"unsupported commit backend: {backend}")


def get_focused_window_id() -> int | None:
    """Return the currently focused X11 window ID via xdotool, or None on failure."""
    if not which("xdotool"):
        return None
    try:
        result = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True,
            text=True,
            check=True,
        )
        return int(result.stdout.strip())
    except (FileNotFoundError, subprocess.CalledProcessError, ValueError):
        return None


# Known terminal emulator WM_CLASS names (lowercase).
_TERMINAL_WM_CLASSES = {
    "gnome-terminal-server",
    "gnome-terminal",
    "konsole",
    "xterm",
    "uxterm",
    "rxvt",
    "urxvt",
    "alacritty",
    "kitty",
    "tilix",
    "terminator",
    "xfce4-terminal",
    "lxterminal",
    "mate-terminal",
    "st",
    "foot",
    "wezterm",
    "hyper",
    "ghostty",
    "com.mitchellh.ghostty",
}

# Known Electron app WM_CLASS names (lowercase).
# These apps often have complex input controls that require special handling.
_ELECTRON_WM_CLASSES = {
    # WeChat variants
    "wechatappex",
    "wechat",
    "wechat.exe",
    "deepin-wine-wechat",
    # VS Code
    "code",
    "vscode",
    "code - insiders",
    # Obsidian
    "obsidian",
    # Slack
    "slack",
    # Discord
    "discord",
    # Other common Electron apps
    "atom",
    "github desktop",
    "postman",
    "notion",
    "figma",
}

# Cache for window detection results: {window_id: (is_electron, timestamp)}
# TTL: 5 seconds, Max size: 100 entries
_WINDOW_DETECTION_CACHE: dict[int, tuple[bool, float]] = {}
_CACHE_TTL = 5.0  # seconds
_CACHE_MAX_SIZE = 100


def _is_terminal_window(window_id: int) -> bool:
    """Return True if the given X11 window belongs to a terminal emulator."""
    if not which("xprop"):
        return False
    try:
        result = subprocess.run(
            ["xprop", "-id", str(window_id), "WM_CLASS"],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
        # WM_CLASS(STRING) = "gnome-terminal-server", "Gnome-terminal"
        # Use word boundaries to avoid false matches (e.g., "st" in "wechatappex")
        line = result.stdout.lower()
        # Extract class names from format: WM_CLASS(STRING) = "class1", "class2"
        if '"' in line:
            # Parse quoted strings
            import re

            classes = re.findall(r'"([^"]+)"', line)
            return any(cls in _TERMINAL_WM_CLASSES for cls in classes)
        return False
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False


def _is_electron_window(window_id: int) -> bool:
    """Return True if the given X11 window belongs to an Electron app.

    Electron apps (WeChat, VS Code, Obsidian, etc.) often use custom input
    controls that require special handling for focus restoration.

    Results are cached for 5 seconds to avoid repeated xprop calls.

    Args:
        window_id: X11 window ID to check

    Returns:
        True if the window is an Electron app, False otherwise

    Note:
        - Returns False when no X display is available (DISPLAY unset)
        - Native Wayland windows are not X windows; XWayland windows are checked
        - Returns False if xprop is not installed
        - Returns False on timeout or error (fail-safe)
        - Uses LRU cache with 5s TTL and 100 entry limit
    """
    # Check cache first
    current_time = time.time()
    if window_id in _WINDOW_DETECTION_CACHE:
        is_electron, timestamp = _WINDOW_DETECTION_CACHE[window_id]
        if current_time - timestamp < _CACHE_TTL:
            return is_electron
        # Cache expired, remove it
        del _WINDOW_DETECTION_CACHE[window_id]

    # 没有 X 显示时无法读取 WM_CLASS；XWayland 窗口在 Wayland 会话中同样可以被 xprop 查询。
    if not os.environ.get("DISPLAY"):
        result = False
        _WINDOW_DETECTION_CACHE[window_id] = (result, current_time)
        return result

    if not which("xprop"):
        result = False
        _WINDOW_DETECTION_CACHE[window_id] = (result, current_time)
        return result

    try:
        proc_result = subprocess.run(
            ["xprop", "-id", str(window_id), "WM_CLASS"],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.0,
        )
        # WM_CLASS(STRING) = "WeChatAppEx", "WeChatAppEx"
        # Extract class names from format: WM_CLASS(STRING) = "class1", "class2"
        line = proc_result.stdout.lower()
        result = False
        if '"' in line:
            # Parse quoted strings
            import re

            classes = re.findall(r'"([^"]+)"', line)
            result = any(cls in _ELECTRON_WM_CLASSES for cls in classes)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        result = False

    # Store in cache
    _WINDOW_DETECTION_CACHE[window_id] = (result, current_time)

    # Enforce cache size limit (simple LRU: remove oldest entries)
    if len(_WINDOW_DETECTION_CACHE) > _CACHE_MAX_SIZE:
        # Remove oldest 10% of entries
        sorted_items = sorted(_WINDOW_DETECTION_CACHE.items(), key=lambda x: x[1][1])
        for wid, _ in sorted_items[: _CACHE_MAX_SIZE // 10]:
            del _WINDOW_DETECTION_CACHE[wid]

    return result


def _run_command(cmd: list[str]) -> None:
    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError as exc:
        raise CommitError(f"command not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        raise CommitError(f"command failed: {exc}") from exc


def _resolve_paste_shortcut() -> str:
    """Resolve the paste shortcut from environment variable or use default.

    Returns the paste shortcut (e.g., "ctrl+v", "shift+insert").
    Can be overridden via RECORDIAN_PASTE_SHORTCUT environment variable.
    """
    env_shortcut = os.environ.get("RECORDIAN_PASTE_SHORTCUT")
    if env_shortcut:
        return env_shortcut.strip().lower()
    # Default to ctrl+v
    return "ctrl+v"


def _set_clipboard_text(text: str) -> None:
    if which("wl-copy"):
        _run_command_with_input(["wl-copy", "--type", "text/plain;charset=utf-8"], text)
        return
    if which("xsel"):
        # xsel holds clipboard ownership after exit; more reliable than xclip.
        _run_command_with_input(["xsel", "--clipboard", "--input"], text)
        return
    if which("xclip"):
        # xclip drops clipboard when process exits; use xdotool to paste immediately after.
        _run_command_with_input(["xclip", "-selection", "clipboard", "-i"], text)
        return

    # Fallback without external deps.
    try:
        import tkinter as tk
    except ModuleNotFoundError as exc:
        raise CommitError("clipboard backend unavailable: need wl-copy/xclip/xsel or tkinter") from exc
    root = tk.Tk()
    root.withdraw()
    root.clipboard_clear()
    if text:
        root.clipboard_append(text)
    root.update()
    root.destroy()


def _get_clipboard_text() -> str:
    if which("wl-paste"):
        try:
            result = subprocess.run(
                ["wl-paste", "--no-newline"],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout
        except (FileNotFoundError, subprocess.CalledProcessError):
            return ""
    if which("xsel"):
        try:
            result = subprocess.run(
                ["xsel", "--clipboard", "--output"],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout
        except (FileNotFoundError, subprocess.CalledProcessError):
            return ""
    if which("xclip"):
        try:
            result = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout
        except (FileNotFoundError, subprocess.CalledProcessError):
            return ""
    try:
        import tkinter as tk
    except ModuleNotFoundError:
        return ""
    try:
        root = tk.Tk()
        root.withdraw()
        text = root.clipboard_get()  # type: ignore[no-untyped-call]
        root.destroy()
        return str(text)
    except Exception:
        return ""


def _start_transient_clipboard_owner(text: str) -> subprocess.Popen[str] | None:
    if not which("xsel"):
        return None
    try:
        proc = subprocess.Popen(
            ["xsel", "--clipboard", "--input", "--nodetach"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CommitError(f"failed to start xsel clipboard owner: {exc}") from exc

    try:
        assert proc.stdin is not None
        proc.stdin.write(text)
        proc.stdin.close()
    except Exception:
        try:
            proc.terminate()
            proc.wait(timeout=0.5)
        except Exception:
            pass
        raise
    return proc


def _stop_transient_clipboard_owner(proc: subprocess.Popen[str] | None) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=0.5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=0.2)
        except Exception:
            pass


def _xdotool_key(shortcut: str, *, window_id: int | None = None) -> None:
    """Send a key combination via xdotool."""
    token = shortcut.replace(" ", "").replace("_", "+")
    xdotool_key = token.replace("insert", "Insert")
    if window_id is not None and _should_refocus_window(window_id):
        _xdotool_focus_window(window_id)
        time.sleep(0.15)  # Electron apps need more time to transfer focus to input field
    cmd = ["xdotool", "key", "--clearmodifiers", xdotool_key]
    try:
        subprocess.run(cmd, check=True)
    except FileNotFoundError as exc:
        raise CommitError("xdotool not found") from exc
    except subprocess.CalledProcessError as exc:
        raise CommitError(f"xdotool key failed: {exc}") from exc


def _xdotool_hard_return(*, window_id: int | None = None) -> None:
    """Send a press/release Return pair instead of a generic key sequence."""
    if _send_hard_enter_via_xtest(window_id=window_id):
        return
    if window_id is not None and _should_refocus_window(window_id):
        _xdotool_focus_window(window_id)
        time.sleep(0.15)
    try:
        subprocess.run(["xdotool", "keydown", "--clearmodifiers", "Return"], check=True)
        subprocess.run(["xdotool", "keyup", "--clearmodifiers", "Return"], check=True)
    except FileNotFoundError as exc:
        raise CommitError("xdotool not found") from exc
    except subprocess.CalledProcessError as exc:
        raise CommitError(f"xdotool hard return failed: {exc}") from exc


def send_backspaces(committer: TextCommitter, count: int) -> CommitResult:
    """Delete *count* characters left of the caret through the current backend."""
    n = max(0, int(count))
    backend = str(getattr(committer, "backend_name", "unknown"))
    if n <= 0:
        return CommitResult(backend=backend, committed=True, detail="backspace:0")
    method = getattr(committer, "delete_chars", None)
    if callable(method):
        return cast("CommitResult", method(n))
    if backend == "wtype":
        return WTypeCommitter().delete_chars(n)
    if backend.startswith("xdotool") or backend in {"auto", "auto-fallback", "fallback"}:
        wid = getattr(committer, "target_window_id", None)
        return XDoToolCommitter(
            target_window_id=wid if isinstance(wid, int) else None,
            streaming=True,
        ).delete_chars(n)
    return CommitResult(backend=backend, committed=False, detail="backspace_unsupported_backend")


def _send_backspaces_via_xtest(count: int, *, window_id: int | None = None) -> bool:
    libs = _load_xtest_libraries()
    if libs is None:
        return False
    x11, xtst = libs
    if window_id is not None and _should_refocus_window(window_id):
        _xdotool_focus_window(window_id)
        time.sleep(0.04)
    display = x11.XOpenDisplay(None)
    if not display:
        return False
    try:
        keysym = x11.XStringToKeysym(b"BackSpace")
        if not keysym:
            return False
        keycode = int(x11.XKeysymToKeycode(display, keysym))
        if keycode <= 0:
            return False
        # PTT holds Control. A bare BackSpace then becomes Ctrl+BackSpace and
        # deletes the previous word, not the one character SemIf approved.
        keymap = (ctypes.c_char * 32)()
        x11.XQueryKeymap(display, keymap)
        modifier_codes: list[int] = []
        for name in (b"Control_L", b"Control_R", b"Shift_L", b"Shift_R", b"Alt_L", b"Alt_R"):
            sym = x11.XStringToKeysym(name)
            if not sym:
                continue
            code = int(x11.XKeysymToKeycode(display, sym))
            if code <= 0:
                continue
            if ord(keymap[code // 8]) & (1 << (code % 8)):
                modifier_codes.append(code)
                xtst.XTestFakeKeyEvent(display, code, 0, 0)
        x11.XFlush(display)
        for _ in range(max(0, int(count))):
            if xtst.XTestFakeKeyEvent(display, keycode, 1, 0) == 0:
                return False
            if xtst.XTestFakeKeyEvent(display, keycode, 0, 0) == 0:
                return False
        for code in modifier_codes:
            xtst.XTestFakeKeyEvent(display, code, 1, 0)
        x11.XFlush(display)
        return True
    except Exception:
        return False
    finally:
        try:
            x11.XCloseDisplay(display)
        except Exception:
            pass


def _send_hard_enter_via_xtest(*, window_id: int | None = None) -> bool:
    """Use X11 XTest to inject Return without spawning a helper process."""
    libs = _load_xtest_libraries()
    if libs is None:
        return False
    x11, xtst = libs
    if window_id is not None and _should_refocus_window(window_id):
        _xdotool_focus_window(window_id)
        time.sleep(0.06)
    display = x11.XOpenDisplay(None)
    if not display:
        return False
    try:
        keysym = x11.XStringToKeysym(b"Return")
        if not keysym:
            return False
        keycode = int(x11.XKeysymToKeycode(display, keysym))
        if keycode <= 0:
            return False
        if xtst.XTestFakeKeyEvent(display, keycode, 1, 0) == 0:
            return False
        if xtst.XTestFakeKeyEvent(display, keycode, 0, 0) == 0:
            return False
        x11.XFlush(display)
        return True
    except Exception:
        return False
    finally:
        try:
            x11.XCloseDisplay(display)
        except Exception:
            pass


def _load_xtest_libraries() -> tuple[ctypes.CDLL, ctypes.CDLL] | None:
    global _XTEST_LIBS
    if _XTEST_LIBS is not _XTEST_LOOKUP_UNSET:
        return _XTEST_LIBS if isinstance(_XTEST_LIBS, tuple) else None

    x11_path = find_library("X11")
    xtst_path = find_library("Xtst")
    if not x11_path or not xtst_path:
        _XTEST_LIBS = None
        return None

    try:
        x11 = ctypes.CDLL(x11_path)
        xtst = ctypes.CDLL(xtst_path)
    except OSError:
        _XTEST_LIBS = None
        return None

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XFlush.restype = ctypes.c_int
    x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
    x11.XStringToKeysym.restype = ctypes.c_ulong
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_uint
    xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeKeyEvent.restype = ctypes.c_int

    _XTEST_LIBS = (x11, xtst)
    return _XTEST_LIBS


def _xdotool_focus_window(window_id: int) -> None:
    # Focus the target window first; --window alone is ignored by many apps.
    try:
        subprocess.run(
            ["xdotool", "windowfocus", "--sync", str(window_id)],
            check=True,
            capture_output=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass


def _should_refocus_window(window_id: int) -> bool:
    """Skip redundant refocus when the target window is already active.

    Electron apps like WeChat can lose the editor-level focus if we refocus the
    top-level window again right before sending Ctrl+V/Enter.
    """
    current = get_focused_window_id()
    if current is None:
        return True
    return current != window_id


def _run_command_with_input(cmd: list[str], text: str) -> None:
    try:
        subprocess.run(cmd, input=text, text=True, capture_output=True, check=True)
    except FileNotFoundError as exc:
        raise CommitError(f"command not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise CommitError(f"command failed: {cmd} {detail}") from exc
