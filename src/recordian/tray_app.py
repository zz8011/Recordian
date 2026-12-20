from __future__ import annotations

import argparse
import logging
import queue
import sys
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from recordian.agent_response_overlay import (
    AgentResponseOverlay,
    ClickThroughAnnotationOverlay,
    active_monitor_geometry,
)
from recordian.audio_feedback import play_sound
from recordian.backend_manager import BackendManager
from recordian.config import ConfigManager
from recordian.protocol_constants import INCOMPLETE_UI_OUTCOMES
from recordian.runtime_config import normalize_runtime_config
from recordian.setting_effects import effect_label, effect_status_message
from recordian.tray_context_editor import open_context_editor
from recordian.tray_diagnostics import (
    collect_runtime_diagnostics,
    format_diagnostic_report,
)
from recordian.tray_menu import (
    build_appindicator_menu,
    collect_recent_runtime_rows,
    get_logo_path,
    update_tray_menu,
)
from recordian.tray_settings import load_hotkey_default_config
from recordian.tray_speaker_wizard import open_speaker_enrollment_wizard
from recordian.tray_utils import (
    next_event_poll_delay_ms,
    overlay_hide_delay_seconds,
    save_config_changes,
    truncate,
)
from recordian.waveform_renderer import WaveformRenderer

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "~/.config/recordian/hotkey.json"
DEFAULT_AUTO_LEXICON_DB_PATH = "~/.config/recordian/auto_lexicon.db"

#: 所有托盘运行期日志都带这个前缀，方便 `journalctl | grep` 定位。
LOG_PREFIX = "[recordian-tray]"

#: 后端非预期退出后的自动重启退避（秒）；用尽后放弃并提示用户手动启动。
AUTO_RESTART_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0, 15.0)

HOTKEY_CAPTURE_FIELDS = {"hotkey", "stop_hotkey", "toggle_hotkey"}


def acquire_single_instance_lock(config_path: str | Path, *, lock_name: str = "tray.lock") -> int | None:
    """用 flock 保证只有一个托盘实例，返回需要长期持有的 fd。

    两个托盘同时运行会互相调用 `_cleanup_orphan_recordian_recorders()`，把对方的
    后端进程杀掉（表现为「后端总是停止」），所以这里直接拒绝第二个实例。

    锁文件创建不出来（权限/磁盘）时返回 ``None`` 并且**不阻塞启动**——没有单实例
    保护总好过整个语音输入起不来；真正被别的实例占用时才抛 ``RuntimeError``。
    """
    import fcntl
    import os

    lock_path = Path(config_path).expanduser().resolve().parent / lock_name
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        logger.warning("无法创建托盘单实例锁 %s: %s（继续启动，但无单实例保护）", lock_path, exc)
        return None

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(lock_fd)
        raise RuntimeError(f"Recordian 托盘已在运行，无需重复启动（lock={lock_path}）") from exc
    except OSError as exc:  # 文件系统不支持 flock 等
        os.close(lock_fd)
        logger.warning("托盘单实例锁不可用（%s: %s），继续启动", type(exc).__name__, exc)
        return None

    try:
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, str(os.getpid()).encode("ascii"))
    except OSError:
        pass
    return lock_fd


def notify_desktop(title: str, body: str, *, urgency: str = "normal", backend: str = "auto") -> None:
    """尽力发送桌面通知；任何失败都不影响主流程。"""
    try:
        from .linux_notify import Notification, resolve_notifier

        resolve_notifier(backend).notify(Notification(title=title, body=body, urgency=urgency))
    except Exception:  # noqa: BLE001
        pass


def confirm_text_in_lexicon(db_path: Path, text: str) -> int:
    """Record ``text`` as user-confirmed in the auto lexicon at ``db_path``.

    Opens a short-lived handle (the dictation backend keeps its own;
    SQLite WAL allows both) and closes it before returning. Returns the
    number of terms recorded. Raises on storage failure; callers treat
    confirmation as best-effort.
    """
    from recordian.auto_lexicon import AutoLexicon

    lexicon = AutoLexicon(db_path=db_path)
    try:
        return lexicon.observe_accepted(text, source="user_confirmed")
    finally:
        lexicon.close()


def mark_last_text_gold(capture_dir: Path, text: str) -> str:
    """Gold-mark the newest eval-capture row whose final text is ``text``.

    Thin wrapper over :func:`recordian.eval_capture.mark_eval_sample_gold`
    (same short-lived, no-shared-state pattern as ``confirm_text_in_lexicon``):
    the user's confirm vouch promotes the matching captured sample to a gold
    reference for the A/B eval set. Returns the marking outcome
    (``"marked"`` / ``"already_gold"`` / ``"no_match"``); raises on storage
    failure — callers treat gold marking as best-effort.
    """
    from recordian.eval_capture import mark_eval_sample_gold

    return mark_eval_sample_gold(output_dir=capture_dir, final_text=text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Recordian tray GUI with waveform overlay.")
    parser.add_argument("--config-path", default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--no-auto-start", action="store_true")
    parser.add_argument("--notify-backend", choices=["none", "auto", "notify-send", "osascript", "stdout"], default="auto")
    return parser


@dataclass(slots=True)
class RecentRunObservation:
    text: str = ""
    detected_language: str = ""
    asr_provider: str = ""
    asr_path: str = ""
    asr_capabilities: str = ""
    record_ms: float = 0.0
    transcribe_ms: float = 0.0
    refine_ms: float = 0.0

    @property
    def total_ms(self) -> float:
        return self.record_ms + self.transcribe_ms + self.refine_ms


@dataclass(slots=True)
class UiState:
    status: str = "idle"
    detail: str = "Idle"
    backend_running: bool = False
    last_run: RecentRunObservation = field(default_factory=RecentRunObservation)
    last_run_timestamp: float = 0.0


class TrayApp:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.config_path = Path(args.config_path).expanduser()
        self.state = UiState()
        self.events: queue.Queue[dict[str, object]] = queue.Queue()
        self._warmup_done = False
        self._off_sound_after_id: str | None = None
        self._off_cue_armed = False

        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("Recordian Tray")

        self.overlay = WaveformRenderer(self.root)
        self.agent_overlay: AgentResponseOverlay | None = None
        self.annotation_overlay: ClickThroughAnnotationOverlay | None = None
        self.indicator = None

        self.backend = BackendManager(
            self.config_path,
            self.events,
            on_state_change=self._on_backend_state_change,
            on_menu_update=self._update_tray_menu,
        )
        # 录音中点击 overlay -> 请求后端停止录音
        self.overlay.set_on_recording_click(self._on_overlay_recording_click)
        self._gtk_settings_window: Any = None
        self._gtk_speaker_window: Any = None
        self._diagnostics_window: tk.Toplevel | None = None
        self._diagnostics_text: tk.Text | None = None
        self._diagnostics_status_var: tk.StringVar | None = None
        self._diagnostics_refresh_button: tk.Button | None = None
        self._diagnostics_report = ""
        self._appindicator_preset_submenu: Any = None
        self._appindicator_preset_items: dict[str, Any] = {}
        self._appindicator_preset_names: list[str] = []
        self._preset_menu_last_sync_ts = 0.0
        self._config_cache: dict[str, Any] | None = None
        self._config_cache_mtime: float = 0.0
        self._toggle_lock = threading.Lock()
        # 后端自动重启状态
        self._quitting = False
        self._auto_restart_attempts = 0
        self._auto_restart_after_id: str | None = None

    def _get_cached_config(self) -> dict[str, Any]:
        try:
            mtime = self.config_path.stat().st_mtime
        except Exception:
            mtime = 0.0
        if self._config_cache is not None and mtime == self._config_cache_mtime:
            return self._config_cache
        self._config_cache = ConfigManager.load(self.config_path)
        self._config_cache_mtime = mtime
        return self._config_cache

    def _invalidate_config_cache(self) -> None:
        self._config_cache = None
        self._config_cache_mtime = 0.0
        self._preset_menu_last_sync_ts = 0.0

    def _on_backend_state_change(self, running: bool, status: str, detail: str) -> None:
        """线程安全的状态更新回调"""

        def _update():
            self.state.backend_running = running
            self.state.status = status
            self.state.detail = detail

        self.root.after(0, _update)

    def _on_overlay_recording_click(self) -> None:
        """录音中点击 overlay：请求后端停止录音（从 pyglet 线程调用）。"""
        try:
            if self.backend.request_stop_recording():
                self.events.put({"event": "log", "message": "overlay_stop_requested"})
        except Exception:
            pass

    def run(self) -> None:
        self._start_tray()
        if not self.args.no_auto_start:
            self.backend.start()
        self.root.after(next_event_poll_delay_ms(handled_events=0), self._poll_events)
        self.root.mainloop()

    def _poll_events(self) -> None:
        handled_events = 0
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            handled_events += 1
            self._handle_event(event)
        self.root.after(next_event_poll_delay_ms(handled_events=handled_events), self._poll_events)

    def _handle_event(self, event: dict[str, object]) -> None:
        et = str(event.get("event", ""))
        if et == "agent_task":
            self._show_agent_task(event)
            return
        if et == "vision_annotations":
            self._show_vision_annotations(event)
            return
        if et == "ready":
            self.state.backend_running = True
            self.state.status = "idle"
            self.state.detail = "Ready"
            # 后端已经就绪：清空自动重启计数与待执行的定时器
            self._cancel_backend_restart()
            self._auto_restart_attempts = 0
            self._log_runtime(
                f"backend_ready hotkey={event.get('hotkey', '')} "
                f"mode={event.get('trigger_mode', '')} notify={event.get('notify_backend', '')}"
            )
            if self._warmup_done:
                self.overlay.set_state("idle", "Ready")
        elif et == "model_warmup":
            status = str(event.get("status", ""))
            if status == "starting":
                self.state.backend_running = True
                self.state.status = "warming"
                self.state.detail = "Model warmup..."
            elif status == "ready":
                self._warmup_done = True
                latency_ms = cast(float, event.get("latency_ms", 0.0) or 0.0)
                self.state.status = "idle"
                self.state.detail = f"Warmup ready ({latency_ms:.0f}ms)"
        elif et == "recording_started":
            self._off_cue_armed = True
            self._cancel_off_cue_timer()
            self.state.status = "recording"
            self.state.detail = "Recording..."
            self.overlay.set_state("recording", "Listening...")
            self.root.after(0, lambda: self._play_global_cue("on"))
        elif et == "voice_wake_triggered":
            keyword = str(event.get("keyword", "")).strip()
            self.state.detail = f"已唤醒: {keyword}" if keyword else "已语音唤醒"
        elif et == "stream_partial":
            text = str(event.get("text", "")).strip()
            if text:
                self.state.last_run.text = text
                if self.state.status == "recording":
                    self.state.detail = truncate(text, 48)
                    self.overlay.set_state("recording", text)
                elif self.state.status == "processing":
                    self.state.detail = truncate(text, 48)
                    self.overlay.set_state("processing", text)
        elif et == "realtime_asr_partial":
            text = str(event.get("text", "")).strip()
            if text:
                self.state.last_run.text = text
                self.state.detail = truncate(text, 48)
                if self.state.status == "recording":
                    self.overlay.set_state("recording", text)
                elif self.state.status == "processing":
                    self.overlay.set_state("processing", text)
        elif et == "refine_stream_chunk":
            text = str(event.get("accumulated", "")).strip()
            if text:
                self.state.last_run.text = text
                if self.state.status == "processing":
                    self.state.detail = truncate(text, 48)
                    self.overlay.set_state("processing", text)
        elif et == "audio_level":
            self.overlay.set_level(cast(float, event.get("level", 0.0) or 0.0))
        elif et == "processing_started":
            self.state.status = "processing"
            self.state.detail = "Processing..."
            detail = "Recognizing..."
            self.overlay.set_state("processing", detail)
            self._schedule_off_cue_from_overlay("processing", detail)
        elif et == "recording_duration_limit":
            # Protective segment limit (duration_guard.py): this segment is
            # being finalized through the normal stop/EOS path; the mic does
            # NOT restart by itself — the next segment needs a fresh key press.
            raw_limit = event.get("limit_s", 0.0) or 0.0
            limit_s = float(raw_limit) if isinstance(raw_limit, (int, float)) else 0.0
            self.state.detail = f"已达 {limit_s:.0f} 秒分段上限，正在收尾"
            self.overlay.set_state("processing", "Segment limit reached — finalizing...")
            self._notify_backend(
                "Recordian 分段录音",
                f"本次录音达到 {limit_s:.0f} 秒保护上限，正在识别收尾；请再次按下快捷键开始下一段。",
            )
            self._log_runtime(f"recording_duration_limit limit_s={limit_s:.1f}")
        elif et == "result":
            result = event.get("result")
            observation, commit_info = self._extract_recent_run_observation(result)
            self.state.last_run = observation
            self.state.last_run_timestamp = time.time()
            self.state.status = "idle"
            commit_backend = str(commit_info.get("backend", ""))
            commit_detail = str(commit_info.get("detail", ""))
            committed = bool(commit_info.get("committed", False))
            log_suffix = self._format_recent_run_log_suffix(observation)
            if observation.text:
                print(
                    (
                        f"result text={observation.text} committed={committed} backend={commit_backend} "
                        f"detail={commit_detail}{log_suffix}"
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    (
                        f"result text=<empty> committed={committed} backend={commit_backend} "
                        f"detail={commit_detail}{log_suffix}"
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            if bool(commit_info.get("incomplete", False)):
                # A confirmed prefix does not make an uncertain tail a
                # successful turn. Preserve last_run for manual copy, but
                # never recommend replaying text that may already be written.
                self.state.status = "error"
                # Auto-copy ONLY the text that provably never reached the
                # field: the uncommitted recovery tail, or — when nothing
                # was committed at all — the whole preserved text. The
                # committed prefix is never part of the auto-copy, so
                # pasting it cannot duplicate what is already written.
                recovery_text = str(commit_info.get("recovery_text", "") or "").strip()
                if not recovery_text and not committed:
                    recovery_text = observation.text
                if recovery_text and self._copy_text_to_clipboard(recovery_text):
                    self.state.detail = "听写中断，未上屏文字已自动复制，可直接粘贴"
                    detail = "Dictation incomplete — uncommitted text auto-copied, paste directly"
                    self.overlay.set_state("error", detail)
                    self._schedule_off_cue_from_overlay("error", detail)
                    self._notify_backend(
                        "Recordian 听写未完成",
                        (
                            "已写入输入框的前缀请勿重复粘贴；未上屏的保留文字已自动复制到剪贴板，可直接粘贴。"
                            if committed
                            else "保留文字已自动复制到剪贴板，可直接粘贴。"
                        ),
                    )
                else:
                    self.state.detail = "听写中断，请核对输入框后恢复保留文字"
                    detail = "Dictation incomplete — check field before copying"
                    self.overlay.set_state("error", detail)
                    self._schedule_off_cue_from_overlay("error", detail)
                    self._notify_backend(
                        "Recordian 听写未完成",
                        "请先核对输入框；部分文字可能已经写入。保留文字可从最近结果复制，避免重复粘贴已写入内容。",
                    )
            elif observation.text:
                if committed:
                    self.state.detail = truncate(observation.text, 42)
                else:
                    detail = str(commit_info.get("detail", "not_committed"))
                    self.state.detail = truncate(f"已识别(未上屏): {observation.text}", 42)
                    self.events.put({"event": "log", "message": f"commit_failed: {detail}"})
                detail = truncate(observation.text, 48)
                self.overlay.set_state("idle", detail)
                self._schedule_off_cue_from_overlay("idle", detail)
            else:
                # Empty text is only "no speech" when nothing failed. A
                # suppressed/uncertain/stale outcome (e.g. server busy 4429,
                # session budget exceeded) means the turn was LOST — show a
                # short actionable failure instead of a misleading
                # "No speech detected". Never includes transcript/credentials;
                # fallback suppression protections are unchanged.
                outcome = str(commit_info.get("outcome", ""))
                turn_lost = (
                    outcome in INCOMPLETE_UI_OUTCOMES
                    or "suppressed" in observation.asr_path
                    or "suppressed" in commit_detail
                )
                if turn_lost:
                    self.state.status = "error"
                    self.state.detail = "本次听写未完成，请稍后重新说话"
                    detail = "Dictation incomplete — please speak again"
                    self.overlay.set_state("error", detail)
                    self._schedule_off_cue_from_overlay("error", detail)
                    self._notify_backend("Recordian 听写未完成", "本次听写未完成，请稍后重新说话。")
                    self._log_runtime(
                        f"result_incomplete path={observation.asr_path} outcome={outcome} committed={committed}"
                    )
                else:
                    self.state.detail = "识别为空"
                    detail = "No speech detected"
                    self.overlay.set_state("idle", detail)
                    self._schedule_off_cue_from_overlay("idle", detail)
        elif et == "busy":
            # 录音期间 controller 的 lock 也被持有：此时再按热键同样会发 busy，
            # 不能把正在进行的录音降级成 busy（会隐藏 overlay、停掉 stream_partial 刷新）。
            if self.state.status != "recording":
                self.state.status = "busy"
                self.state.detail = "Busy"
                self.overlay.set_state("processing", "Still processing previous input")
            self._log_runtime(f"busy: {event.get('reason', 'dictation_in_progress')}")
        elif et == "error":
            self.state.status = "error"
            self.state.detail = str(event.get("error", "error"))
            detail = truncate(self.state.detail, 72)
            self.overlay.set_state("error", detail)
            self._schedule_off_cue_from_overlay("error", detail)
            self._log_runtime(f"error: {self.state.detail}")
        elif et in {"stopped", "backend_exited"}:
            intentional = bool(event.get("intentional", False))
            code = event.get("code")
            alive = self._backend_alive()
            if et == "backend_exited":
                self._log_runtime(f"backend_exited code={code} intentional={intentional} superseded={alive}")
            else:
                # 这个事件只由 BackendManager.stop() 发出，即用户/托盘主动停止
                self._log_runtime("backend_stopped (explicit)")
            if alive:
                # Superseded stop/exit event from an older backend generation
                # drained AFTER restart() already spawned the replacement proc.
                # Keep the new backend's status (starting/warming/idle/recording)
                # and overlay intact instead of falsely overwriting with Ready/Stopped.
                self.state.backend_running = True
                self._update_tray_menu()
                return
            self.state.backend_running = False
            self.state.status = "stopped"
            self.state.detail = "Stopped"
            detail = "Stopped"
            self.overlay.set_state("idle", detail)
            self._schedule_off_cue_from_overlay("idle", detail)
            agent_overlay = getattr(self, "agent_overlay", None)
            if agent_overlay is not None and agent_overlay.current_status == "running":
                agent_overlay.show_task(
                    {
                        "id": agent_overlay.task_id,
                        "status": "interrupted",
                        "error": "Recordian 后端已停止，任务结果不确定；不会自动重发。",
                    },
                    "Agent",
                )
            if et == "backend_exited" and not intentional:
                self._schedule_backend_restart(f"exit_code={code}")
        elif et == "log":
            msg = str(event.get("message", "")).strip()
            if msg:
                self.state.detail = truncate(msg, 48)
                self._log_runtime(f"log: {msg}")
        self._update_tray_menu()

    def _show_agent_task(self, event: dict[str, object]) -> None:
        task = event.get("task")
        if not isinstance(task, dict):
            return
        name = str(event.get("agent_name") or "Agent")
        try:
            if self.agent_overlay is None:
                self.agent_overlay = AgentResponseOverlay(self.root)
            self.agent_overlay.show_task(task, name)
        except Exception as exc:
            self._log_runtime(f"agent_overlay_unavailable: {exc}")
            if task.get("event_type") == "finished":
                from recordian.agent_feedback import feedback_message

                title, body, urgency = feedback_message(task, name)
                notify_desktop(title, body, urgency=urgency)

    def _show_vision_annotations(self, event: dict[str, object]) -> None:
        """Render or clear click-through visual annotations strictly on the Tk main thread."""
        visible = bool(event.get("visible", False))
        raw_items = event.get("items")
        if not visible or not isinstance(raw_items, list) or not raw_items:
            if self.annotation_overlay is not None:
                self.annotation_overlay.clear(reason=str(event.get("reason") or "backend_sync"))
            return
        try:
            from recordian.deskflow_active_screen import CoordinateMapper, MonitorGeometry
            from recordian.vision_planner import parse_annotations

            items = parse_annotations(raw_items)
            if not items:
                if self.annotation_overlay is not None:
                    self.annotation_overlay.clear(reason="empty_annotations")
                return
            if self.annotation_overlay is None:
                self.annotation_overlay = ClickThroughAnnotationOverlay(self.root)
            monitor_name = str(event.get("monitor_name") or "").strip()
            monitor: MonitorGeometry | None = None
            try:
                from recordian.deskflow_active_screen import parse_monitors, resolve_active_monitor
                from recordian.wayland_desktop import desktop_query

                monitors = parse_monitors(desktop_query("monitors"))
                if monitors:
                    monitor = resolve_active_monitor(
                        monitors,
                        locked_output=monitor_name or None,
                    )
            except Exception:  # noqa: BLE001
                monitor = None
            if monitor is None:
                geom = active_monitor_geometry()
                if geom is not None:
                    mx, my, mw, mh, scale = geom
                    monitor = MonitorGeometry(
                        id=0,
                        name=monitor_name or "default",
                        x=mx,
                        y=my,
                        width=max(1, round(mw * scale)),
                        height=max(1, round(mh * scale)),
                        scale=scale,
                    )
                else:
                    monitor = MonitorGeometry(
                        id=0,
                        name=monitor_name or "default",
                        x=0,
                        y=0,
                        width=max(1, int(self.root.winfo_screenwidth())),
                        height=max(1, int(self.root.winfo_screenheight())),
                        scale=1.0,
                    )
            self.annotation_overlay.show(items, CoordinateMapper(monitor))
        except Exception as exc:  # noqa: BLE001
            self._log_runtime(f"annotation_overlay_unavailable: {exc}")

    @staticmethod
    def _extract_recent_run_observation(result: object) -> tuple[RecentRunObservation, dict[str, object]]:
        observation = RecentRunObservation()
        commit_info: dict[str, object] = {}
        if not isinstance(result, dict):
            return observation, commit_info

        observation.text = str(result.get("text", "")).strip()
        observation.detected_language = str(result.get("detected_language", "")).strip()
        observation.asr_provider = str(result.get("asr_provider", "")).strip()
        observation.asr_path = str(result.get("asr_path", "")).strip()
        observation.asr_capabilities = str(result.get("asr_capabilities", "")).strip()
        raw_commit = result.get("commit")
        if isinstance(raw_commit, dict):
            commit_info = raw_commit
        observation.record_ms = float(result.get("record_latency_ms", 0.0) or 0.0)
        observation.transcribe_ms = float(result.get("transcribe_latency_ms", 0.0) or 0.0)
        observation.refine_ms = float(result.get("refine_latency_ms", 0.0) or 0.0)
        return observation, commit_info

    @staticmethod
    def _format_recent_run_log_suffix(observation: RecentRunObservation) -> str:
        suffix = ""
        if observation.detected_language:
            suffix += f" lang={observation.detected_language}"
        if observation.asr_provider:
            suffix += f" provider={observation.asr_provider}"
        if observation.asr_path:
            suffix += f" path={observation.asr_path}"
        return suffix

    # -- 运行期可观测性与后端自愈 ------------------------------------------

    def _log_runtime(self, message: str) -> None:
        """把托盘侧的关键状态写到 stderr（journald）与日志文件，便于事后定位。"""
        text = str(message).replace("\n", " ").strip()
        if not text:
            return
        print(f"{LOG_PREFIX} {text}", file=sys.stderr, flush=True)
        logger.info("%s", text)

    def _notify_backend(self, title: str, body: str, *, urgency: str = "normal") -> None:
        notify_desktop(
            title,
            body,
            urgency=urgency,
            backend=str(getattr(self.args, "notify_backend", "auto") or "auto"),
        )

    def _backend_alive(self) -> bool:
        proc = getattr(self.backend, "proc", None)
        if proc is None:
            return False
        try:
            return proc.poll() is None
        except Exception:  # noqa: BLE001
            return False

    def _cancel_backend_restart(self) -> None:
        after_id = getattr(self, "_auto_restart_after_id", None)
        if after_id is None:
            return
        self._auto_restart_after_id = None
        try:
            self.root.after_cancel(after_id)
        except Exception:  # noqa: BLE001
            pass

    def _schedule_backend_restart(self, reason: str) -> None:
        """后端非预期退出后自动拉起；退避用尽则提示用户手动启动。"""
        if getattr(self, "_quitting", False):
            return
        attempt = int(getattr(self, "_auto_restart_attempts", 0)) + 1
        if attempt > len(AUTO_RESTART_DELAYS_S):
            self._log_runtime(f"backend 反复退出，已放弃自动重启（{len(AUTO_RESTART_DELAYS_S)} 次）: {reason}")
            self._notify_backend(
                "Recordian 后端已停止",
                "自动重启失败，请在托盘菜单点击「启动后端」",
                urgency="critical",
            )
            return
        self._auto_restart_attempts = attempt
        delay_s = AUTO_RESTART_DELAYS_S[min(attempt - 1, len(AUTO_RESTART_DELAYS_S) - 1)]
        self._log_runtime(f"backend 非预期退出（{reason}），{delay_s:.0f}s 后自动重启（第 {attempt} 次）")
        self._notify_backend("Recordian 后端已停止", f"{delay_s:.0f} 秒后自动重启（第 {attempt} 次）")
        self._cancel_backend_restart()
        self._auto_restart_after_id = self.root.after(int(delay_s * 1000), self._restart_backend)

    def _restart_backend(self) -> None:
        self._auto_restart_after_id = None
        if getattr(self, "_quitting", False) or self._backend_alive():
            return
        self._log_runtime("backend 自动重启中…")
        try:
            self.backend.start()
        except Exception as exc:  # noqa: BLE001
            self._log_runtime(f"backend 自动重启失败: {type(exc).__name__}: {exc}")
            self._schedule_backend_restart(f"start_failed={type(exc).__name__}")

    def _cancel_off_cue_timer(self) -> None:
        if self._off_sound_after_id is None:
            return
        try:
            self.root.after_cancel(self._off_sound_after_id)
        except Exception:
            pass
        self._off_sound_after_id = None

    def _schedule_off_cue(self, delay_s: float) -> None:
        self._cancel_off_cue_timer()
        delay_ms = max(0, int(max(0.0, delay_s) * 1000))

        def _play_off() -> None:
            self._off_sound_after_id = None
            self._off_cue_armed = False
            self._play_global_cue("off")

        self._off_sound_after_id = self.root.after(delay_ms, _play_off)

    def _schedule_off_cue_from_overlay(self, state: str, detail: str) -> None:
        if not self._off_cue_armed:
            return
        delay_s = overlay_hide_delay_seconds(self.overlay, state, detail)
        self._schedule_off_cue(delay_s)

    def _play_global_cue(self, cue: str) -> None:
        try:
            config = ConfigManager.load(self.config_path)
            custom_path = str(config.get("sound_on_path" if cue == "on" else "sound_off_path", "")).strip()
            legacy = str(config.get("wake_beep_path", "")).strip()
            play_sound(cue=cue, custom_path=custom_path, legacy_beep_path=legacy)
        except Exception:
            pass

    def toggle_text_refine(self, enabled: bool) -> None:
        """切换文本精炼；关闭时等同于快速模式。"""
        with self._toggle_lock:
            current = self._get_cached_config()
            if current.get("enable_text_refine") == enabled:
                return
            mode_text = "已启用文本精炼" if enabled else "已切换到快速模式"
            effect, restarted, _ = save_config_changes(
                self.config_path,
                {"enable_text_refine": enabled},
                apply_now=True,
                restart_callback=lambda: self.root.after(0, self.backend.restart),
            )
            self._invalidate_config_cache()
            self.events.put({"event": "log", "message": f"{mode_text}（{effect_label(effect)}）"})

            try:
                from .linux_notify import notify

                notify(effect_status_message(effect, restarted=restarted), title=f"Recordian: {mode_text}")
            except Exception:
                pass

            self._update_tray_menu()

    def toggle_voice_wake(self, enabled: bool) -> None:
        """切换语音唤醒模式"""
        with self._toggle_lock:
            current = self._get_cached_config()
            if current.get("enable_voice_wake") == enabled:
                return
            mode_text = "已开启语音唤醒" if enabled else "已关闭语音唤醒"
            effect, restarted, _ = save_config_changes(
                self.config_path,
                {"enable_voice_wake": enabled},
                apply_now=True,
                restart_callback=lambda: self.root.after(0, self.backend.restart),
            )
            self._invalidate_config_cache()
            self.events.put({"event": "log", "message": f"{mode_text}（{effect_label(effect)}）"})

            try:
                from .linux_notify import notify

                notify(effect_status_message(effect, restarted=restarted), title=f"Recordian: {mode_text}")
            except Exception:
                pass

            self._update_tray_menu()

    def toggle_streaming_commit(self, enabled: bool) -> None:
        mode_text = "已开启流式上屏" if enabled else "已关闭流式上屏"
        with self._toggle_lock:
            current = self._get_cached_config()
            if current.get("enable_streaming_commit") == enabled:
                return
            effect, restarted, _ = save_config_changes(
                self.config_path,
                {"enable_streaming_commit": bool(enabled)},
                apply_now=True,
                restart_callback=lambda: self.root.after(0, self.backend.restart),
            )
            self._invalidate_config_cache()
            self.events.put({"event": "log", "message": f"{mode_text}（{effect_label(effect)}）"})

            try:
                from .linux_notify import notify

                notify(effect_status_message(effect, restarted=restarted), title=f"Recordian: {mode_text}")
            except Exception:
                pass

            self._update_tray_menu()

    def _copy_text_to_clipboard(self, text: str) -> bool:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update()
            self.events.put({"event": "log", "message": f"已复制: {text[:30]}..."})
            return True
        except Exception as e:
            self.events.put({"event": "log", "message": f"复制失败: {e}"})
            return False

    def copy_last_text(self) -> None:
        """复制最后识别的文本到剪贴板"""
        if not self.state.last_run.text:
            return
        self._copy_text_to_clipboard(self.state.last_run.text)

    def confirm_last_text_lexicon(self) -> None:
        """确认上次文字：记入词库（user_confirmed）＋对应评测样本标金标。

        This is the only tray action that feeds the auto-lexicon's
        ``user_confirmed`` channel: the user looked at the last result and
        vouched for it. The write is a short-lived AutoLexicon handle on
        the configured DB (SQLite WAL tolerates the backend's own handle);
        it is best-effort and never surfaces text content in logs.
        """
        text = self.state.last_run.text
        if not text:
            return
        try:
            config = self._get_cached_config()
            db_raw = str(config.get("auto_lexicon_db", DEFAULT_AUTO_LEXICON_DB_PATH)).strip()
            learned = confirm_text_in_lexicon(Path(db_raw).expanduser(), text)
            self.events.put({"event": "log", "message": f"已确认上次文字并记入词库（{learned} 个词条）"})
        except Exception as exc:  # noqa: BLE001
            self.events.put({"event": "log", "message": f"记入词库失败: {type(exc).__name__}"})

        # 标金标：同一次确认也等于用户担保「上屏文本就是我说的原话」，
        # 把评测集里对应的样本翻成 gold。与上面的词库结果完全独立：
        # 这里任何失败只记日志，绝不影响确认动作本身。
        try:
            from recordian.eval_capture import resolve_eval_capture_dir

            config = self._get_cached_config()
            capture_dir = resolve_eval_capture_dir(config.get("capture_eval_samples_path", ""))
            outcome = mark_last_text_gold(capture_dir, text)
            gold_messages = {
                "marked": "已将上次文字对应的评测样本标为金标",
                "already_gold": "上次文字对应的评测样本已是金标",
                "no_match": "上次文字没有对应的评测样本，未标金标",
            }
            self.events.put(
                {
                    "event": "log",
                    "message": gold_messages.get(outcome, f"标金标结果: {outcome}"),
                }
            )
        except Exception as exc:  # noqa: BLE001
            self.events.put({"event": "log", "message": f"标金标失败: {type(exc).__name__}"})

    def switch_preset(self, preset_name: str) -> None:
        """切换文字优化 preset"""
        effect, restarted, _ = save_config_changes(
            self.config_path,
            {"refine_preset": preset_name},
            apply_now=True,
            restart_callback=lambda: self.root.after(0, self.backend.restart),
        )
        self._invalidate_config_cache()
        self.events.put({"event": "log", "message": f"已切换到 {preset_name} preset（{effect_label(effect)}）"})
        self._update_tray_menu()

    # -- Delegated methods to new modules --

    def open_settings(self) -> None:
        """Open the on-demand native settings window."""
        from recordian.tray_settings_utils import validate_settings_dict

        current = load_hotkey_default_config(include_sound_defaults=True)
        current.update(
            normalize_runtime_config(
                ConfigManager.load(self.config_path),
                include_sound_defaults=True,
                allow_auto_fallback_commit=False,
            )
        )
        current = normalize_runtime_config(
            current,
            include_sound_defaults=True,
            allow_auto_fallback_commit=False,
        )
        current = validate_settings_dict(current, defaults=load_hotkey_default_config(include_sound_defaults=True))
        if not (hasattr(self, "_glib") and hasattr(self, "_gtk")):
            self.events.put({"event": "log", "message": "GTK 未初始化，无法打开原生设置窗口"})
            return

        from recordian.native_settings import open_settings_gtk

        open_settings_gtk(self, current=current)

    def open_context_editor(self) -> None:
        """打开常用词编辑器 (delegated to tray_context_editor)."""
        open_context_editor(self)

    def open_speaker_enrollment_wizard(self) -> None:
        """Open speaker enrollment wizard (delegated to tray_speaker_wizard)."""
        open_speaker_enrollment_wizard(self)

    def open_diagnostics(self) -> None:
        """Open diagnostics window."""
        window = self._diagnostics_window
        if window is not None and window.winfo_exists():
            window.deiconify()
            window.lift()
            window.focus_force()
            self.refresh_diagnostics()
            return

        window = tk.Toplevel(self.root)
        window.title("Recordian 诊断状态")
        window.geometry("760x520")
        window.minsize(640, 420)

        header = tk.Label(
            window,
            text="用于快速确认后端、ASR 接口、模型名、唤醒与声纹配置是否一致。",
            anchor="w",
            justify="left",
        )
        header.pack(fill="x", padx=12, pady=(12, 6))

        status_var = tk.StringVar(value="准备检查…")
        status_label = tk.Label(window, textvariable=status_var, anchor="w", justify="left")
        status_label.pack(fill="x", padx=12, pady=(0, 8))

        text = tk.Text(window, wrap="word")
        text.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        button_row = tk.Frame(window)
        button_row.pack(fill="x", padx=12, pady=(0, 12))

        def _on_destroy() -> None:
            self._diagnostics_window = None
            self._diagnostics_text = None
            self._diagnostics_status_var = None
            self._diagnostics_refresh_button = None
            self._diagnostics_report = ""
            window.destroy()

        refresh_button = tk.Button(button_row, text="刷新", command=self.refresh_diagnostics)
        refresh_button.pack(side="left")

        copy_button = tk.Button(button_row, text="复制报告", command=self.copy_diagnostics_report)
        copy_button.pack(side="left", padx=(8, 0))

        close_button = tk.Button(button_row, text="关闭", command=_on_destroy)
        close_button.pack(side="right")

        window.protocol("WM_DELETE_WINDOW", _on_destroy)

        self._diagnostics_window = window
        self._diagnostics_text = text
        self._diagnostics_status_var = status_var
        self._diagnostics_refresh_button = refresh_button
        self.refresh_diagnostics()

    def refresh_diagnostics(self) -> None:
        text = self._diagnostics_text
        status_var = self._diagnostics_status_var
        refresh_button = self._diagnostics_refresh_button
        if text is None or status_var is None or refresh_button is None:
            return

        status_var.set("检查中…")
        refresh_button.configure(state="disabled")
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", "正在检查，请稍候…")
        text.configure(state="disabled")

        config_path = self.config_path
        config = ConfigManager.load(config_path)
        backend_proc = self.backend.proc
        backend_running = backend_proc is not None and backend_proc.poll() is None
        if backend_running:
            assert backend_proc is not None
        backend_pid = backend_proc.pid if backend_running else None  # type: ignore[union-attr]

        def _worker() -> None:
            try:
                rows = collect_runtime_diagnostics(
                    config,
                    config_path=config_path,
                    backend_running=backend_running,
                    backend_pid=backend_pid,
                )
                rows.extend(collect_recent_runtime_rows(self.state))
                report = format_diagnostic_report(rows)
                status_text = f"最近更新: {time.strftime('%H:%M:%S')}"
            except Exception as exc:
                report = f"[ERROR] 诊断失败: {type(exc).__name__}: {exc}"
                status_text = "诊断失败"

            def _apply() -> None:
                text_widget = self._diagnostics_text
                status_widget = self._diagnostics_status_var
                refresh_widget = self._diagnostics_refresh_button
                if text_widget is None or status_widget is None or refresh_widget is None:
                    return
                text_widget.configure(state="normal")
                text_widget.delete("1.0", "end")
                text_widget.insert("1.0", report)
                text_widget.configure(state="disabled")
                status_widget.set(status_text)
                refresh_widget.configure(state="normal")
                self._diagnostics_report = report

            self.root.after(0, _apply)

        threading.Thread(target=_worker, daemon=True, name="tray-diagnostics").start()

    def copy_diagnostics_report(self) -> None:
        if not self._diagnostics_report:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._diagnostics_report)
            self.root.update()
            self.events.put({"event": "log", "message": "诊断报告已复制到剪贴板"})
        except Exception as exc:
            self.events.put({"event": "log", "message": f"复制诊断报告失败: {exc}"})

    def _start_tray(self) -> None:
        try:
            import gi

            try:
                gi.require_version("AyatanaAppIndicator3", "0.1")
                from gi.repository import AyatanaAppIndicator3 as AppIndicator3
            except (ImportError, ValueError):
                gi.require_version("AppIndicator3", "0.1")
                from gi.repository import AppIndicator3
            gi.require_version("Gtk", "3.0")
            from gi.repository import Gtk

            self._indicator_module = AppIndicator3
            self._start_appindicator(AppIndicator3, Gtk)
        except (ImportError, ValueError) as e:
            raise RuntimeError(
                f"AppIndicator3 not available: {e}\nInstall the GTK3 AppIndicator or Ayatana AppIndicator bindings."
            ) from e

    def _start_appindicator(self, AppIndicator3, Gtk) -> None:
        """Start tray using AppIndicator3 (GNOME native)."""
        print("Using AppIndicator3 for tray icon", file=sys.stderr)

        from gi.repository import GLib

        GLib.set_prgname("recordian")
        GLib.set_application_name("Recordian")

        self._gtk = Gtk
        self._glib = GLib

        logo_path = get_logo_path("idle")
        icon_path = str(logo_path.absolute())
        self._appindicator_png_cache: dict[str, str] = {}

        if logo_path.exists():
            self._appindicator_png_cache["idle"] = icon_path
            print(f"AppIndicator3 icon (PNG): {icon_path}", file=sys.stderr)
        else:
            print(f"Logo not found at {icon_path}, using system icon", file=sys.stderr)
            icon_path = "audio-input-microphone"

        self.indicator = AppIndicator3.Indicator.new(
            "recordian", icon_path, AppIndicator3.IndicatorCategory.APPLICATION_STATUS
        )
        assert self.indicator is not None
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_title("Recordian")

        menu = build_appindicator_menu(self, AppIndicator3, Gtk, GLib)
        assert self.indicator is not None
        self.indicator.set_menu(menu)
        self.icon = None

        self._gtk_thread = threading.Thread(target=Gtk.main, daemon=True, name="gtk-main")
        self._gtk_thread.start()
        print("Gtk main loop started", file=sys.stderr)

    def _update_tray_menu(self) -> None:
        update_tray_menu(self)

    def quit(self) -> None:
        # 主动退出：取消待执行的后端自动重启，避免退出后又拉起后端
        self._quitting = True
        self._cancel_backend_restart()
        self._log_runtime("tray quitting")
        self.backend.stop()
        self.overlay.shutdown()
        if self.agent_overlay is not None:
            self.agent_overlay.close()
        if self.annotation_overlay is not None:
            self.annotation_overlay.close()

        if hasattr(self, "_glib"):

            def _gtk_cleanup():
                if self._gtk_settings_window is not None:
                    try:
                        self._gtk_settings_window.destroy()
                    except Exception:
                        pass
                    self._gtk_settings_window = None

                if hasattr(self, "indicator") and self.indicator is not None:
                    try:
                        self.indicator.set_status(self._indicator_module.IndicatorStatus.PASSIVE)
                    except Exception:
                        pass
                    if hasattr(self, "_gtk"):
                        try:
                            self._gtk.main_quit()
                        except Exception:
                            pass

            self._glib.idle_add(_gtk_cleanup)
        else:
            if self._gtk_settings_window is not None:
                self._gtk_settings_window = None

        self.root.quit()
        self.root.destroy()


def handle_exception(exc_type, exc_value, exc_traceback):
    """Global exception handler."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    logger.error("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))
    from recordian.error_tracker import get_error_tracker

    tracker = get_error_tracker()
    if tracker:
        tracker.capture_exception(exc_value)


def main() -> None:
    sys.excepthook = handle_exception

    try:
        from recordian.logging_config import setup_logging

        # 托盘与后端共用同一个日志文件（默认 ~/.local/share/recordian/recordian.log），
        # 这样"报错"不会只留在 overlay 上、事后无从查起。
        setup_logging(console=False)
    except Exception:  # noqa: BLE001
        pass

    args = build_parser().parse_args()

    # 单实例：第二个托盘会 kill 掉第一个的后端进程，直接拒绝启动。
    try:
        lock_fd = acquire_single_instance_lock(args.config_path)
    except RuntimeError as exc:
        print(f"{LOG_PREFIX} {exc}", file=sys.stderr, flush=True)
        notify_desktop(
            "Recordian 已在运行",
            str(exc),
            backend=str(getattr(args, "notify_backend", "auto") or "auto"),
        )
        raise SystemExit(1) from exc

    try:
        app = TrayApp(args)
        app.run()
    except Exception as e:
        logger.error(f"Fatal error in main: {e}", exc_info=True)
        print(f"{LOG_PREFIX} Fatal error in main: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        from recordian.error_tracker import get_error_tracker

        tracker = get_error_tracker()
        if tracker:
            tracker.capture_exception(e)
        raise
    finally:
        if lock_fd is not None:
            try:
                import os

                os.close(lock_fd)
            except OSError:
                pass


__all__ = [
    "build_parser",
    "RecentRunObservation",
    "UiState",
    "TrayApp",
    "handle_exception",
    "main",
]
