"""Recordian hotkey-driven dictation daemon.

This module serves as the **entry-point** for ``python -m recordian.hotkey_dictate``.
All heavy logic has been decomposed into sibling modules:

* :mod:`arg_parser` — CLI / config argument parsing
* :mod:`recording_controller` — hotkey handler factories (oneshot / PTT / toggle)
* :mod:`realtime_asr` — streaming ASR worker & commit accumulator
* :mod:`state_manager` — recording state enum
* :mod:`text_cleanup` — partial-text delta helpers & final normalisation
"""

from __future__ import annotations

from typing import Any

# ---------------------------------------------------------------------------
# Re-exports for backward compatibility (e.g. tray_gui imports build_parser)
# ---------------------------------------------------------------------------
from .arg_parser import (  # noqa: F401
    DEFAULT_CONFIG_PATH,  # noqa: F401
    _expand_key_name,
    _key_to_names,
    _parse_args_with_config,
    _save_runtime_config,
    build_parser,
    parse_hotkey_spec,
)
from .linux_dictate import run_dictate_once  # noqa: F401
from .postprocess_pipeline import (  # noqa: F401
    _apply_refine_postprocess,
    _apply_target_window,
    _build_refine_prompt_with_guards,
    _build_refine_prompt_with_protected_terms,
    _cleanup_repeat_lite_text,
    _cleanup_stutter_text,
    _coerce_bool,
    _extract_refine_postprocess_rule,
    _resolve_auto_hard_enter,
    _select_refine_correction_terms,
    _select_refine_protected_terms,
    _should_skip_owner_gated_asr,
    _text_contains_term,
)
from .realtime_asr import (  # noqa: F401
    _RealtimeASRWorkerHandle,
    _start_realtime_asr_worker,
)
from .recording_controller import (  # noqa: F401
    _commit_text,
    build_hotkey_handlers,
    build_ptt_hotkey_handlers,
)
from .state_manager import RecordingState  # noqa: F401
from .text_cleanup import (  # noqa: F401
    _normalize_final_text,
    _optimistic_first_partial,
    _revision_delta,
    _stable_prefix_delta,
)
from .wake_session_monitor import (  # noqa: F401
    _adaptive_vad_threshold,
    _display_audio_level,
    _float_to_pcm16le,
    _is_level_speech_frame,
    _is_soft_keepalive_speech_frame,
    _owner_gate_level,
    _pcm16le_to_f32,
    _pick_vad_sample_rate,
    _resample_audio_for_vad,
    _update_speech_evidence,
    _vad_frame_bytes,
)

__all__ = [
    "build_parser",
    "build_hotkey_handlers",
    "build_ptt_hotkey_handlers",
    "main",
    "parse_hotkey_spec",
    "RecordingState",
]


# ===================================================================
# Vision / TTS runtime helpers (fault-tolerant startup & control wiring)
# ===================================================================

_DEFAULT_VISION_PROMPT = "请查看当前屏幕并给出下一步建议。"


def _init_vision_runtime(*, on_log=None):
    """Best-effort vision + TTS runtime init; never crashes the dictation daemon."""
    try:
        from .vision_planner import build_vision_runtime

        return build_vision_runtime()
    except Exception as exc:  # noqa: BLE001
        if on_log is not None:
            on_log(f"vision_runtime_unavailable: {exc}")
        return None, None, None, None


def _speak_agent_task_reply(task: dict, tts_player) -> int | None:
    """Speak completed Agent task reply with mechanical local-endpoint enforcement."""
    if task.get("event_type") != "finished" or task.get("status") != "completed":
        return None
    from .agent_feedback import should_require_local_tts, speak_agent_text

    classification = task.get("classification")
    require_local = should_require_local_tts(
        str(classification) if classification is not None else "confidential"
    )
    return speak_agent_text(
        str(task.get("reply") or ""),
        tts_player,
        require_local=require_local,
    )


def _build_vision_control_handlers(
    *,
    get_agent_hub,
    vision_planner,
    emit,
    async_run: bool = True,
):
    """Build ``(on_vision_mentor, on_vision_act)`` callbacks for ``ControlServer``."""
    import threading

    def _run_mode(mode: str, prompt: str) -> bool:
        hub = get_agent_hub()
        if hub is None and vision_planner is None:
            emit({"event": "error", "error": f"vision_{mode}_unavailable"})
            return False
        effective_prompt = str(prompt or "").strip() or _DEFAULT_VISION_PROMPT

        def _worker() -> None:
            try:
                if hub is not None:
                    result = hub.run_vision(effective_prompt, mode=mode)
                else:
                    from .vision_planner import run_once_with_overlay_guard

                    result = run_once_with_overlay_guard(
                        vision_planner,
                        prompt=effective_prompt,
                        mode=mode,
                    )
                last = result[-1] if isinstance(result, list) and result else result
                emit(
                    {
                        "event": "vision_result",
                        "mode": mode,
                        "speech": getattr(last, "speech", ""),
                        "aborted": bool(getattr(last, "aborted", False)),
                        "abort_reason": str(getattr(last, "abort_reason", "")),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                emit({"event": "error", "error": f"vision_{mode}_failed: {exc}"})

        if async_run:
            threading.Thread(
                target=_worker,
                daemon=True,
                name=f"recordian-vision-{mode}",
            ).start()
        else:
            _worker()
        return True

    return (
        lambda prompt="": _run_mode("mentor", prompt),
        lambda prompt="": _run_mode("act", prompt),
    )


# ===================================================================
# main() — CLI entry point
# ===================================================================


def main() -> None:
    run_daemon()


def run_daemon(
    *,
    argv: list[str] | None = None,
    stop_event: Any = None,
    on_event: Any = None,
    install_signal_handlers: bool = True,
) -> None:
    import logging
    import sys
    import threading

    from recordian.error_tracker import get_error_tracker

    logger = logging.getLogger(__name__)
    is_main_thread = threading.current_thread() is threading.main_thread()

    from recordian.native_core import load_library

    load_library()

    try:
        from recordian.logging_config import setup_logging

        # 后端崩溃/线程异常也要落盘，否则只能靠用户复述报错
        setup_logging(console=False)
    except Exception:  # noqa: BLE001
        pass

    if is_main_thread and install_signal_handlers:

        def handle_exception(exc_type, exc_value, exc_traceback):
            """Global exception handler."""
            if issubclass(exc_type, KeyboardInterrupt):
                sys.__excepthook__(exc_type, exc_value, exc_traceback)
                return

            logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
            tracker = get_error_tracker()
            if tracker:
                tracker.capture_exception(exc_value)

        def handle_thread_exception(thread_args) -> None:
            """线程内异常也记进日志文件（默认只打到 stderr）。"""
            logger.error(
                "Uncaught thread exception in %s",
                getattr(thread_args.thread, "name", "unknown"),
                exc_info=(thread_args.exc_type, thread_args.exc_value, thread_args.exc_traceback),
            )
            try:
                threading.__excepthook__(thread_args)
            except Exception:  # noqa: BLE001
                pass

        sys.excepthook = handle_exception
        threading.excepthook = handle_thread_exception

    try:
        _main_impl(
            argv=argv,
            external_stop_event=stop_event,
            on_event_callback=on_event,
            install_signal_handlers=install_signal_handlers and is_main_thread,
        )
    except Exception as e:
        logger.error(f"Fatal error in main: {e}", exc_info=True)
        tracker = get_error_tracker()
        if tracker:
            tracker.capture_exception(e)
        raise


def _main_impl(
    *,
    argv: list[str] | None = None,
    external_stop_event: Any = None,
    on_event_callback: Any = None,
    install_signal_handlers: bool = True,
) -> None:
    """Main implementation."""
    import json
    import threading
    import time
    from pathlib import Path

    from recordian.linux_notify import Notification, resolve_notifier
    from recordian.voice_wake import (
        VoiceWakeService,
        make_wake_model_config,
        make_wake_runtime_config,
    )

    parser = build_parser()
    args = _parse_args_with_config(parser, argv=argv)
    if args.save_config:
        _save_runtime_config(args)

    import fcntl
    import os

    lock_path = Path(args.config_path).expanduser().resolve().parent / "hotkey-dictate.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        print(
            json.dumps(
                {
                    "event": "error",
                    "error": f"hotkey_dictate already running (lock={lock_path})",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        raise SystemExit(1) from None
    os.ftruncate(lock_fd, 0)
    os.write(lock_fd, str(os.getpid()).encode("ascii"))

    try:
        _run_daemon_loop(
            args=args,
            external_stop_event=external_stop_event,
            on_event_callback=on_event_callback,
            install_signal_handlers=install_signal_handlers,
            json=json,
            threading=threading,
            time=time,
            Path=Path,
            os=os,
            Notification=Notification,
            resolve_notifier=resolve_notifier,
            VoiceWakeService=VoiceWakeService,
            make_wake_model_config=make_wake_model_config,
            make_wake_runtime_config=make_wake_runtime_config,
        )
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _run_daemon_loop(
    *,
    args,
    external_stop_event: Any,
    on_event_callback: Any,
    install_signal_handlers: bool,
    json,
    threading,
    time,
    Path,
    os,
    Notification,
    resolve_notifier,
    VoiceWakeService,
    make_wake_model_config,
    make_wake_runtime_config,
) -> None:

    external_hotkeys = os.environ.get("RECORDIAN_HOTKEY_BACKEND") == "external"
    if not external_hotkeys:
        try:
            from pynput import keyboard
        except ModuleNotFoundError as exc:
            raise RuntimeError("pynput not installed. Run: pip install -e '.[hotkey]'") from exc

    def event_key_names(key: object) -> set[str]:
        if external_hotkeys:
            return _expand_key_name(str(key))
        return _key_to_names(key, keyboard)

    def _print_json(payload: dict[str, object]) -> None:
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    notifier = resolve_notifier(args.notify_backend)

    def _notify(payload: dict[str, object]) -> None:
        event = str(payload.get("event", ""))
        if event == "ready":
            notifier.notify(
                Notification(
                    title="Recordian 已就绪",
                    body=f"触发: {args.hotkey} 退出: {args.exit_hotkey or '禁用'}",
                    urgency="low",
                )
            )
            return
        if event == "recording_started":
            notifier.notify(Notification(title="Recordian", body="开始录音", urgency="low"))
            return
        if event == "busy":
            notifier.notify(Notification(title="Recordian", body="仍在处理上一条语音", urgency="low"))
            return
        if event == "error":
            detail = str(payload.get("error", "unknown_error"))
            notifier.notify(Notification(title="Recordian 错误", body=detail, urgency="critical"))
            return
        if event == "result":
            result = payload.get("result")
            text = ""
            if isinstance(result, dict):
                text = str(result.get("text", "")).strip()
            body = _truncate_text(text, max_len=40) if text else "识别为空"
            notifier.notify(Notification(title="Recordian 识别完成", body=body, urgency="normal"))
            return
        if event == "stopped":
            notifier.notify(Notification(title="Recordian 已退出", body="热键守护进程已停止", urgency="low"))

    desktop_status = {"value": "idle"}
    agent_hub = None
    agent_panel = None

    from .agent_feedback import stop_agent_speech

    emergency_stop_guard, annotation_overlay_state, tts_player, vision_planner = _init_vision_runtime(
        on_log=lambda msg: _print_json({"event": "log", "message": msg})
    )
    args._emergency_stop_guard = emergency_stop_guard
    args._annotation_overlay_state = annotation_overlay_state
    args._tts_player = tts_player
    args._vision_planner = vision_planner

    if annotation_overlay_state is not None:
        annotation_overlay_state.add_sync_callback(
            lambda: _print_json({"event": "vision_annotations", **annotation_overlay_state.export_snapshot()})
        )

    def _on_emergency_stop() -> None:
        if emergency_stop_guard is not None:
            emergency_stop_guard.trigger("control_socket")
        if annotation_overlay_state is not None:
            annotation_overlay_state.emergency_clear()
        stop_agent_speech(tts_player, reason="emergency_stop")

    def _emit(payload: dict[str, object], *, update_status: bool = True) -> None:
        if agent_hub is not None:
            agent_hub.observe(payload)
        if update_status:
            event_status = {
                "recording_started": "recording",
                "processing_started": "transcribing",
                "ready": "idle",
                "result": "idle",
                "error": "idle",
                "stopped": "stopped",
            }.get(str(payload.get("event", "")))
            if event_status is not None:
                desktop_status["value"] = event_status
        _print_json(payload)
        if callable(on_event_callback):
            try:
                on_event_callback(payload)
            except Exception:  # noqa: BLE001
                # UI callback failure must never break dictation flow.
                pass
        try:
            _notify(payload)
        except Exception:
            # Notification failure should not break dictation flow.
            pass

    def _emit_secondary_error(message: str) -> None:
        # Secondary start errors (e.g. pressing F10 Agent key or VoiceWake
        # while an ordinary PTT/Toggle capture is already active) must NOT
        # clobber desktop_status back to "idle" or strip active stop ownership.
        active = desktop_status["value"] in {"recording", "transcribing"}
        _emit({"event": "error", "error": message}, update_status=not active)

    agents_path = Path(args.config_path).expanduser().parent / "agents.json"
    if agents_path.exists() and args.trigger_mode in {"ptt", "toggle"}:
        try:
            from .agent_entry import AgentHub
            from .agent_feedback import notify_agent_task
            from .agent_panel import AgentPanel, open_panel

            def _agent_task_feedback(task: dict, name: str) -> None:
                visible = {
                    key: task.get(key, "") for key in ("id", "status", "reply", "error", "activity", "event_type")
                }
                _print_json({"event": "agent_task", "task": visible, "agent_name": name})
                _speak_agent_task_reply(task, tts_player)
                if notifier.backend_name != "none" and task["event_type"] in {"started", "finished"}:
                    notify_agent_task(task, name, open_panel)

            agent_hub = AgentHub(
                agents_path,
                agents_path.parent / "agent-tasks.json",
                settings_path=args.config_path,
                on_task_event=_agent_task_feedback,
                vision_planner=vision_planner,
                tts_player=tts_player,
            )
            agent_panel = AgentPanel(agent_hub)
            args._agent_hub = agent_hub
        except Exception as exc:
            if agent_hub is not None:
                agent_hub.close()
            agent_hub = None
            _emit({"event": "log", "message": f"agent_entry_unavailable: {exc}"})

    trigger_keys = parse_hotkey_spec(args.hotkey)
    stop_keys = parse_hotkey_spec(args.stop_hotkey) if getattr(args, "stop_hotkey", "").strip() else set()
    toggle_keys = parse_hotkey_spec(args.toggle_hotkey) if getattr(args, "toggle_hotkey", "").strip() else set()
    exit_keys = parse_hotkey_spec(args.exit_hotkey) if args.exit_hotkey.strip() else set()
    if not trigger_keys:
        raise RuntimeError("empty hotkey is not allowed")

    voice_wake_service: VoiceWakeService | None = None

    if args.trigger_mode in {"ptt", "toggle"}:
        # Shared with the on_state wrapper below. Duration limit and overlay
        # stop are asynchronous: local mirrors follow controller events.
        # processing_started is emitted before postprocess, while the dictation
        # lock is still held, so every such event clears these flags. The lock
        # — not a local counter — rejects a new start until processing ends.
        # awaiting_handoff covers only the gap from recording_duration_limit to
        # processing_started (or error). A held key stays latched and does not
        # restart when that handoff completes.
        trigger_pressed = {"active": False, "started": False}
        agent_pressed = {"active": False, "started": False}
        toggle_recording = {"active": False}
        recording = {"active": False}
        session = {"awaiting_handoff": False}

        def _clear_local_recording() -> None:
            toggle_recording["active"] = False
            recording["active"] = False
            trigger_pressed["started"] = False
            agent_pressed["started"] = False

        def _on_state(payload: dict[str, object]) -> None:
            event = str(payload.get("event", ""))
            if event == "recording_started":
                stop_agent_speech(tts_player, reason="recording_started")
            elif event == "recording_duration_limit":
                _clear_local_recording()
                session["awaiting_handoff"] = True
            elif event == "processing_started":
                _clear_local_recording()
                session["awaiting_handoff"] = False
            _emit(payload)

        def _on_error(payload: dict[str, object]) -> None:
            # Stop can fail after recording_duration_limit and before
            # processing_started. The controller releases its lock on that path.
            _clear_local_recording()
            session["awaiting_handoff"] = False
            _emit(payload)

        start_recording, stop_recording, exit_daemon, stop_event = build_ptt_hotkey_handlers(
            args=args,
            on_result=_emit,
            on_error=_on_error,
            on_busy=_emit,
            on_state=_on_state,
        )

        def _request_stop_recording() -> None:
            threading.Thread(target=stop_recording, daemon=True, name="recordian-stop-recording").start()

        if agent_panel is not None:

            def _panel_record():
                if desktop_status["value"] == "recording":
                    _request_stop_recording()
                elif desktop_status["value"] == "idle":
                    if not start_recording("agent_panel"):
                        raise RuntimeError("请稍后再开始录音")
                else:
                    raise RuntimeError("请等待当前录音处理完成")

            agent_panel.record = _panel_record

        def _start_if_ready() -> bool:
            if session["awaiting_handoff"]:
                return False
            return bool(start_recording())

        def _agent_press() -> bool:
            # F10 is its own capture source. Never fall back to ordinary
            # dictation when Agent is disabled or unavailable.
            if agent_pressed["active"]:
                return True
            stop_agent_speech(tts_player, reason="agent_hotkey")
            agent_pressed["active"] = True
            agent_pressed["started"] = False
            if agent_hub is None or session["awaiting_handoff"]:
                _emit_secondary_error("Agent 语音入口暂不可用")
                return False
            try:
                agent_pressed["started"] = bool(start_recording("agent_hotkey"))
            except Exception as exc:  # noqa: BLE001
                _emit_secondary_error(f"Agent 录音启动失败: {exc}")
            return agent_pressed["started"]

        def _agent_release() -> None:
            if not agent_pressed["active"]:
                return
            agent_pressed["active"] = False
            started = agent_pressed["started"]
            agent_pressed["started"] = False
            if started:
                _request_stop_recording()

        def _on_overlay_stop_signal(signum: int, frame: object) -> None:
            # overlay 点击停止：走与松开热键相同的停止流程
            _request_stop_recording()

        import signal as _signal

        if install_signal_handlers:
            _signal.signal(_signal.SIGUSR1, _on_overlay_stop_signal)
            if agent_hub is not None:

                def _on_agent_shutdown(signum, frame):
                    # Let the controller drain its own recording before closing
                    # the hub, which cancels only subprocesses it launched.
                    threading.Thread(target=exit_daemon, daemon=True).start()

                _signal.signal(_signal.SIGTERM, _on_agent_shutdown)

        if bool(getattr(args, "enable_voice_wake", False)):
            runtime_cfg = make_wake_runtime_config(args)
            model_cfg = make_wake_model_config(args)

            def _on_wake(keyword: str) -> None:
                try:
                    stop_agent_speech(tts_player, reason="voice_wake")
                    if agent_hub is not None and not agent_hub.allows_voice_wake():
                        return
                    start_recording("voice_wake")
                except Exception as exc:  # noqa: BLE001
                    _emit_secondary_error(f"voice_wake_start_failed: {exc}")

            voice_wake_service = VoiceWakeService(
                model=model_cfg,
                runtime=runtime_cfg,
                on_wake=_on_wake,
                on_event=_emit,
                cache_dir=Path.home() / ".cache" / "recordian" / "wake",
                can_listen=lambda: desktop_status["value"] == "idle" and not stop_event.is_set(),
            )
            voice_wake_service.start()

        pressed: set[str] = set()
        # Same parsed combo is one toggle. A different stop combo stays stop-only.
        stop_is_dedicated = bool(stop_keys) and stop_keys != trigger_keys

        if args.trigger_mode == "ptt":
            toggle_pressed = {"active": False}
            stop_pressed = {"active": False}

            def _on_press(key: object):
                key_names = event_key_names(key)
                if not key_names:
                    return True
                pressed.update(key_names)
                if exit_keys and exit_keys.issubset(pressed):
                    exit_daemon()
                    return False

                # Toggle stop key — only intercept when toggle is active
                if (
                    stop_keys
                    and stop_keys.issubset(pressed)
                    and not stop_pressed["active"]
                    and toggle_recording["active"]
                ):
                    stop_pressed["active"] = True
                    toggle_recording["active"] = False
                    _request_stop_recording()
                    return True

                # Toggle key (开关): one edge starts, the next edge stops.
                # Latch toggle_pressed so a held key / auto-repeat is a single edge.
                if toggle_keys and toggle_keys.issubset(pressed) and not toggle_pressed["active"]:
                    toggle_pressed["active"] = True
                    if toggle_recording["active"]:
                        toggle_recording["active"] = False
                        _request_stop_recording()
                    else:
                        try:
                            toggle_recording["active"] = _start_if_ready()
                        except Exception as exc:  # noqa: BLE001
                            toggle_recording["active"] = False
                            _emit_secondary_error(f"{type(exc).__name__}: {exc}")
                    return True

                # PTT: only when toggle is not active. Latch even during the
                # duration handoff so the held key cannot restart.
                if trigger_keys.issubset(pressed) and not trigger_pressed["active"] and not toggle_recording["active"]:
                    trigger_pressed["active"] = True
                    trigger_pressed["started"] = False
                    if not session["awaiting_handoff"]:
                        try:
                            trigger_pressed["started"] = bool(start_recording())
                        except Exception as exc:  # noqa: BLE001
                            _emit_secondary_error(f"{type(exc).__name__}: {exc}")
                return True

            def _on_release(key: object):
                key_names = event_key_names(key)
                if not key_names:
                    return True
                pressed.difference_update(key_names)
                if toggle_pressed["active"] and not (toggle_keys and toggle_keys.issubset(pressed)):
                    toggle_pressed["active"] = False
                if stop_pressed["active"] and not (stop_keys and stop_keys.issubset(pressed)):
                    stop_pressed["active"] = False
                # PTT release: stop only if PTT was active (not toggle)
                if trigger_pressed["active"] and not trigger_keys.issubset(pressed):
                    trigger_pressed["active"] = False
                    started = trigger_pressed["started"]
                    trigger_pressed["started"] = False
                    if started and not toggle_recording["active"]:
                        _request_stop_recording()
                if stop_event.is_set():
                    return False
                return True
        else:
            # toggle: start and stop can be different keys
            stop_trigger_pressed = {"active": False}

            def _on_press(key: object):
                key_names = event_key_names(key)
                if not key_names:
                    return True
                pressed.update(key_names)
                if exit_keys and exit_keys.issubset(pressed):
                    exit_daemon()
                    return False
                # Dedicated stop key. The same combo as the trigger is a toggle, not stop-only.
                if stop_is_dedicated and stop_keys.issubset(pressed) and not stop_trigger_pressed["active"]:
                    stop_trigger_pressed["active"] = True
                    if recording["active"]:
                        recording["active"] = False
                        _request_stop_recording()
                    return True
                # Start key. Latch trigger_pressed for the whole hold, including
                # the short duration-limit handoff, so the held key cannot restart.
                if trigger_keys.issubset(pressed) and not trigger_pressed["active"]:
                    trigger_pressed["active"] = True
                    if not recording["active"]:
                        try:
                            recording["active"] = _start_if_ready()
                        except Exception as exc:  # noqa: BLE001
                            recording["active"] = False
                            _emit_secondary_error(f"{type(exc).__name__}: {exc}")
                    elif not stop_is_dedicated:
                        recording["active"] = False
                        _request_stop_recording()
                return True

            def _on_release(key: object):
                key_names = event_key_names(key)
                if not key_names:
                    return True
                pressed.difference_update(key_names)
                if trigger_pressed["active"] and not trigger_keys.issubset(pressed):
                    trigger_pressed["active"] = False
                if stop_trigger_pressed["active"] and not (stop_keys and stop_keys.issubset(pressed)):
                    stop_trigger_pressed["active"] = False
                if stop_event.is_set():
                    return False
                return True
    else:
        run_once, exit_daemon, stop_event = build_hotkey_handlers(
            args=args,
            on_result=_emit,
            on_error=_emit,
            on_busy=_emit,
        )
        if bool(getattr(args, "enable_voice_wake", False)):
            _emit({"event": "log", "message": "trigger_mode=oneshot 时不支持语音唤醒，已忽略"})
        trigger_pressed = {"active": False}

        pressed: set[str] = set()  # type: ignore[no-redef]

        def _on_press(key: object):
            key_names = event_key_names(key)
            if not key_names:
                return True
            pressed.update(key_names)
            if exit_keys and exit_keys.issubset(pressed):
                exit_daemon()
                return False
            if trigger_keys.issubset(pressed) and not trigger_pressed["active"]:
                trigger_pressed["active"] = True
                run_once()
            return True

        def _on_release(key: object):
            key_names = event_key_names(key)
            if not key_names:
                return True
            pressed.difference_update(key_names)
            if trigger_pressed["active"] and not trigger_keys.issubset(pressed):
                trigger_pressed["active"] = False
            if stop_event.is_set():
                return False
            return True

    _emit(
        {
            "event": "ready",
            "hotkey": args.hotkey,
            "exit_hotkey": args.exit_hotkey,
            "cooldown_ms": args.cooldown_ms,
            "trigger_mode": args.trigger_mode,
            "config_path": args.config_path,
            "notify_backend": notifier.backend_name,
            "voice_wake_enabled": bool(getattr(args, "enable_voice_wake", False)),
        }
    )

    def _should_stop() -> bool:
        return bool(stop_event.is_set() or (external_stop_event is not None and external_stop_event.is_set()))

    if external_hotkeys:
        from recordian.desktop_control import ControlServer

        _on_vision_mentor, _on_vision_act = _build_vision_control_handlers(
            get_agent_hub=lambda: agent_hub,
            vision_planner=vision_planner,
            emit=lambda payload: _emit(payload, update_status=False),
        )

        with ControlServer(
            _on_press,
            _on_release,
            trigger_keys,
            toggle_keys,
            exit_daemon,
            get_status=lambda: desktop_status["value"],
            on_agent_press=_agent_press if args.trigger_mode in {"ptt", "toggle"} else None,
            on_agent_release=_agent_release if args.trigger_mode in {"ptt", "toggle"} else None,
            on_emergency_stop=_on_emergency_stop,
            on_vision_mentor=_on_vision_mentor,
            on_vision_act=_on_vision_act,
        ) as control:
            while not _should_stop():
                control.poll()
    else:
        with keyboard.Listener(on_press=_on_press, on_release=_on_release) as listener:
            while not _should_stop():
                time.sleep(0.1)
            listener.stop()

    # Drain in-flight recording/postprocessing when stopped externally (e.g. app quit/reload).
    if not stop_event.is_set():
        exit_daemon()

    if voice_wake_service is not None:
        voice_wake_service.stop()
    if annotation_overlay_state is not None:
        annotation_overlay_state.emergency_clear()
    if tts_player is not None:
        tts_player.close()
    if agent_panel is not None:
        agent_panel.close()
    if agent_hub is not None:
        agent_hub.close()

    _emit({"event": "stopped"})


def _truncate_text(text: str, *, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _merge_stream_text(prev: str, current: str) -> str:
    """合并流式 ASR 文本：若 current 以 prev 开头则直接返回 current，否则拼接。"""
    if not prev:
        return current
    if current.startswith(prev):
        return current
    if prev.endswith(current):
        return prev
    return prev + current


if __name__ == "__main__":
    main()
