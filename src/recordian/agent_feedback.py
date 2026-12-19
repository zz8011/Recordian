"""Desktop feedback for Agent tasks without requiring the Hermes window."""

from __future__ import annotations

import os
import subprocess
import threading
from shutil import which

from .lexicon.schema import CLASSIFICATION_RANK, classification_rank

_PRIVATE_TTS_LOCK_RANK = CLASSIFICATION_RANK["confidential"]


def should_require_local_tts(
    classification: str | None = "confidential",
    *,
    allow_cloud_tts: bool | None = None,
) -> bool:
    """Return True when TTS playback must stay on a local/LAN endpoint.

    Privacy-locked classifications (``confidential``, ``owner_only``, or
    missing/unknown) always require a local endpoint. Non-sensitive sessions
    also default to local unless cloud TTS is explicitly enabled via
    ``allow_cloud_tts=True`` or ``RECORDIAN_TTS_ALLOW_CLOUD=1``.
    """
    if classification_rank(classification) >= _PRIVATE_TTS_LOCK_RANK:
        return True
    if allow_cloud_tts is None:
        raw = os.environ.get("RECORDIAN_TTS_ALLOW_CLOUD", "").strip().lower()
        allow_cloud_tts = raw in {"1", "true", "yes", "on"}
    return not allow_cloud_tts


def _preview(value: str, limit: int = 180) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def feedback_message(task: dict, agent_name: str) -> tuple[str, str, str]:
    status = task["status"]
    if status == "running":
        return f"正在交给 {agent_name}", "语音指令已识别，正在提交和执行。完成后会再次提醒。", "low"
    if status == "completed":
        reply = _preview(str(task.get("reply") or "任务已完成，Hermes 没有返回文字。"))
        return f"{agent_name} 已完成", reply, "normal"
    if status == "failed":
        return f"{agent_name} 任务未完成", _preview(str(task.get("error") or "请查看任务面板。")), "critical"
    return f"{agent_name} 任务已停止", _preview(str(task.get("error") or "任务已停止。")), "normal"


def notify_agent_task(task: dict, agent_name: str, open_panel) -> None:
    """Show a short result; the action opens the authenticated local panel.

    notify-send's action waits for a click/dismissal, so keep it off the
    Agent worker and cap its lifetime. No panel token enters the notification.
    """
    if which("notify-send") is None:
        return
    title, body, urgency = feedback_message(task, agent_name)
    command = ["notify-send", "-a", "Recordian", "-u", urgency, "-t", "15000", "-A", "open=查看完整回复", title, body]
    try:
        proc = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True
        )
    except (OSError, subprocess.SubprocessError):
        return

    def wait_for_action():
        try:
            try:
                action, _ = proc.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return
            if action.strip() == "open":
                open_panel()
        except (OSError, subprocess.SubprocessError):
            pass

    threading.Thread(target=wait_for_action, daemon=True, name="recordian-agent-feedback").start()


def speak_agent_text(
    text: str,
    player,
    *,
    interrupt_existing: bool = True,
    require_local: bool | None = None,
    classification: str | None = "confidential",
    allow_cloud_tts: bool | None = None,
) -> int | None:
    """Best-effort TTS playback hook for Agent/vision-mentor feedback."""
    if player is None:
        return None
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    must_be_local = (
        should_require_local_tts(classification, allow_cloud_tts=allow_cloud_tts)
        if require_local is None
        else bool(require_local)
    )
    try:
        if must_be_local:
            result = player.speak(cleaned, interrupt_existing=interrupt_existing, require_local=True)
        else:
            result = player.speak(cleaned, interrupt_existing=interrupt_existing)
    except (RuntimeError, ValueError):
        return None
    return int(result) if result is not None else None


def stop_agent_speech(player, *, reason: str = "barge_in") -> float:
    """Trigger millisecond barge-in stop on an attached ``HttpTTSPlayer``."""
    if player is None:
        return 0.0
    return float(player.interrupt(reason=reason))
