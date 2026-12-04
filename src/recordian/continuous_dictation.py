"""Sample-counted Confucius segments on one microphone and one IME token.

The server keeps its 30s sample cap. This module never opens a second
recorder and never calls BeginSession itself. Segment text goes through
``commit_segment``; the user-stop tail goes through ``CommitSession`` once.

The one exception to the one-token rule is the caller-provided
``rebind_session`` factory: when the plugin invalidates the token
(ime_stale — focus loss, context change, web editors replacing the
preedit), a rebind re-validates focus through the plugin's own
BeginSession and only re-shows PREEDIT on the new token. Commits still
go through the validated session exactly as before, and a refused
rebind fails closed exactly as a stale did before rebind existed.

Raw seam rule: ASR text stays RAW until after the held-tail split/join.
Formatting (corrector.finish) and normalisation (spoken numbers/URLs) run
only on the text that is displayed or committed, never on the held tail —
so raw 一百二 + 十五 still formats as 125 and www点exa + mple点com as
www.example.com.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from . import duration_guard as guard
from .linux_dictate import MonitorOverflowError
from .protocol_constants import CONTINUOUS_INCOMPLETE_OUTCOMES
from .realtime_asr import _pcm_rms, _split_held_tail

_HISTORY_CHARS = 262144
_PUSH_WAIT_S = 8.0
_MAX_CONSECUTIVE_ASR_RECOVERIES = 2
# Per-turn budget for ime_stale rebinds. Fixed on purpose (same spirit as
# duration_guard): a turn that keeps losing its IME context must still
# fail closed instead of BeginSession-looping against a hostile editor.
MAX_IME_REBINDS = 3


def _is_recoverable_asr_error(exc: Exception) -> bool:
    """Return True when a mid-stream ASR socket error may be recovered cleanly."""
    if type(exc).__name__ == "ConfuciusBusyRejected":
        return False
    return type(exc).__name__ == "ConfuciusProtocolError" or isinstance(exc, (TimeoutError, ConnectionError, OSError))


def join_raw_tail(held_raw: str, hypothesis: str) -> str:
    """Join an uncommitted raw tail to the next raw hypothesis.

    Numbers, IPs, Chinese numerals and spoken domains concatenate. A held
    English word gains one space before another English word. Nothing is
    deduped.
    """
    held = held_raw or ""
    nxt = hypothesis or ""
    if not held:
        return nxt
    if not nxt:
        return held
    if nxt[0].isspace():
        return held + nxt
    if _split_held_tail(held)[0] == "" and not _is_ascii_word(held):
        return held + nxt
    if _is_ascii_word(held) and nxt[0].isascii() and nxt[0].isalpha():
        return held + " " + nxt
    return held + nxt


def _is_ascii_word(text: str) -> bool:
    if not text:
        return False
    return all(("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "'" for ch in text)


def run_continuous_dictation(
    *,
    worker: Any,
    session: Any,
    provider: Any,
    reader: Any,
    cancel_event: Any,
    args: Any,
    chunk_bytes: int,
    sample_rate: int,
    channels: int,
    build_corrector: Callable[[str], Any],
    resolve_hotwords: Callable[[], list[str]],
    normalize_final_text: Callable[[str], str],
    on_state: Callable[[dict[str, object]], None],
    on_capture_fatal: Callable[[str], None] | None,
    refine_enabled: bool,
    auto_hard_enter: bool,
    streaming_committer: Any,
    rebind_session: Callable[[], Any] | None = None,
) -> None:
    """Rotate ASR sockets until the reader EOFs or the turn fails closed."""
    from .linux_commit import paste_to_enter_delay_seconds, send_hard_enter

    worker.continuous = True
    backend_name = str(getattr(session, "backend_name", "fcitx"))
    # Mutable holder for the composition session: an ime_stale rebind swaps
    # the CURRENT session so every closure below (preedit, segment commit,
    # final commit, fail-cancel, keepalive) acts on the live token, never
    # on the invalidated one.
    live_session: dict[str, Any] = {"current": session}
    rebinds_left = MAX_IME_REBINDS
    bps = 4 * max(1, int(channels))
    rate = max(1, int(sample_rate))
    held_raw = ""
    context_tail = ""
    segment_samples = 0
    silence_run = 0
    # Noise-adaptive silence detection for the soft segment cut: the
    # threshold follows this turn's own noise floor (duration_guard),
    # replacing the fixed absolute RMS value a quiet speaker could never
    # cross and steady room noise could never fall below.
    silence_meter = guard.AdaptiveSilenceMeter()
    pending = bytearray()
    eof = False
    asr: Any = None
    asr_push_blocking = False
    corrector: Any = None
    segment_index = 0
    committed_chars_total = 0
    buffered_canonical = ""
    # 开了精炼就不分段上屏：已上屏的前缀无法再整段精炼（如翻译预设）。
    commit_segments = bool(getattr(session, "supports_segments", False)) and not refine_enabled
    failed = False
    live = {"asr": None, "corrector": None}
    # Audio-counted IME inactivity: the composition token dies after 120 s
    # idle, so long silence must re-touch it well before that.
    ime_idle_samples = 0
    last_display = ""
    # Keep a bounded full hypothesis for manual recovery independently of
    # the much smaller IME preedit. Never automatically replay this text.
    recovery_text = ""
    consecutive_asr_failures = 0
    segment_raw_partial = ""
    # Last RAW snapshot handed to submit(); repeating it must poll for a ready
    # judgment instead of submitting again.
    last_partial_snapshot: str | None = None

    spool = NamedTemporaryFile(
        prefix="recordian-continuous-",
        suffix=".txt",
        delete=False,
        mode="w",
        encoding="utf-8",
    )
    worker.transcript_path = spool.name

    def _fatal(reason: str) -> None:
        if cancel_event.is_set() or not callable(on_capture_fatal):
            return
        try:
            on_capture_fatal(str(reason))
        except Exception:  # noqa: BLE001
            pass

    def _fail(reason: str, *, outcome: str) -> None:
        nonlocal failed, asr, corrector
        failed = True
        if cancel_event.is_set() and outcome not in CONTINUOUS_INCOMPLETE_OUTCOMES:
            # A controller cancel (deadline/exit) outranks local non-terminal
            # failure classifications, but never downgrades "stale" or
            # "uncertain" — an uncertain commit may already have written text
            # and must keep its incomplete flag and recovery_text.
            outcome = "cancelled"
            reason = "realtime_cancelled"
        worker.error = reason
        worker.outcome = outcome
        prefix_kept = int(getattr(worker, "segments_committed", 0) or 0) > 0
        worker.commit_info = {
            "backend": backend_name,
            "committed": prefix_kept,
            "detail": reason if not prefix_kept else f"continuous_prefix_kept;{reason}",
            "outcome": outcome,
            "incomplete": outcome in CONTINUOUS_INCOMPLETE_OUTCOMES,
            "recovery_text": recovery_text if outcome in CONTINUOUS_INCOMPLETE_OUTCOMES else "",
            "segments_committed": int(getattr(worker, "segments_committed", 0) or 0),
        }
        if outcome == "stale":
            worker.session_stale = True
        if asr is not None:
            try:
                asr.cancel()
            except Exception:  # noqa: BLE001
                pass
            asr = None
            live["asr"] = None
        if corrector is not None:
            try:
                corrector.close()
            except Exception:  # noqa: BLE001
                pass
            corrector = None
        # Always retract the uncommitted preedit tail, even when a committed
        # prefix is preserved: commit_segment results stay, the dangling
        # token must not leak a live preedit. Best-effort, never a retry.
        try:
            live_session["current"].cancel()
        except Exception:  # noqa: BLE001
            pass
        _fatal(reason)

    def _is_stale_result(result: Any) -> bool:
        return str(getattr(result, "outcome", "") or "") == "stale" or "preedit_stale" in str(
            getattr(result, "detail", "")
        )

    def _try_rebind() -> bool:
        """Best-effort BeginSession rebind after the token went stale.

        Safety: the factory goes through the plugin's own BeginSession,
        which itself refuses when there is no valid focused non-sensitive
        context — so a successful rebind is exactly as trustworthy as the
        initial bind, and after it we only re-show PREEDIT. Returns False
        (the caller then fails closed, as before rebind existed) when no
        factory was given, the per-turn budget is spent, a cancel is
        pending, or the factory declines (returns None / raises — e.g.
        CompositionRefusedError when focus is truly gone).
        """
        nonlocal rebinds_left
        if rebind_session is None or rebinds_left <= 0 or cancel_event.is_set():
            return False
        rebinds_left -= 1
        try:
            live_session["current"].cancel()
        except Exception:  # noqa: BLE001
            pass
        try:
            rebound = rebind_session()
        except Exception:  # noqa: BLE001
            return False
        if rebound is None:
            return False
        live_session["current"] = rebound
        on_state({"event": "ime_session_rebound", "backend": backend_name})
        on_state(
            {
                "event": "log",
                "message": (
                    "ime_session_rebound: composition session re-bound after "
                    "stale; resuming with preedit only, no commit replay"
                ),
            }
        )
        return True

    def _cancel_live() -> None:
        cancel_event.set()
        for kind in ("corrector", "asr"):
            current = live[kind]
            if current is not None:
                try:
                    current.close() if kind == "corrector" else current.cancel()
                except Exception:  # noqa: BLE001
                    pass

    worker.cancel_session = _cancel_live

    def _limits() -> tuple[int, int, int]:
        return (
            int(guard.CONTINUOUS_SEGMENT_MIN_S * rate),
            int(guard.CONTINUOUS_SEGMENT_MAX_S * rate),
            max(1, int(guard.CONTINUOUS_SILENCE_S * rate)),
        )

    def _open_asr() -> Any:
        """Open the next socket. Parameters are chosen by signature
        inspection BEFORE the call — never by catching TypeError after it
        (a TypeError from inside the function body would otherwise trigger
        a duplicate open)."""
        nonlocal asr_push_blocking
        hotwords = list(resolve_hotwords() or [])
        fn = provider.start_realtime_session
        kwargs: dict[str, Any] = {"hotwords": hotwords}
        params: Mapping[str, inspect.Parameter]
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        prefix = context_tail[-guard.CONTINUOUS_CONTEXT_CHARS :]
        if not params or "prefix_context" in params:
            kwargs["prefix_context"] = prefix
        if not params or "cancel_event" in params:
            kwargs["cancel_event"] = cancel_event
        opened = fn(**kwargs)
        push_params: Mapping[str, inspect.Parameter]
        try:
            push_params = inspect.signature(opened.push_audio).parameters
        except (TypeError, ValueError, AttributeError):
            push_params = {}
        asr_push_blocking = not push_params or "block" in push_params
        live["asr"] = opened
        return opened

    def _push(piece: bytes) -> dict[str, object]:
        """Enqueue one slice on the CURRENT socket. Bounded blocking
        backpressure on the same accepted connection is allowed; a frame
        that timed out was not accepted, so re-offering it is safe. The
        call shape is fixed at open time — no post-hoc TypeError retry."""
        assert asr is not None
        deadline = time.monotonic() + _PUSH_WAIT_S
        while True:
            if cancel_event.is_set():
                raise RuntimeError("cancelled")
            try:
                if asr_push_blocking:
                    response = asr.push_audio(piece, block=True, timeout_s=0.5)
                else:
                    response = asr.push_audio(piece)
            except TimeoutError:
                # queue.put timed out: the frame was NOT accepted.
                if time.monotonic() >= deadline:
                    raise TimeoutError("asr send backpressure") from None
                continue
            return response if isinstance(response, dict) else {"text": ""}

    def _close_corrector() -> None:
        nonlocal corrector
        if corrector is None:
            return
        try:
            corrector.close()
        except Exception:  # noqa: BLE001
            pass
        corrector = None
        live["corrector"] = None

    def _ensure_corrector() -> Any:
        nonlocal corrector
        if corrector is None:
            corrector = build_corrector(context_tail[-guard.CONTINUOUS_CONTEXT_CHARS :])
            live["corrector"] = corrector
        # Registration may overlap a controller cancel. Closing here prevents
        # a final-only judge from starting after cancellation already happened.
        if cancel_event.is_set():
            corrector.close()
        return corrector

    def _preedit(text: str, *, refresh: bool = False, recovery: str | None = None) -> bool:
        """Show (or re-touch) the bounded live preedit on the SAME token.

        ``refresh=True`` is the TTL keepalive during long silence: it sends
        the current (possibly empty) preedit again — no new text, no new
        BeginSession. A cancel observed here means zero further writes.
        """
        nonlocal ime_idle_samples, last_display, commit_segments, recovery_text
        if cancel_event.is_set():
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        if not refresh:
            recovery_text = (text if recovery is None else recovery)[:_HISTORY_CHARS]
        shown = text[-guard.CONTINUOUS_PREEDIT_CHARS :]
        changed = shown != last_display
        worker.partial_text = shown
        last_display = shown
        if not shown and not refresh:
            return True
        result = live_session["current"].update_preedit(shown)
        if _is_stale_result(result) and _try_rebind():
            # The invalidated token is gone and the new session starts with
            # an empty preedit: show the same text once on it. A second
            # stale falls through to the fail-closed path below — rebind is
            # recovery, never a retry loop.
            last_display = ""
            result = live_session["current"].update_preedit(shown)
            last_display = shown
        if bool(getattr(result, "committed", False)):
            ime_idle_samples = 0
            if not bool(getattr(live_session["current"], "supports_segments", False)):
                commit_segments = False
            if changed:
                on_state({"event": "realtime_asr_partial", "text": shown})
            return True
        if _is_stale_result(result):
            _fail("ime_stale", outcome="stale")
        else:
            _fail(f"ime_preedit_failed:{getattr(result, 'detail', '')}", outcome="uncertain")
        return False

    def _note(canonical: str) -> None:
        if canonical:
            spool.write(canonical)
            spool.flush()

    def _emit(index: int, samples: int, committed_chars: int) -> None:
        on_state(
            {
                "event": "segment_end",
                "index": index,
                "audio_samples": samples,
                "duration": samples / float(rate),
                "committed_chars": committed_chars,
            }
        )

    def _buffer_piece(canonical: str, *, already_shown: bool = False) -> bool:
        nonlocal buffered_canonical, last_partial_snapshot, context_tail
        if len(buffered_canonical) + len(canonical) > _HISTORY_CHARS:
            _fail("buffered_text_limit", outcome="uncertain")
            return False
        buffered_canonical += canonical
        if not already_shown and not _preedit(buffered_canonical):
            return False
        last_partial_snapshot = None
        context_tail = (context_tail + canonical)[-guard.CONTINUOUS_CONTEXT_CHARS :]
        _note(canonical)
        return True

    def _commit_piece(prefix_raw: str) -> bool:
        nonlocal context_tail, committed_chars_total, ime_idle_samples, last_display
        nonlocal buffered_canonical, commit_segments, recovery_text
        nonlocal last_partial_snapshot
        if not prefix_raw:
            return True
        formatter = _ensure_corrector()
        canonical = normalize_final_text(str(formatter.finish(prefix_raw) or ""))
        worker.semif_applied = True
        _close_corrector()
        if not canonical:
            return True
        # The finish() wait may have overlapped a controller cancel: zero new
        # preedit writes and zero segment commits afterwards.
        if cancel_event.is_set():
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        if not commit_segments:
            return _buffer_piece(canonical)
        if not _preedit(canonical, recovery=canonical + held_raw):
            return False
        if not commit_segments:
            return _buffer_piece(canonical, already_shown=True)
        if cancel_event.is_set():
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        result = live_session["current"].commit_segment(canonical)
        if not bool(getattr(result, "committed", False)):
            outcome = str(getattr(result, "outcome", "") or "uncertain")
            if outcome == "buffered":
                commit_segments = False
                return _buffer_piece(canonical, already_shown=True)
            if outcome == "stale" and _try_rebind():
                # NEVER retry commit_segment on the new token: whether the
                # stale piece was written is not the question here (a stale
                # reply means the plugin rejected it), but replaying a
                # segment commit is exactly how duplicates happen. The piece
                # was never committed, so degrade it — and the rest of the
                # turn — to buffered mode: it is re-preedited on the new
                # session and lands via the one final CommitSession.
                commit_segments = False
                return _buffer_piece(canonical)
            if outcome not in CONTINUOUS_INCOMPLETE_OUTCOMES:
                outcome = "uncertain"
            _fail(f"segment_commit_{outcome}", outcome=outcome)
            return False
        ime_idle_samples = 0
        # commit_segment consumed the whole preedit: the committed prefix is
        # no longer part of the composition token, so the long-silence
        # keepalive must never replay it (it would duplicate text on a GTK
        # focus change). Only uncommitted text may stay in last_display.
        last_display = ""
        recovery_text = ""
        # The corrector was closed above and the next segment rebuilds one:
        # its first partial must submit again even if the string repeats.
        last_partial_snapshot = None
        worker.segments_committed = int(worker.segments_committed) + 1
        committed_chars_total += len(canonical)
        context_tail = (context_tail + canonical)[-guard.CONTINUOUS_CONTEXT_CHARS :]
        _note(canonical)
        return True

    def _recover_mid_stream_asr(exc: Exception) -> bool:
        """Close a failed mid-stream ASR socket and keep capture alive within budget."""
        nonlocal asr, held_raw, recovery_text, consecutive_asr_failures
        nonlocal segment_raw_partial, segment_samples, silence_run, last_partial_snapshot
        if (
            cancel_event.is_set()
            or (eof and not pending)
            or not _is_recoverable_asr_error(exc)
            or consecutive_asr_failures >= _MAX_CONSECUTIVE_ASR_RECOVERIES
        ):
            return False
        consecutive_asr_failures += 1
        closing = asr
        asr = None
        live["asr"] = None
        if closing is not None:
            try:
                closing.cancel()
            except Exception:  # noqa: BLE001
                pass
        if segment_raw_partial:
            held_raw = join_raw_tail(held_raw, segment_raw_partial)
            recovery_text = (buffered_canonical + held_raw)[:_HISTORY_CHARS]
            segment_raw_partial = ""
        segment_samples = 0
        silence_run = 0
        last_partial_snapshot = None
        on_state(
            {
                "event": "log",
                "message": (
                    f"continuous_asr_recovered: {type(exc).__name__} "
                    f"attempt={consecutive_asr_failures}/{_MAX_CONSECUTIVE_ASR_RECOVERIES}"
                ),
            }
        )
        return True

    def _finish_asr() -> str:
        """EOS the current socket and return its RAW final text.

        No normalisation here: the raw text must survive unchanged until
        after the held-tail split/join, otherwise numeric/URL seams break.
        """
        nonlocal asr
        if asr is None:
            return ""
        closing = asr
        if cancel_event.is_set():
            try:
                closing.cancel()
            except Exception:  # noqa: BLE001
                pass
            asr = None
            live["asr"] = None
            return ""
        try:
            result = closing.finish()
        finally:
            asr = None
            live["asr"] = None
        language = str(getattr(result, "detected_language", "") or "").strip()
        if language:
            worker.detected_language = language
        try:
            worker.transcribe_latency_ms += float(getattr(closing, "elapsed_ms", 0.0) or 0.0)
        except (TypeError, ValueError):
            pass
        return str(getattr(result, "text", "") or "")

    def _rotate(*, final: bool) -> bool:
        nonlocal held_raw, segment_samples, silence_run, segment_index, ime_idle_samples
        nonlocal last_display, recovery_text, consecutive_asr_failures, segment_raw_partial
        samples = segment_samples
        segment_samples = 0
        silence_run = 0
        if cancel_event.is_set() and not final:
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        try:
            asr_text = _finish_asr()
        except Exception as exc:  # noqa: BLE001
            if not final and _recover_mid_stream_asr(exc):
                return True
            _fail(f"asr_session_failed:{type(exc).__name__}", outcome="uncertain")
            return False
        consecutive_asr_failures = 0
        segment_raw_partial = ""
        # finish() blocks: re-check cancellation after it, even at EOF — a
        # controller deadline must never be followed by preedit/commit writes.
        if cancel_event.is_set():
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        snapshot = join_raw_tail(held_raw, asr_text)
        segment_index += 1
        if not final:
            prefix_raw, held_raw = _split_held_tail(snapshot)
            if not _commit_piece(prefix_raw):
                return False
            # A socket may fail before its first partial: the held raw tail
            # is still uncommitted and must remain recoverable in that gap.
            recovery_text = (buffered_canonical + held_raw)[:_HISTORY_CHARS]
            _emit(segment_index, samples, committed_chars_total)
            return True
        # User stop (reader EOF): one formatter pass over the whole
        # uncommitted raw tail, then normalise once for display/commit.
        _close_corrector()
        formatter = _ensure_corrector()
        canonical = normalize_final_text(str(formatter.finish(snapshot) or "")) if snapshot else ""
        _close_corrector()
        worker.semif_applied = bool(snapshot or buffered_canonical)
        held_raw = ""
        final_text = buffered_canonical + canonical
        if cancel_event.is_set():
            _fail("realtime_cancelled", outcome="cancelled")
            return False
        if refine_enabled and int(worker.segments_committed) == 0 and final_text.strip():
            _note(canonical)
            worker.composition_session = live_session["current"]
            worker.outcome = "released_for_refine"
            worker.commit_info = {
                "backend": backend_name,
                "committed": False,
                "detail": "realtime_preedit_released_for_refine",
                "outcome": "released_for_refine",
            }
            _emit(segment_index, samples, 0)
            return True
        if not final_text.strip():
            try:
                live_session["current"].cancel()
            except Exception:  # noqa: BLE001
                pass
            if int(worker.segments_committed) > 0:
                worker.outcome = "committed"
                worker.commit_info = {
                    "backend": backend_name,
                    "committed": True,
                    "detail": "continuous_tail_empty",
                    "outcome": "committed",
                    "segments_committed": int(worker.segments_committed),
                }
            else:
                worker.outcome = "cancelled"
                worker.commit_info = {
                    "backend": backend_name,
                    "committed": False,
                    "detail": "realtime_empty_final",
                    "outcome": "cancelled",
                }
            _emit(segment_index, samples, committed_chars_total)
            return True
        # Cancel check BEFORE the final preedit: a deadline landing during
        # the formatter wait must produce zero further writes.
        if cancel_event.is_set():
            _fail("realtime_cancelled_before_commit", outcome="cancelled")
            return False
        if not _preedit(final_text):
            return False
        if cancel_event.is_set():
            _fail("realtime_cancelled_before_commit", outcome="cancelled")
            return False
        result = live_session["current"].commit(final_text)
        committed = bool(getattr(result, "committed", False))
        outcome = str(getattr(result, "outcome", "") or ("committed" if committed else "uncertain"))
        if not committed:
            if outcome not in CONTINUOUS_INCOMPLETE_OUTCOMES:
                outcome = "uncertain"
            _fail(f"final_commit_{outcome}", outcome=outcome)
            return False
        ime_idle_samples = 0
        _note(canonical)
        # The final commit consumed the preedit; nothing of it may be
        # replayed by a (hypothetical) later refresh.
        last_display = ""
        recovery_text = ""
        detail = "continuous_final"
        if refine_enabled and int(worker.segments_committed) > 0:
            detail = "continuous_final;continuous_refine_suppressed"
        worker.outcome = "committed"
        worker.commit_info = {
            "backend": backend_name,
            "committed": True,
            "detail": detail,
            "outcome": "committed",
            "segments_committed": int(worker.segments_committed),
        }
        if auto_hard_enter:
            try:
                delay = paste_to_enter_delay_seconds(result)
                if delay > 0:
                    time.sleep(delay)
                enter_result = send_hard_enter(streaming_committer)
                worker.commit_info["detail"] = f"{detail};{enter_result.detail}"
            except Exception as exc:  # noqa: BLE001
                worker.commit_info["detail"] = f"{detail};hard_enter_failed:{type(exc).__name__}"
        _emit(segment_index, samples, committed_chars_total + len(final_text))
        return True

    try:
        while not failed:
            if cancel_event.is_set() and not eof:
                _fail("realtime_cancelled", outcome="cancelled")
                return
            if len(pending) < bps and not eof:
                # A short read may leave a partial f32 frame in ``pending``:
                # keep reading until one full frame is buffered (or EOF), so
                # a sub-frame read can never spin the loop on ``have <= 0``
                # with a non-empty buffer. Bytes are only ever appended, so
                # no sample is duplicated or dropped.
                try:
                    raw = reader.read(chunk_bytes)
                except MonitorOverflowError:
                    _fail("monitor_backlog_overflow", outcome="uncertain")
                    return
                if not raw:
                    eof = True
                else:
                    pending.extend(raw)
            if not pending and eof:
                if asr is None and segment_samples == 0:
                    if not _rotate(final=True):
                        return
                    return
                if not _rotate(final=True):
                    return
                return
            min_samples, max_samples, silence_need = _limits()
            if max_samples <= 0:
                max_samples = min_samples or 1
            if segment_samples >= max_samples and pending:
                if not _rotate(final=False):
                    return
                continue
            if asr is None:
                try:
                    asr = _open_asr()
                except Exception as exc:  # noqa: BLE001
                    _fail(f"asr_session_failed:{type(exc).__name__}", outcome="uncertain")
                    return
            room = max(0, max_samples - segment_samples)
            have = len(pending) // bps
            if have <= 0:
                if eof:
                    pending.clear()
                    if not _rotate(final=True):
                        return
                    return
                continue
            take = min(have, room) if room else 0
            if take <= 0:
                if not _rotate(final=False):
                    return
                continue
            nbytes = take * bps
            piece = bytes(pending[:nbytes])
            try:
                response = _push(piece)
            except Exception as exc:  # noqa: BLE001
                if _recover_mid_stream_asr(exc):
                    continue
                _fail(f"asr_session_failed:{type(exc).__name__}", outcome="uncertain")
                return
            del pending[:nbytes]
            consecutive_asr_failures = 0
            segment_samples += take
            ime_idle_samples += take
            if silence_meter.observe(_pcm_rms(piece)):
                silence_run += take
            else:
                silence_run = 0
            raw_partial = str(response.get("text", "") or "")
            if raw_partial:
                segment_raw_partial = raw_partial
            if raw_partial or held_raw:
                formatter = _ensure_corrector()
                display = join_raw_tail(held_raw, raw_partial)
                try:
                    if last_partial_snapshot is not None and display == last_partial_snapshot:
                        # Same original snapshot as the last submit(): submit()
                        # can only return the deterministic text, but a
                        # SemIf/Jev judgment started for this exact snapshot
                        # may be ready now. Poll it so the correction reaches
                        # the preedit before finish()/the segment boundary.
                        corrected = formatter.poll(display)
                    else:
                        last_partial_snapshot = display
                        corrected = formatter.submit(display)
                    display = str(corrected or display)
                except Exception:  # noqa: BLE001
                    pass
                # Normalise for DISPLAY only; held_raw stays raw.
                if not _preedit(buffered_canonical + normalize_final_text(display)):
                    return
            # TTL keepalive: the composition token expires after 120 s of
            # IME inactivity. Long silence commits nothing, so re-touch the
            # same token with the current (possibly empty) preedit.
            if ime_idle_samples >= int(guard.CONTINUOUS_IME_REFRESH_S * rate):
                if not _preedit(last_display, refresh=True):
                    return
            hard = segment_samples >= max_samples
            soft = segment_samples >= min_samples and silence_run >= silence_need
            if hard or soft or (eof and not pending):
                if not _rotate(final=bool(eof and not pending)):
                    return
                if eof and not pending:
                    return
    except Exception as exc:  # noqa: BLE001
        # Unexpected worker failure (preedit raise, reader OSError, …): route
        # through the same fail-closed path so the live socket is cancelled,
        # the IME preedit is retracted, and the fatal callback stops the mic.
        if not failed:
            _fail(f"continuous_unexpected:{type(exc).__name__}", outcome="uncertain")
    finally:
        # Bounded read: at most _HISTORY_CHARS+1 are loaded. Truncation
        # policy keeps the FIRST characters (the committed prefix is never
        # altered); only unbounded tail history is dropped.
        text = ""
        try:
            spool.flush()
            with open(spool.name, encoding="utf-8") as fh:
                text = fh.read(_HISTORY_CHARS + 1)
        except OSError:
            text = ""
        # Preserve confirmed prefix plus the uncertain full tail for manual
        # inspection/copy. In buffered mode the hypothesis already includes
        # spool entries; concatenating those would duplicate the prefix.
        if failed and worker.outcome in {"stale", "uncertain"}:
            if int(getattr(worker, "segments_committed", 0) or 0):
                text = text[:committed_chars_total] + recovery_text
            else:
                text = recovery_text or text
        worker.final_text = text[:_HISTORY_CHARS]
        try:
            spool.close()
        except Exception:  # noqa: BLE001
            pass
        # The spool is read once on stop; never leave per-turn files behind.
        try:
            Path(spool.name).unlink(missing_ok=True)
        except OSError:
            pass
        worker.transcript_path = ""
        _close_corrector()
