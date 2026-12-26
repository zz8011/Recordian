"""Recording control and hotkey handler factories for Recordian.

Provides :func:`build_hotkey_handlers` (oneshot mode) and
:func:`build_ptt_hotkey_handlers` (PTT / toggle mode), along with
helper functions for audio cues and text commit.
"""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from .audio_feedback import play_sound
from .auto_lexicon import AutoLexicon
from .duration_guard import clamp_oneshot_duration_s, recording_limit_s_for_provider
from .linux_commit import (
    _fcitx_committer_from,
    get_focused_window_id,
    paste_to_enter_delay_seconds,
    resolve_committer,
    send_hard_enter,
)
from .linux_dictate import (
    RecordProcessHandle,
    choose_record_backend,
    create_provider,
    recording_file_suffix,
    run_dictate_once,
    start_record_process,
    stop_record_process,
)
from .output_mute import begin_output_mute
from .postprocess_pipeline import (
    PostprocessPipelineContext,
    _apply_target_window,
    _extract_refine_postprocess_rule,
    _resolve_auto_hard_enter,
    run_postprocess_pipeline,
)
from .realtime_asr import (
    _RealtimeASRWorkerHandle,
    _start_realtime_asr_worker,
)
from .remote_paste.client import resolve_remote_paste_routing
from .runtime_deps import ensure_ffmpeg_available
from .state_manager import RecordingState
from .text_cleanup import _normalize_final_text
from .wake_session_monitor import (
    WakeSessionMonitorContext,
    start_wake_session_monitor,
)


def build_hotkey_handlers(
    *,
    args: argparse.Namespace,
    on_result: Callable[[dict[str, object]], None],
    on_error: Callable[[dict[str, object]], None],
    on_busy: Callable[[dict[str, object]], None],
) -> tuple[Callable[[], None], Callable[[], None], threading.Event]:
    """Create trigger and exit handlers for hotkey events."""
    state_lock = threading.Lock()
    run_lock = threading.Lock()
    stop_event = threading.Event()
    cooldown_s = max(0.0, args.cooldown_ms / 1000.0)
    state = {"last_trigger": 0.0}

    def _run_once() -> None:
        now = time.monotonic()
        # 使用独立状态锁保护节流读写，避免与运行锁互相干扰
        with state_lock:
            if now - state["last_trigger"] < cooldown_s:
                return
            state["last_trigger"] = now

        if not run_lock.acquire(blocking=False):
            on_busy({"event": "busy", "reason": "dictation_in_progress"})
            return

        def _worker() -> None:
            try:
                _play_global_cue(args, "on")
                result = run_dictate_once(_oneshot_args_within_duration_limit(args))
                on_result({"event": "result", "result": asdict(result)})
            except Exception as exc:  # noqa: BLE001
                on_error({"event": "error", "error": f"{type(exc).__name__}: {exc}"})
            finally:
                _play_global_cue(args, "off")
                run_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def _exit() -> None:
        stop_event.set()

    return _run_once, _exit, stop_event


def _oneshot_args_within_duration_limit(args: argparse.Namespace) -> argparse.Namespace:
    """Clamp a oneshot ``--duration`` to the Confucius protective limit.

    See :mod:`recordian.duration_guard`. Returns ``args`` unchanged for
    other providers or durations already within the limit.
    """
    raw_duration = getattr(args, "duration", None)
    clamped = clamp_oneshot_duration_s(
        str(getattr(args, "asr_provider", "")),
        None if raw_duration is None else float(raw_duration),
    )
    if clamped == raw_duration:
        return args
    clone = argparse.Namespace(**vars(args))
    clone.duration = clamped
    return clone


def _play_global_cue(args: argparse.Namespace, cue: str) -> None:
    custom_path = getattr(args, "sound_on_path", "") if cue == "on" else getattr(args, "sound_off_path", "")
    # Backward compatibility: older config only had wake_beep_path.
    legacy = getattr(args, "wake_beep_path", "")
    play_sound(cue=cue, custom_path=custom_path, legacy_beep_path=legacy)


def _commit_text(committer: Any, text: str, *, auto_hard_enter: bool = False) -> dict[str, object]:
    stripped = text.strip()
    if not stripped:
        return {"backend": committer.backend_name, "committed": False, "detail": "empty_text"}
    try:
        result = committer.commit(stripped)
        detail = str(result.detail)
        if result.committed and auto_hard_enter:
            enter_delay_s = paste_to_enter_delay_seconds(result)
            if enter_delay_s > 0.0:
                time.sleep(enter_delay_s)
            enter_result = send_hard_enter(committer)
            enter_detail = str(enter_result.detail)
            detail = f"{detail};{enter_detail}" if detail else enter_detail
        return {"backend": result.backend, "committed": result.committed, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        return {"backend": committer.backend_name, "committed": False, "detail": str(exc)}


def _composition_capable_committer(committer: Any) -> bool:
    """True when the commit chain contains an fcitx composition committer.

    Used by the PTT deadline path: for a composition-capable backend a
    BeginSession call may still be in flight (busctl timeout is longer than
    a short join) when the worker join times out, so the controller can
    NEVER classify that worker as "no composition" — the only safe
    classification is uncertain (fallback suppressed). Legacy backends
    (xdotool-clipboard, wtype, …) have no composition API and keep the
    full-audio fallback.
    """
    return _fcitx_committer_from(committer) is not None


def build_ptt_hotkey_handlers(
    *,
    args: argparse.Namespace,
    on_result: Callable[[dict[str, object]], None],
    on_error: Callable[[dict[str, object]], None],
    on_busy: Callable[[dict[str, object]], None],
    on_state: Callable[[dict[str, object]], None],
    timer_factory: Callable[[float, Callable[[], None]], Any] | None = None,
) -> tuple[Callable[..., bool], Callable[[], bool], Callable[[], None], threading.Event]:
    if timer_factory is None:
        timer_factory = threading.Timer
    lock = threading.Lock()
    stop_event = threading.Event()
    cooldown_s = max(0.0, args.cooldown_ms / 1000.0)
    ffmpeg_bin = ensure_ffmpeg_available()
    recorder_backend = choose_record_backend(args.record_backend, ffmpeg_bin)
    base_committer = resolve_committer(args.commit_backend)
    committer = base_committer
    agent_hub = getattr(args, "_agent_hub", None)
    provider = create_provider(args)
    auto_lexicon: AutoLexicon | None = None
    if bool(getattr(args, "enable_auto_lexicon", True)):
        try:
            auto_lexicon = AutoLexicon(
                db_path=Path(getattr(args, "auto_lexicon_db", "~/.config/recordian/auto_lexicon.db")),
                max_hotwords=int(getattr(args, "auto_lexicon_max_hotwords", 40)),
                min_accepts=int(getattr(args, "auto_lexicon_min_accepts", 2)),
                max_terms=int(getattr(args, "auto_lexicon_max_terms", 5000)),
                max_auto_hotwords=int(getattr(args, "auto_lexicon_max_auto_hotwords", 15)),
            )
            if args.debug_diagnostics:
                on_state(
                    {
                        "event": "log",
                        "message": (
                            "diag auto_lexicon enabled"
                            f" db={str(Path(getattr(args, 'auto_lexicon_db', '')).expanduser())}"
                            f" min_accepts={int(getattr(args, 'auto_lexicon_min_accepts', 2))}"
                            f" max_hotwords={int(getattr(args, 'auto_lexicon_max_hotwords', 40))}"
                        ),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            auto_lexicon = None
            on_state({"event": "log", "message": f"auto_lexicon_disabled: {type(exc).__name__}: {exc}"})

    lexicon_registry = None
    try:
        from .hotword_corrector import lexicon_registry_from_args

        lexicon_registry = lexicon_registry_from_args(args)
        if lexicon_registry is not None:
            args._lexicon_registry = lexicon_registry
            if args.debug_diagnostics:
                st = lexicon_registry.status()
                on_state(
                    {
                        "event": "log",
                        "message": (
                            "diag dynamic_lexicon enabled"
                            f" snapshots={len(st.get('snapshots') or [])}"
                            f" tier1={st.get('tier1_count', 0)}"
                            f" tier2={st.get('tier2_terms', 0)}"
                        ),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        lexicon_registry = None
        if args.debug_diagnostics:
            on_state({"event": "log", "message": f"diag dynamic_lexicon_disabled: {type(exc).__name__}: {exc}"})

    def _resolve_hotwords() -> list[str]:
        from .hotword_corrector import compose_effective_hotwords

        try:
            return compose_effective_hotwords(args, auto_lexicon=auto_lexicon, lexicon_registry=lexicon_registry)
        except Exception as exc:  # noqa: BLE001
            if args.debug_diagnostics:
                on_state({"event": "log", "message": f"diag auto_lexicon_compose_failed: {exc}"})
            return list(getattr(args, "hotword", []) or [])

    # Initialize text refiner if enabled
    from .providers.base_text_refiner import BaseTextRefiner

    refiner: BaseTextRefiner | None = None
    refine_postprocess_rule = "none"
    if getattr(args, "enable_text_refine", False):
        from .preset_manager import PresetManager

        # 优先级：--refine-prompt > --refine-preset > default preset
        initial_preset: str | None = None
        custom_prompt = getattr(args, "refine_prompt", "")
        if not custom_prompt:
            # 使用 preset
            preset_name = getattr(args, "refine_preset", "default")
            preset_mgr = PresetManager()
            try:
                custom_prompt = preset_mgr.load_preset(preset_name)
                initial_preset = preset_name
                on_state({"event": "log", "message": f"使用预设: {preset_name}"})
            except FileNotFoundError as e:
                on_state({"event": "log", "message": f"预设加载失败: {e}"})
                custom_prompt = None
        refine_postprocess_rule, custom_prompt = _extract_refine_postprocess_rule(custom_prompt)
        if args.debug_diagnostics:
            on_state({"event": "log", "message": f"diag refine_postprocess_rule={refine_postprocess_rule}"})

        # 选择 provider：local, cloud, llamacpp
        refine_provider = getattr(args, "refine_provider", "local")

        if refine_provider == "cloud":
            from .providers import CloudLLMRefiner

            api_key = str(getattr(args, "refine_api_key", "")).strip()
            api_model = str(getattr(args, "refine_api_model", "")).strip()
            if not api_model:
                raise RuntimeError("使用 cloud provider 需要设置 --refine-api-model")

            refiner = CloudLLMRefiner(
                api_base=getattr(args, "refine_api_base", "https://api.minimaxi.com/anthropic"),
                api_key=api_key,
                model=api_model,
                max_tokens=getattr(args, "refine_max_tokens", 512),
                temperature=0.1,
                prompt_template=custom_prompt if custom_prompt else None,
                enable_thinking=getattr(args, "enable_thinking", False),
                timeout=float(getattr(args, "refine_timeout", 120.0)),
            )
            on_state({"event": "log", "message": f"使用云端 LLM: {refiner.model}"})
        elif refine_provider == "llamacpp":
            from .providers import LlamaCppTextRefiner

            model_path = getattr(args, "refine_model", "")
            if not model_path:
                raise RuntimeError("使用 llamacpp provider 需要设置 --refine-model 为 GGUF 模型路径")

            refiner = LlamaCppTextRefiner(
                model_path=model_path,
                n_gpu_layers=getattr(args, "refine_n_gpu_layers", -1),
                max_new_tokens=getattr(args, "refine_max_tokens", 512),
                temperature=0.1,
                prompt_template=custom_prompt if custom_prompt else None,
                enable_thinking=getattr(args, "enable_thinking", False),
            )
            on_state({"event": "log", "message": f"使用 llama.cpp: {refiner.provider_name}"})
        else:
            from .providers import Qwen3TextRefiner

            refiner = Qwen3TextRefiner(
                model_name=getattr(args, "refine_model", "Qwen/Qwen3-0.6B"),
                device=getattr(args, "refine_device", "cuda"),
                max_new_tokens=getattr(args, "refine_max_tokens", 512),
                prompt_template=custom_prompt if custom_prompt else None,
                enable_thinking=getattr(args, "enable_thinking", False),
            )
            on_state({"event": "log", "message": f"使用本地模型: {refiner.model_name}"})

        refiner.active_preset = initial_preset
        refiner.postprocess_rule = refine_postprocess_rule

    if args.warmup:
        on_state({"event": "model_warmup", "status": "starting", "provider": provider.provider_name})
        t0 = time.perf_counter()
        with TemporaryDirectory(prefix="recordian-ptt-warmup-") as temp_dir:
            wav_path = Path(temp_dir) / "warmup.wav"
            # Create a minimal valid WAV file with 0.1s of silence (1600 samples at 16kHz)
            import struct

            sample_rate = 16000
            num_samples = 1600  # 0.1 second
            data_size = num_samples * 2  # 16-bit samples
            wav_data = (
                struct.pack(
                    "<4sI4s4sIHHIIHH4sI",
                    b"RIFF",
                    36 + data_size,
                    b"WAVE",
                    b"fmt ",
                    16,  # fmt chunk size
                    1,  # PCM
                    1,  # mono
                    sample_rate,
                    sample_rate * 2,  # byte rate
                    2,  # block align
                    16,  # bits per sample
                    b"data",
                    data_size,
                )
                + b"\x00" * data_size
            )
            wav_path.write_bytes(wav_data)
            provider.transcribe_file(wav_path, hotwords=[])
        on_state(
            {
                "event": "model_warmup",
                "status": "ready",
                "provider": provider.provider_name,
                "latency_ms": (time.perf_counter() - t0) * 1000,
            }
        )

        # Warmup refiner if enabled
        if refiner:
            on_state({"event": "refiner_warmup", "status": "starting", "provider": refiner.provider_name})
            t0 = time.perf_counter()
            try:
                refiner.refine("测试")
            except Exception as exc:  # noqa: BLE001
                on_state(
                    {
                        "event": "refiner_warmup",
                        "status": "failed",
                        "provider": refiner.provider_name,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                on_state({"event": "log", "message": f"refiner_warmup_failed: {type(exc).__name__}: {exc}"})
            else:
                on_state(
                    {
                        "event": "refiner_warmup",
                        "status": "ready",
                        "provider": refiner.provider_name,
                        "latency_ms": (time.perf_counter() - t0) * 1000,
                    }
                )

    _IDLE_VOICE_STATE: dict[str, object] = {
        "record_source": "hotkey",
        "voice_session_active": False,
        "voice_last_speech_ts": 0.0,
        "voice_started_ts": 0.0,
        "voice_speech_detected": False,
        "voice_auto_stopping": False,
        "voice_semantic_enabled": False,
        "voice_semantic_has_text": False,
        "voice_semantic_last_text_ts": 0.0,
        "voice_semantic_last_text": "",
        "voice_owner_filter_enabled": False,
        "voice_owner_active": True,
        "voice_owner_seen": False,
        "voice_owner_last_score": -1.0,
    }

    state_lock = threading.RLock()
    state: dict[str, object] = {
        "last_trigger": 0.0,
        "process": None,
        "temp_dir": None,
        "audio_path": None,
        "record_started_at": None,
        "target_window_id": None,
        "level_stop": None,  # threading.Event to stop audio level sampling
        "processing_thread": None,
        "recording_state": RecordingState.IDLE,
        "agent_capture": None,
        **_IDLE_VOICE_STATE,
        "duration_limit_timer": None,
    }

    def _get_state(key: str) -> object:
        """线程安全地读取状态"""
        with state_lock:
            return state.get(key)

    def _set_state(key: str, value: object) -> None:
        """线程安全地设置状态"""
        with state_lock:
            state[key] = value

    def _update_state(updates: dict[str, object]) -> None:
        """线程安全地批量更新状态"""
        with state_lock:
            state.update(updates)

    def _cancel_duration_limit_timer() -> None:
        timer = _get_state("duration_limit_timer")
        _set_state("duration_limit_timer", None)
        cancel = getattr(timer, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:  # noqa: BLE001
                pass

    def _safe_cleanup_temp_dir(temp_dir_obj: object) -> None:
        cleanup = getattr(temp_dir_obj, "cleanup", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass

    def _cancel_realtime_worker(worker: object) -> None:
        if worker is None:
            return
        cancel_event = getattr(worker, "cancel_event", None)
        if cancel_event is not None:
            try:
                cancel_event.set()
            except Exception:  # noqa: BLE001
                pass
        cancel_session = getattr(worker, "cancel_session", None)
        if callable(cancel_session):
            try:
                cancel_session()
            except Exception:  # noqa: BLE001
                pass
        leftover_session = getattr(worker, "composition_session", None)
        cancel_leftover = getattr(leftover_session, "cancel", None)
        if callable(cancel_leftover):
            try:
                cancel_leftover()
            except Exception:  # noqa: BLE001
                pass

    def _transition_to_idle() -> None:
        _cancel_duration_limit_timer()
        _update_state(
            {
                "process": None,
                "output_mute": None,
                "temp_dir": None,
                "audio_path": None,
                "record_started_at": None,
                "level_stop": None,
                "realtime_asr_worker": None,
                "agent_capture": None,
                "recording_state": RecordingState.IDLE,
                **_IDLE_VOICE_STATE,
            }
        )

    def _wait_for_processing_completion() -> None:
        processing_thread = _get_state("processing_thread")
        if (
            isinstance(processing_thread, threading.Thread)
            and processing_thread.is_alive()
            and processing_thread is not threading.current_thread()
        ):
            processing_thread.join()

    def _on_duration_limit(record_handle: object, limit_s: float) -> None:
        # Fires from the timer thread. NO precheck here: the handle identity
        # check and the consumption of state["process"] must happen in the
        # SAME _stop_recording critical section, otherwise a manual stop +
        # new start between precheck and stop would let this stale callback
        # stop the NEW recording (TOCTOU). A lost race is a silent no-op —
        # the user-visible limit notification is emitted only for the stop
        # that was actually accepted.
        with state_lock:
            worker = state.get("realtime_asr_worker")
            if (
                state.get("process") is record_handle
                and isinstance(worker, _RealtimeASRWorkerHandle)
                and bool(getattr(worker, "continuous", False))
            ):
                # Continuous capability CONFIRMED (segments-capable
                # composition session + Confucius realtime worker): segment
                # rotation enforces the per-socket audio budget on sample
                # counts, so the 25 s fallback guard must not kill the one
                # microphone. Mere worker existence (old plugin / refused /
                # preview-only) does NOT skip — the guard stays in force.
                return
        _stop_recording(expected_handle=record_handle, limit_s=limit_s)

    def _restore_output(lease, *, emit_error: bool = True) -> str | None:
        if lease is not None:
            try:
                lease.end()
            except Exception as exc:
                err_msg = f"音箱恢复失败，将在服务退出时重试：{exc}"
                if emit_error:
                    on_error({"event": "error", "error": err_msg})
                return err_msg
        return None

    def _start_recording(trigger_source: str = "hotkey") -> bool:
        nonlocal committer
        now = time.monotonic()
        busy = False
        with state_lock:
            last_trigger = float(cast(float, state.get("last_trigger", 0.0)))
            if now - last_trigger < cooldown_s:
                return False
            if not lock.acquire(blocking=False):
                # Busy rejection must not overwrite last_trigger / extend cooldown.
                busy = True
            else:
                state["last_trigger"] = now
        if busy:
            on_busy({"event": "busy", "reason": "dictation_in_progress"})
            return False

        temp_dir: TemporaryDirectory[str] | None = None
        record_handle: RecordProcessHandle | subprocess.Popen[Any] | None = None
        realtime_worker: _RealtimeASRWorkerHandle | None = None
        output_mute = None
        agent_capture = None
        published = False
        try:
            from .wayland_desktop import select_desktop_committer

            # Only the owner of the recording slot may replace its target.
            # Busy hotkeys must leave the active capture/processing untouched.
            target_wid = get_focused_window_id()
            _set_state("target_window_id", target_wid)
            agent_capture = agent_hub.begin_capture(trigger_source) if agent_hub is not None else None
            capture_args = agent_capture.arguments(args) if agent_capture is not None else args
            committer = (
                agent_capture.sink
                if agent_capture is not None and agent_capture.mode == "agent"
                else select_desktop_committer(base_committer)
            )
            _apply_target_window(committer, {"target_window_id": target_wid})
            if args.debug_diagnostics:
                on_state(
                    {
                        "event": "log",
                        "message": (
                            f"diag capture target_window_id={target_wid}"
                            f" commit_backend={getattr(committer, 'backend_name', 'unknown')}"
                        ),
                    }
                )
            _set_state("recording_state", RecordingState.RECORDING)
            temp_dir = TemporaryDirectory(prefix="recordian-ptt-")
            audio_path = Path(temp_dir.name) / f"input{recording_file_suffix(recorder_backend, str(args.record_format))}"
            output_mute = begin_output_mute()
            record_handle = start_record_process(
                args=args,
                ffmpeg_bin=ffmpeg_bin,
                recorder_backend=recorder_backend,
                output_path=audio_path,
                duration_s=None,
                enable_monitor=True,
            )
            with state_lock:
                state.update(
                    {
                        "process": record_handle,
                        "output_mute": output_mute,
                        "temp_dir": temp_dir,
                        "audio_path": audio_path,
                        "record_started_at": time.perf_counter(),
                        "record_source": trigger_source,
                        "voice_session_active": trigger_source == "voice_wake",
                        "voice_last_speech_ts": time.monotonic(),
                        "voice_started_ts": time.monotonic(),
                        "voice_speech_detected": False,
                        "voice_auto_stopping": False,
                        "voice_semantic_enabled": trigger_source == "voice_wake"
                        and bool(getattr(args, "wake_use_semantic_gate", False)),
                        "voice_semantic_has_text": False,
                        "voice_semantic_last_text_ts": 0.0,
                        "voice_semantic_last_text": "",
                        "voice_owner_filter_enabled": trigger_source == "voice_wake"
                        and bool(getattr(args, "wake_owner_verify", False)),
                        # Optimistically allow the first speech frames after wake trigger.
                        # Owner verification can still deactivate the session once there
                        # is enough audio to make a real decision.
                        "voice_owner_active": True,
                        "voice_owner_seen": False,
                        "voice_owner_last_score": -1.0,
                        "realtime_asr_worker": None,
                        "agent_capture": agent_capture,
                        "capture_args": capture_args,
                    }
                )
                published = True
            on_state({"event": "recording_started", "record_backend": recorder_backend, "audio_path": str(audio_path)})

            # Start audio level sampling thread
            level_stop = threading.Event()
            _set_state("level_stop", level_stop)
            # Security invariant lives in wake_session_monitor: owner_audio_chunks uses deque(maxlen=100).
            def _stop_wake_recording(_handle: object = record_handle) -> bool:
                return _stop_recording(expected_handle=_handle)

            start_wake_session_monitor(
                WakeSessionMonitorContext(
                    args=capture_args,
                    record_handle=record_handle,
                    provider=provider,
                    stop_event=level_stop,
                    get_state=_get_state,
                    set_state=_set_state,
                    resolve_hotwords=_resolve_hotwords,
                    # Bind to this exact record_handle so a delayed auto-stop from
                    # a finished voice-wake turn can never kill a newer recording.
                    stop_recording=_stop_wake_recording,
                    normalize_final_text=_normalize_final_text,
                    on_state=on_state,
                )
            )
            routing = resolve_remote_paste_routing(capture_args)
            # Reads the config file — keep file IO outside state_lock.
            auto_hard_enter = _resolve_auto_hard_enter(capture_args)

            def _capture_fatal(reason: str) -> None:
                # Bound to THIS start's exact record handle: a fatal from the
                # realtime/continuous worker (network, monitor overflow,
                # stale/uncertain IME) stops only its own recording. A late
                # fire after the slot was consumed is a silent no-op.
                on_state(
                    {
                        "event": "log",
                        "message": f"realtime_capture_fatal: {reason} — 终止本次采集",
                    }
                )
                _stop_recording(expected_handle=record_handle)

            # Protective duration limit (duration_guard.py). Confucius only;
            # other providers get no timer.
            duration_limit_s = recording_limit_s_for_provider(provider)
            limit_timer = None
            orphan_worker = None
            # Worker creation + registration + timer arming happen in ONE
            # state_lock critical section gated on record-handle ownership.
            # _start_realtime_asr_worker is nonblocking here (opens the
            # monitor reader — a queue append — and spawns the daemon worker
            # thread; the network session lives inside that thread), so no
            # join/network/file IO sits under the lock. A concurrent stop
            # therefore either runs BEFORE this section — ownership already
            # lost (state["process"] consumed): the factory is skipped
            # entirely, no orphan worker is created, and this start must NOT
            # mutate state, clean up temp_dir, or release the lock (the
            # postprocess thread owns those) — or AFTER it, snapshotting the
            # registered worker and joining/cancelling it through the normal
            # stop path. (state_lock is an RLock: a same-thread reentrant
            # stop from inside the factory is re-checked after the factory
            # returns, and a worker returned into a consumed slot is disposed
            # below instead of being written back.) The timer delay counts
            # from the recorded start time, not from arming time;
            # timer_factory only constructs the object, start() (which spawns
            # the thread for threading.Timer) happens outside the lock.
            with state_lock:
                if state.get("process") is record_handle:
                    realtime_worker = _start_realtime_asr_worker(
                        args=capture_args,
                        provider=provider,
                        record_handle=record_handle,
                        committer=committer,
                        enable_local_commit=bool(routing.commit_local),
                        auto_hard_enter=auto_hard_enter,
                        resolve_hotwords=_resolve_hotwords,
                        normalize_final_text=_normalize_final_text,
                        on_state=on_state,
                        refine_enabled=refiner is not None,
                        on_capture_fatal=_capture_fatal,
                    )
                    if realtime_worker is not None:
                        if state.get("process") is record_handle:
                            state["realtime_asr_worker"] = realtime_worker
                        else:
                            # state_lock is reentrant: a same-thread stop
                            # inside the factory may have consumed the
                            # recording while the worker was being created.
                            # Never write the stale handle back into state
                            # owned by the stop/newer session — dispose the
                            # returned worker below (outside the lock).
                            orphan_worker = realtime_worker
                            realtime_worker = None
                    if duration_limit_s is not None:
                        started_at = state.get("record_started_at")
                        if state.get("process") is record_handle and started_at is not None:
                            remaining_s = max(
                                0.0, duration_limit_s - (time.perf_counter() - float(cast(float, started_at)))
                            )
                            limit_timer = timer_factory(
                                remaining_s,
                                lambda: _on_duration_limit(record_handle, duration_limit_s),
                            )
                            limit_timer.daemon = True
                            state["duration_limit_timer"] = limit_timer
            if orphan_worker is not None:
                # Contract: cancel_event stops the worker from writing and it
                # never commits; cancel_session closes the ASR session.
                orphan_cancel_event = getattr(orphan_worker, "cancel_event", None)
                if orphan_cancel_event is not None:
                    orphan_cancel_event.set()
                orphan_cancel_session = getattr(orphan_worker, "cancel_session", None)
                if callable(orphan_cancel_session):
                    try:
                        orphan_cancel_session()
                    except Exception:  # noqa: BLE001
                        pass
            if limit_timer is not None:
                limit_timer.start()
            return True
        except Exception:  # noqa: BLE001
            # Abort ownership is claimed by EXACT record-handle identity, not
            # by recording_state (a NEWER recording is RECORDING too) and
            # never by reading current state slots (they may belong to the
            # newer session). Atomic check+consume under state_lock: after
            # the consume, state["process"] is None, so a later stop cannot
            # claim this recording twice. Lost ownership (a concurrent stop
            # consumed it, or a newer session owns the slot) means: no state
            # mutation, no cleanup, no lock release — the rightful owner does
            # those. The outer lock stays held until an accepted abort has
            # finished cleaning up.
            abort_temp_dir: TemporaryDirectory[str] | None = None
            abort_level_stop: object = None
            abort_timer: object = None
            claimed = False
            with state_lock:
                if (published and state.get("process") is record_handle) or (not published):
                    claimed = True
                    abort_temp_dir = cast(TemporaryDirectory[str] | None, state.get("temp_dir")) or temp_dir
                    abort_level_stop = state.get("level_stop")
                    abort_timer = state.get("duration_limit_timer")
                    state.update(
                        {
                            "process": None,
                            "output_mute": None,
                            "temp_dir": None,
                            "audio_path": None,
                            "record_started_at": None,
                            "level_stop": None,
                            "duration_limit_timer": None,
                            "realtime_asr_worker": None,
                            "agent_capture": None,
                            "recording_state": RecordingState.IDLE,
                            **_IDLE_VOICE_STATE,
                        }
                    )
            if claimed:
                # All blocking work happens here, outside state_lock, on THIS
                # start's snapshots only. Every cleanup step is guarded so
                # lock.release() and agent_hub.end_capture() ALWAYS run.
                unmute_error: str | None = None
                try:
                    abort_timer_cancel = getattr(abort_timer, "cancel", None)
                    if callable(abort_timer_cancel):
                        try:
                            abort_timer_cancel()
                        except Exception:  # noqa: BLE001
                            pass
                    if isinstance(abort_level_stop, threading.Event):
                        abort_level_stop.set()
                    _cancel_realtime_worker(realtime_worker)
                    if record_handle is not None:
                        # Do not leave our own recorder running on init failure.
                        try:
                            stop_record_process(record_handle, recorder_backend=recorder_backend)
                        except Exception:  # noqa: BLE001
                            pass
                    unmute_error = _restore_output(output_mute, emit_error=False)
                    _safe_cleanup_temp_dir(abort_temp_dir)
                finally:
                    try:
                        if agent_hub is not None:
                            agent_hub.end_capture(agent_capture)
                    finally:
                        lock.release()
                if unmute_error:
                    on_error({"event": "error", "error": unmute_error})
            raise

    def _stop_recording(
        *,
        expected_handle: object | None = None,
        limit_s: float | None = None,
    ) -> bool:
        with state_lock:
            process = state.get("process")
            started = state.get("record_started_at")
            audio_path = state.get("audio_path")
            temp_dir = state.get("temp_dir")
            level_stop = state.get("level_stop")
            owner_filter_enabled = bool(state.get("voice_owner_filter_enabled"))
            owner_seen = bool(state.get("voice_owner_seen"))
            try:
                owner_last_score = float(cast(float, state.get("voice_owner_last_score")))
            except Exception:
                owner_last_score = -1.0
            realtime_asr_worker = state.get("realtime_asr_worker")
            duration_limit_timer = state.get("duration_limit_timer")
            agent_capture = state.get("agent_capture")
            capture_args = cast(argparse.Namespace, state.get("capture_args", args))
            if process is None or audio_path is None or temp_dir is None or started is None:
                return False
            if expected_handle is not None and process is not expected_handle:
                # Stale duration-limit callback: the recording slot is owned
                # by a NEWER session (or already consumed). The identity check
                # and the consumption of state["process"] below happen in this
                # same critical section, so a stale timer can never stop the
                # next recording, even if it started running before the
                # previous session's timer was cancelled.
                return False

            # Narrow dict[str, object] values to expected types after None-guard.
            output_mute = state.get("output_mute")
            _process = cast(RecordProcessHandle | subprocess.Popen[Any], process)
            _started = cast(float, started)
            _audio_path = cast(Path, audio_path)
            _temp_dir = cast(TemporaryDirectory[str], temp_dir)

            state.update(
                {
                    "process": None,
                    "audio_path": None,
                    "temp_dir": None,
                    "record_started_at": None,
                    "level_stop": None,
                    "recording_state": RecordingState.PROCESSING,
                    "output_mute": None,
                    "agent_capture": None,
                    **_IDLE_VOICE_STATE,
                    "realtime_asr_worker": None,
                    "duration_limit_timer": None,
                }
            )

        # Cancel outside the lock; cancel() on an already-firing timer only
        # sets its finished event, and the atomic handle check above makes a
        # late fire a no-op. Never join the timer (it may be this thread).
        cancel_timer = getattr(duration_limit_timer, "cancel", None)
        if callable(cancel_timer):
            try:
                cancel_timer()
            except Exception:  # noqa: BLE001
                pass

        if limit_s is not None:
            # User-visible notice only for the stop that was ACCEPTED above
            # (a stale callback that lost the race returns silently). Emitted
            # outside state_lock; the usual processing_started/result events
            # follow from the normal stop path below.
            on_state(
                {
                    "event": "recording_duration_limit",
                    "limit_s": limit_s,
                    "provider": getattr(provider, "provider_name", "unknown"),
                }
            )

        if isinstance(level_stop, threading.Event):
            level_stop.set()

        unmute_error: str | None = None
        try:
            try:
                stop_record_process(_process, recorder_backend=recorder_backend)
            finally:
                unmute_error = _restore_output(output_mute, emit_error=False)
        except Exception as exc:  # noqa: BLE001
            try:
                _cancel_realtime_worker(realtime_asr_worker)
                _safe_cleanup_temp_dir(_temp_dir)
                _transition_to_idle()
            finally:
                try:
                    if agent_hub is not None:
                        agent_hub.end_capture(agent_capture)
                finally:
                    lock.release()
            if unmute_error:
                on_error({"event": "error", "error": unmute_error})
            on_error({"event": "error", "error": f"{type(exc).__name__}: {exc}"})
            return False

        if unmute_error:
            on_state({"event": "log", "message": f"output_unmute_failed: {unmute_error}"})

        record_latency_ms = (time.perf_counter() - _started) * 1000
        audio_path = Path(_audio_path)
        on_state(
            {
                "event": "processing_started",
                "record_backend": recorder_backend,
                "audio_path": str(audio_path),
                "record_latency_ms": record_latency_ms,
            }
        )

        def _worker() -> None:
            deferred_results: list[dict[str, object]] = []
            deferred_errors: list[dict[str, object]] = []
            if unmute_error:
                deferred_errors.append({"event": "error", "error": unmute_error})
            completed = False
            try:

                def _deliver_result(payload):
                    if agent_hub is not None:
                        agent_hub.accept_transcript(
                            agent_capture,
                            payload,
                            failed=bool(getattr(realtime_asr_worker, "error", "")),
                        )
                    deferred_results.append(payload)

                def _defer_error(payload):
                    deferred_errors.append(payload)

                realtime_final_text = ""
                realtime_detected_language = ""
                realtime_transcribe_latency_ms = 0.0
                realtime_commit_info: dict[str, object] | None = None
                realtime_outcome = ""
                realtime_composition_session: object | None = None
                realtime_semif_applied = False
                realtime_composition_started = False
                realtime_segments_committed = 0
                if isinstance(realtime_asr_worker, _RealtimeASRWorkerHandle):
                    asr_timeout_s = float(getattr(args, "asr_timeout_s", 30.0))
                    realtime_composition_started = bool(getattr(realtime_asr_worker, "composition_started", False))
                    realtime_asr_worker.thread.join(timeout=asr_timeout_s)
                    if realtime_asr_worker.thread.is_alive():
                        # Signal the worker first so a late finish can no
                        # longer write preedit or commit the partial text.
                        cancel_event = getattr(realtime_asr_worker, "cancel_event", None)
                        if cancel_event is not None:
                            cancel_event.set()
                        cancel_session = realtime_asr_worker.cancel_session
                        if cancel_session is not None:
                            try:
                                cancel_session()
                            except Exception:
                                pass
                        # The pre-join snapshot of composition_started is
                        # NOT trustworthy here: a Begin pending during the
                        # join may have completed since, and one may still be
                        # in flight right now. composition_started is
                        # irreversible (False→True only), so re-read it after
                        # the cancel; a refusal (worker.composition_refused)
                        # is equally terminal — its commit_info already says
                        # "suppressed". For a composition-capable backend
                        # even a False reading cannot prove "no session":
                        # the only safe classification is uncertain.
                        composition_now = bool(getattr(realtime_asr_worker, "composition_started", False))
                        refused_now = bool(getattr(realtime_asr_worker, "composition_refused", False))
                        segments_now = int(getattr(realtime_asr_worker, "segments_committed", 0) or 0)
                        begin_may_be_pending = bool(
                            resolve_remote_paste_routing(args).commit_local
                        ) and _composition_capable_committer(committer)
                        if segments_now > 0:
                            # Prefix segments are already on the wire: keep the
                            # committed-prefix contract even on timeout so the
                            # pipeline never receives prefetched_commit_info=None
                            # (which would trigger a duplicate full-audio fallback)
                            # while continuous_partial_failure reports the prefix.
                            realtime_segments_committed = segments_now
                            realtime_outcome = "uncertain"
                            realtime_commit_info = {
                                "backend": getattr(committer, "backend_name", "fcitx"),
                                "committed": True,
                                "detail": "realtime_asr_timeout_prefix_kept",
                                "outcome": "uncertain",
                                "segments_committed": segments_now,
                            }
                            on_state(
                                {
                                    "event": "log",
                                    "message": (
                                        "realtime_asr_timeout_prefix_kept:"
                                        f" timeout_s={asr_timeout_s:.1f}"
                                        f" segments_committed={segments_now}"
                                        " 已提交前缀保留，不回退整句提交"
                                    ),
                                }
                            )
                        elif composition_now or refused_now or begin_may_be_pending:
                            # Deadline hit while a composition session held a
                            # preedit on the focused context, was refused, or
                            # a Begin may still be pending: the outcome is
                            # uncertain (the toolkit may have kept/committed
                            # the preedit, the worker may still be writing or
                            # binding). Falling back to a full-sentence
                            # commit could duplicate text or hit the wrong
                            # window, so the pipeline must suppress it.
                            detail = "realtime_asr_timeout_suppressed"
                            if refused_now:
                                detail = "realtime_asr_timeout_refused_suppressed"
                            elif not composition_now:
                                detail = "realtime_asr_timeout_suppressed:begin_may_be_pending"
                            realtime_outcome = "uncertain"
                            realtime_commit_info = {
                                "backend": "fcitx",
                                "committed": False,
                                "detail": detail,
                                "outcome": "uncertain",
                            }
                            on_state(
                                {
                                    "event": "log",
                                    "message": (
                                        "realtime_asr_timeout_suppressed:"
                                        f" timeout_s={asr_timeout_s:.1f}"
                                        f" composition_started={composition_now}"
                                        f" refused={refused_now}"
                                        " composition session outcome uncertain —"
                                        " 不回退整句提交，避免重复/错窗口"
                                    ),
                                }
                            )
                        else:
                            on_state(
                                {
                                    "event": "log",
                                    "message": (
                                        "realtime_asr_timeout_fallback:"
                                        f" timeout_s={asr_timeout_s:.1f}"
                                        " using_full_audio_transcription"
                                    ),
                                }
                            )
                    else:
                        realtime_final_text = realtime_asr_worker.final_text
                        realtime_detected_language = realtime_asr_worker.detected_language
                        realtime_transcribe_latency_ms = realtime_asr_worker.transcribe_latency_ms
                        if isinstance(realtime_asr_worker.commit_info, dict):
                            realtime_commit_info = realtime_asr_worker.commit_info
                        realtime_outcome = str(getattr(realtime_asr_worker, "outcome", "") or "")
                        realtime_composition_session = getattr(realtime_asr_worker, "composition_session", None)
                        realtime_semif_applied = bool(getattr(realtime_asr_worker, "semif_applied", False))
                        realtime_segments_committed = int(getattr(realtime_asr_worker, "segments_committed", 0) or 0)
                        if realtime_asr_worker.error:
                            on_state({"event": "log", "message": f"realtime_asr_failed: {realtime_asr_worker.error}"})
                            # A failure does not imply an empty
                            # worker.final_text: continuous dictation keeps the
                            # prefix it already committed, while a preview-only
                            # failure leaves no final text at all. Neither a
                            # partial hypothesis nor that committed prefix is
                            # treated as the final transcript. When a
                            # composition session was
                            # bound, commit_info carries an uncertain/stale
                            # outcome and the pipeline suppresses the
                            # fallback; preview-only failures fall back to
                            # the full-audio transcription below.
                # Once any prefix segment was committed through the IME token,
                # the full-paragraph refiner must not rewrite that prefix:
                # the pipeline gets no refiner at all, and its existing
                # "already committed" contract keeps the prefetched commit
                # (no re-transcription, no second commit, no file fallback).
                pipeline_refiner = refiner if realtime_segments_committed == 0 else None
                if refiner is not None and realtime_segments_committed > 0:
                    on_state(
                        {
                            "event": "log",
                            "message": (
                                "continuous_refine_suppressed: "
                                f"segments_committed={realtime_segments_committed} — "
                                "已提交前缀不参与整段 refine"
                            ),
                        }
                    )
                run_postprocess_pipeline(
                    PostprocessPipelineContext(
                        args=capture_args,
                        audio_path=audio_path,
                        record_backend=recorder_backend,
                        record_latency_ms=record_latency_ms,
                        owner_filter_enabled=owner_filter_enabled,
                        owner_seen=owner_seen,
                        owner_last_score=owner_last_score,
                        state=state,
                        provider=provider,
                        refiner=pipeline_refiner,
                        committer=committer,
                        auto_lexicon=auto_lexicon,
                        refine_postprocess_rule=refine_postprocess_rule,
                        normalize_final_text=_normalize_final_text,
                        resolve_hotwords=_resolve_hotwords,
                        prefetched_asr_text=realtime_final_text,
                        prefetched_detected_language=realtime_detected_language,
                        prefetched_transcribe_latency_ms=realtime_transcribe_latency_ms,
                        prefetched_commit_info=realtime_commit_info,
                        prefetched_outcome=realtime_outcome,
                        prefetched_composition_started=realtime_composition_started,
                        composition_session=realtime_composition_session,
                        prefetched_semif_applied=realtime_semif_applied,
                        on_state=on_state,
                        on_result=_deliver_result,
                        on_error=_defer_error,
                    )
                )
                if realtime_segments_committed > 0 and realtime_outcome not in {"committed", "released_for_refine"}:
                    # A continuous turn that committed a prefix and then
                    # failed is NOT a success: the pipeline result carries the
                    # preserved prefix (never a fallback re-commit), and this
                    # error keeps the failure visible to the user instead of
                    # masquerading as a clean commit.
                    deferred_errors.append(
                        {
                            "event": "error",
                            "error": (
                                "continuous_partial_failure: "
                                f"segments_committed={realtime_segments_committed} "
                                f"outcome={realtime_outcome or 'uncertain'} — "
                                "已提交前缀保留，剩余内容未写入"
                            ),
                        }
                    )
                leftover_session = getattr(realtime_asr_worker, "composition_session", None)
                cancel_leftover = getattr(leftover_session, "cancel", None)
                if callable(cancel_leftover):
                    # Defensive: the pipeline commits or cancels the carried
                    # session; if anything slipped through, clear our own
                    # preedit now (no-op once the session is closed).
                    try:
                        cancel_leftover()
                    except Exception:  # noqa: BLE001
                        pass
                completed = True
            finally:
                _set_state("recording_state", RecordingState.IDLE)
                _set_state("agent_capture", None)
                if not completed:
                    _safe_cleanup_temp_dir(_temp_dir)
                    current = threading.current_thread()
                    with state_lock:
                        if state.get("processing_thread") is current:
                            state["processing_thread"] = None
                try:
                    if agent_hub is not None:
                        agent_hub.end_capture(agent_capture)
                finally:
                    lock.release()

            def _clear_processing_thread_if_owned() -> None:
                current = threading.current_thread()
                with state_lock:
                    if state.get("processing_thread") is current:
                        state["processing_thread"] = None

            try:
                for payload in deferred_results:
                    on_result(payload)
                for err_payload in deferred_errors:
                    try:
                        on_error(err_payload)
                    except Exception:  # noqa: BLE001
                        pass
            finally:
                _safe_cleanup_temp_dir(_temp_dir)
                _clear_processing_thread_if_owned()

        try:
            processing_thread = threading.Thread(target=_worker, name="recordian-postprocess")
            _set_state("processing_thread", processing_thread)
            processing_thread.start()
        except Exception as exc:  # noqa: BLE001
            try:
                _cancel_realtime_worker(realtime_asr_worker)
                _safe_cleanup_temp_dir(_temp_dir)
                _set_state("processing_thread", None)
                _transition_to_idle()
            finally:
                try:
                    if agent_hub is not None:
                        agent_hub.end_capture(agent_capture)
                finally:
                    lock.release()
            on_error({"event": "error", "error": f"{type(exc).__name__}: {exc}"})
            return False
        return True

    def _exit() -> None:
        _stop_recording()
        _wait_for_processing_completion()
        stop_event.set()

    return _start_recording, _stop_recording, _exit, stop_event
