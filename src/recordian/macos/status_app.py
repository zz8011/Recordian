"""Native PyObjC (AppKit ``NSStatusItem``) menu-bar app and permission state machine.

The state machine, config-summary redaction, and menu model are pure Python with zero
PyObjC imports so Linux and macOS CI run full unit and negative tests directly.
AppKit/Foundation are imported lazily only inside :func:`run_status_app`.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import ConfigManager
from ..recommended_profile import DICTATION_BUSY_STATUSES
from ..tray_menu import (
    backend_toggle_label,
    list_tray_refine_presets,
    preset_display_label,
    preset_menu_parent_label,
    status_summary_label,
)
from . import commit, overlay, permissions, sound

logger = logging.getLogger(__name__)

# Plain string status constants (never str, Enum) matching repository style.
STATUS_READY = "ready"
STATUS_RECORDING = "recording"
STATUS_TRANSCRIBING = "transcribing"
STATUS_PERMISSION_NEEDED = "permission_needed"
STATUS_ERROR = "error"
STATUS_STOPPED = "stopped"

APP_STATUSES: frozenset[str] = frozenset(
    {
        STATUS_READY,
        STATUS_RECORDING,
        STATUS_TRANSCRIBING,
        STATUS_PERMISSION_NEEDED,
        STATUS_ERROR,
        STATUS_STOPPED,
    }
)

STATUS_LABELS: dict[str, str] = {
    STATUS_READY: "就绪 (Ready)",
    STATUS_RECORDING: "录音中 (Recording)",
    STATUS_TRANSCRIBING: "转写中 (Transcribing)",
    STATUS_PERMISSION_NEEDED: "缺少权限 (Permission Needed)",
    STATUS_ERROR: "异常 (Error)",
    STATUS_STOPPED: "已停止 (Stopped)",
}

STATUS_BADGES: dict[str, str] = {
    STATUS_READY: "●",
    STATUS_RECORDING: "◉",
    STATUS_TRANSCRIBING: "◐",
    STATUS_PERMISSION_NEEDED: "!",
    STATUS_ERROR: "×",
    STATUS_STOPPED: "○",
}

STATUS_ICON_KEYS: dict[str, str] = {
    STATUS_READY: "idle",
    STATUS_RECORDING: "recording",
    STATUS_TRANSCRIBING: "transcribing",
    STATUS_PERMISSION_NEEDED: "permission_needed",
    STATUS_ERROR: "permission_needed",
    STATUS_STOPPED: "idle",
}

DEFAULT_CONFIG_PATH = Path("~/.config/recordian/hotkey.json")
DEFAULT_LOG_PATH = Path("~/Library/Logs/recordian-macos.log")
DEFAULT_AUTO_LEXICON_DB_PATH = "~/.config/recordian/auto_lexicon.db"

_SENSITIVE_QUERY_KEYS = ("key", "token", "secret", "password", "auth", "signature", "sig")
_MAC_BUSY_STATUSES: frozenset[str] = DICTATION_BUSY_STATUSES | frozenset({STATUS_RECORDING, STATUS_TRANSCRIBING})


@dataclass(frozen=True, slots=True)
class PermissionSnapshot:
    accessibility: bool
    input_monitoring: bool
    microphone: str = "unknown"

    @property
    def hotkey_ready(self) -> bool:
        """Fail closed: both Accessibility AND Input Monitoring must be granted."""
        return bool(self.accessibility and self.input_monitoring)

    @property
    def recording_ready(self) -> bool:
        """Fail closed: hotkey tap plus microphone authorization; never run ffmpeg before it."""
        return self.hotkey_ready and self.microphone == "authorized"


def is_dictation_busy(status: str) -> bool:
    """True while live recording or recognition is active (must not reload daemon)."""
    return str(status or "") in _MAC_BUSY_STATUSES


def mic_permission_blocker(microphone: str) -> str:
    """User-facing blocker text for mic states that must gate the daemon; ``""`` when authorized."""
    return {
        "not_determined": "待授权麦克风（点击请求）",
        "denied": "麦克风权限被拒绝（前往系统设置开启）",
        "restricted": "麦克风权限被拒绝（前往系统设置开启）",
    }.get(microphone, "")


def should_auto_request_mic(*, hotkey_ready: bool, microphone: str, auto_requested: bool) -> bool:
    """Auto-prompt predicate for the poll loop: fire exactly once when hotkey permissions
    become ready while the microphone decision is still pending (startup may have skipped
    the prompt because hotkey permissions were not yet granted)."""
    return bool(hotkey_ready) and not auto_requested and microphone == "not_determined"


def run_mic_permission_prompt(*, microphone: str, request: Callable[[], str]) -> str:
    """「请求麦克风权限」菜单入口的统一行为（消灭死按钮变异）：

    - ``not_determined``：先调用原生授权弹窗。成功发起（``requested``）或
      正在请求中（``in_progress``）均返回 ``"prompted"``——绝不误跳系统设置；
      不可用/失败（``unavailable``，如 venv 缺 ``pyobjc-framework-AVFoundation``）：
      告警并**回退打开系统设置麦克风页**，返回 ``"settings"``。
    - ``denied``/``restricted``/其他：直接打开系统设置，返回 ``"settings"``。
    """
    if microphone == "not_determined":
        outcome = request()
        if outcome in (permissions.MIC_REQUEST_REQUESTED, permissions.MIC_REQUEST_IN_PROGRESS):
            return "prompted"
        logger.warning("麦克风授权弹窗不可用（可能缺少 pyobjc-framework-AVFoundation），回退打开系统设置麦克风页")
    permissions.open_privacy_settings("mic")
    return "settings"


@dataclass(frozen=True, slots=True)
class ConfigSummary:
    hotkey: str = "<alt_r>"
    toggle_hotkey: str = "<cmd_r>"
    trigger_mode: str = "ptt"
    asr_provider: str = ""
    asr_endpoint: str = ""
    enable_text_refine: bool = False
    refine_preset: str = "default"
    enable_streaming_commit: bool = False


@dataclass(frozen=True, slots=True)
class MenuItemSpec:
    kind: str  # "info" | "action" | "separator" | "submenu"
    title: str = ""
    action_id: str = ""
    enabled: bool = True
    url: str = ""
    checked: bool = False
    represented: str = ""
    children: tuple[MenuItemSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class _HeadlineState:
    status: str
    backend_running: bool
    detail: str = ""


def probe_permissions() -> PermissionSnapshot:
    """Read live macOS TCC permission flags via ctypes probes."""
    return PermissionSnapshot(
        accessibility=bool(permissions.accessibility_trusted()),
        input_monitoring=bool(permissions.input_monitoring_trusted()),
        microphone=str(permissions.microphone_authorization_status() or "unknown"),
    )


def sanitize_endpoint_url(endpoint: str) -> str:
    """Strip credentials (``user:pass@``) and sensitive query params from an ASR URL."""
    raw = str(endpoint or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return "<invalid-url>"
    if not parts.scheme or not parts.netloc:
        return raw.split("?", 1)[0]

    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host

    if parts.query:
        kept: list[tuple[str, str]] = []
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
            kl = k.lower()
            if any(token in kl for token in _SENSITIVE_QUERY_KEYS):
                continue
            kept.append((k, v))
        query = urllib.parse.urlencode(kept)
    else:
        query = ""

    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def load_config_summary(config_path: Path | str = DEFAULT_CONFIG_PATH) -> ConfigSummary:
    """Read safe, non-secret display fields from ``~/.config/recordian/hotkey.json``."""
    try:
        payload = ConfigManager.load(Path(config_path).expanduser())
    except Exception:  # noqa: BLE001 - UI summary must survive corrupt user config
        return ConfigSummary(hotkey="未读取", toggle_hotkey="", asr_provider="", asr_endpoint="配置异常")
    if not isinstance(payload, dict) or not payload:
        return ConfigSummary()
    return ConfigSummary(
        hotkey=str(payload.get("hotkey") or "<alt_r>"),
        toggle_hotkey=str(payload.get("toggle_hotkey") or ""),
        trigger_mode=str(payload.get("trigger_mode") or "ptt"),
        asr_provider=str(payload.get("asr_provider") or ""),
        asr_endpoint=sanitize_endpoint_url(str(payload.get("asr_endpoint") or "")),
        enable_text_refine=bool(payload.get("enable_text_refine", False)),
        refine_preset=str(payload.get("refine_preset") or "default").strip() or "default",
        enable_streaming_commit=bool(payload.get("enable_streaming_commit", False)),
    )


def patch_config_atomic(config_path: Path | str, updates: dict[str, object]) -> dict[str, Any]:
    """Atomically patch *updates* into ``hotkey.json`` while preserving all other fields."""
    target = Path(config_path).expanduser()
    current = ConfigManager.load(target)
    if not isinstance(current, dict):
        current = {}
    merged = dict(current)
    merged.update(updates)
    ConfigManager.save(target, merged)
    return merged


def confirm_last_text_lexicon_and_gold(config_path: Path | str, text: str) -> tuple[int, str]:
    """Record *text* as ``user_confirmed`` in auto-lexicon and gold-mark matching eval sample.

    Mirrors ``tray_app.TrayApp.confirm_last_text_lexicon`` without importing tkinter/GTK.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return 0, "empty"
    config = ConfigManager.load(Path(config_path).expanduser())
    if not isinstance(config, dict):
        config = {}

    learned = 0
    try:
        from ..auto_lexicon import AutoLexicon

        db_raw = str(config.get("auto_lexicon_db", DEFAULT_AUTO_LEXICON_DB_PATH)).strip()
        lexicon = AutoLexicon(db_path=Path(db_raw or DEFAULT_AUTO_LEXICON_DB_PATH).expanduser())
        try:
            learned = lexicon.observe_accepted(cleaned, source="user_confirmed")
        finally:
            lexicon.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("记入词库失败: %s", type(exc).__name__)

    gold_outcome = "skipped"
    try:
        from ..eval_capture import mark_eval_sample_gold, resolve_eval_capture_dir

        capture_dir = resolve_eval_capture_dir(config.get("capture_eval_samples_path", ""))
        gold_outcome = mark_eval_sample_gold(output_dir=capture_dir, final_text=cleaned)
    except Exception as exc:  # noqa: BLE001
        logger.warning("标金标失败: %s", type(exc).__name__)

    return learned, gold_outcome


def format_permission_detail(snapshot: PermissionSnapshot) -> str:
    ax_mark = "✓" if snapshot.accessibility else "✗"
    im_mark = "✓" if snapshot.input_monitoring else "✗"
    mic_map = {
        "authorized": "✓",
        "denied": "✗",
        "restricted": "✗",
        "not_determined": "?",
        "unknown": "?",
    }
    mic_mark = mic_map.get(snapshot.microphone, "?")
    return f"辅助功能 {ax_mark} · 输入监控 {im_mark} · 麦克风 {mic_mark}"


def _format_status_headline(
    *,
    status: str,
    perms: PermissionSnapshot,
    summary: ConfigSummary,
    backend_running: bool | None = None,
) -> str:
    """Same headline口径 as Omarchy ``tray_menu.status_summary_label``."""
    if not perms.recording_ready or status == STATUS_PERMISSION_NEEDED:
        return STATUS_LABELS[STATUS_PERMISSION_NEEDED]
    running = (status != STATUS_STOPPED) if backend_running is None else bool(backend_running)
    tray_status = {
        STATUS_READY: "idle",
        STATUS_RECORDING: "recording",
        STATUS_TRANSCRIBING: "processing",
        STATUS_ERROR: "error",
        STATUS_STOPPED: "stopped",
    }.get(status, "idle")
    headline = status_summary_label(
        _HeadlineState(status=tray_status, backend_running=running, detail="Stopped" if status == STATUS_STOPPED else ""),
        {"trigger_mode": summary.trigger_mode, "hotkey": summary.hotkey},
    )
    if status == STATUS_ERROR:
        return "异常 (Error)"
    if status == STATUS_STOPPED and headline.startswith("已停止"):
        return headline
    return headline


@dataclass
class StatusStateMachine:
    """Thread-safe UI + TCC permission recovery state machine."""

    permissions: PermissionSnapshot
    status: str = field(init=False)
    last_error: str = field(default="", init=False)
    last_text: str = field(default="", init=False)
    on_permissions_restored: Callable[[], None] | None = None
    on_permissions_lost: Callable[[], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def __post_init__(self) -> None:
        self.status = STATUS_READY if self.permissions.recording_ready else STATUS_PERMISSION_NEEDED

    def update_permissions(self, snapshot: PermissionSnapshot) -> str:
        """Refresh permissions; fire recovery/loss callbacks strictly on edge transitions."""
        callback: Callable[[], None] | None = None
        with self._lock:
            was_ready = self.permissions.recording_ready
            self.permissions = snapshot
            is_ready = snapshot.recording_ready
            if not is_ready:
                self.status = STATUS_PERMISSION_NEEDED
                if was_ready:
                    callback = self.on_permissions_lost
            elif not was_ready:
                self.status = STATUS_READY
                self.last_error = ""
                callback = self.on_permissions_restored
            current = self.status
        if callback is not None:
            callback()
        return current

    def handle_daemon_event(
        self,
        event_name: str,
        *,
        error: str = "",
        text: str | None = None,
    ) -> str:
        """Map dictation daemon lifecycle events without masking error/stopped as ready."""
        with self._lock:
            if text is not None and text.strip():
                self.last_text = text.strip()
            if not self.permissions.recording_ready:
                # Fail closed: never claim ready/recording/transcribing without
                # both TCC grants AND microphone authorization.
                self.status = STATUS_PERMISSION_NEEDED
                return self.status
            if event_name == "error":
                self.status = STATUS_ERROR
                self.last_error = str(error or "未知错误").strip()
                return self.status
            if event_name == "stopped":
                # Preserve STATUS_ERROR when the daemon thread emits a trailing "stopped" in finally.
                if self.status != STATUS_ERROR:
                    self.status = STATUS_STOPPED
                return self.status
            mapped = {
                "recording_started": STATUS_RECORDING,
                "processing_started": STATUS_TRANSCRIBING,
                "ready": STATUS_READY,
                "result": STATUS_READY,
            }.get(event_name)
            if mapped is not None:
                self.status = mapped
                self.last_error = ""
            return self.status

    def snapshot(self) -> tuple[str, PermissionSnapshot]:
        with self._lock:
            return self.status, self.permissions

    def snapshot_with_error(self) -> tuple[str, PermissionSnapshot, str]:
        with self._lock:
            return self.status, self.permissions, self.last_error

    def snapshot_full(self) -> tuple[str, PermissionSnapshot, str, str]:
        with self._lock:
            return self.status, self.permissions, self.last_error, self.last_text


def _build_diagnostics_submenu(
    *,
    perms: PermissionSnapshot,
    summary: ConfigSummary,
) -> MenuItemSpec:
    children: list[MenuItemSpec] = [
        MenuItemSpec(kind="info", title=format_permission_detail(perms), enabled=False),
    ]
    mic_blocker = mic_permission_blocker(perms.microphone)
    if mic_blocker:
        children.append(MenuItemSpec(kind="info", title=mic_blocker, enabled=False))
    hotkey_line = f"热键：{summary.hotkey}"
    if summary.toggle_hotkey:
        hotkey_line += f" / 切换：{summary.toggle_hotkey}"
    children.append(MenuItemSpec(kind="info", title=hotkey_line, enabled=False))
    if summary.asr_endpoint:
        provider_suffix = f" ({summary.asr_provider})" if summary.asr_provider else ""
        children.append(MenuItemSpec(kind="info", title=f"ASR：{summary.asr_endpoint}{provider_suffix}", enabled=False))
    elif summary.asr_provider:
        children.append(MenuItemSpec(kind="info", title=f"ASR：{summary.asr_provider}", enabled=False))
    children.extend(
        [
            MenuItemSpec(kind="separator"),
            MenuItemSpec(
                kind="action",
                title="打开辅助功能设置",
                action_id="open_accessibility",
                url=permissions.PRIVACY_SETTINGS_URLS["accessibility"],
            ),
            MenuItemSpec(
                kind="action",
                title="打开输入监控设置",
                action_id="open_input",
                url=permissions.PRIVACY_SETTINGS_URLS["input"],
            ),
            MenuItemSpec(
                kind="action",
                # not_determined 时同一入口先弹原生授权框；denied/restricted 时跳转系统设置。
                title="请求麦克风权限" if perms.microphone == "not_determined" else "打开麦克风设置",
                action_id="open_mic",
                url=permissions.PRIVACY_SETTINGS_URLS["mic"],
            ),
            MenuItemSpec(kind="separator"),
            MenuItemSpec(kind="action", title="查看运行日志", action_id="open_logs"),
            MenuItemSpec(kind="action", title="重载服务", action_id="reload"),
        ]
    )
    return MenuItemSpec(kind="submenu", title="权限与诊断", enabled=True, children=tuple(children))


def build_menu_items(
    *,
    status: str,
    perms: PermissionSnapshot,
    summary: ConfigSummary,
    error_detail: str = "",
    last_text: str = "",
    backend_running: bool | None = None,
    presets: list[str] | None = None,
) -> list[MenuItemSpec]:
    """Build declarative menu entries matching Omarchy ``tray_menu.py:135-245`` 1:1.

    Permission alerts are promoted to the very top ONLY when ``not perms.recording_ready``;
    when ready, all macOS-specific permission/diagnostic items stay neatly inside the
    ``权限与诊断`` submenu so the top-level menu mirrors Omarchy cleanly.
    """
    running = (status not in {STATUS_STOPPED, STATUS_PERMISSION_NEEDED}) if backend_running is None else bool(backend_running)
    has_last_text = bool(str(last_text or "").strip())
    items: list[MenuItemSpec] = []

    # Top-level permission banner ONLY when missing required permissions.
    if not perms.recording_ready:
        items.append(MenuItemSpec(kind="info", title="⚠ 缺少必要权限：听写暂未就绪", enabled=False))
        mic_blocker = mic_permission_blocker(perms.microphone)
        if mic_blocker:
            items.append(MenuItemSpec(kind="info", title=mic_blocker, enabled=False))
        if not perms.accessibility:
            items.append(
                MenuItemSpec(
                    kind="action",
                    title="打开辅助功能设置",
                    action_id="open_accessibility",
                    url=permissions.PRIVACY_SETTINGS_URLS["accessibility"],
                )
            )
        if not perms.input_monitoring:
            items.append(
                MenuItemSpec(
                    kind="action",
                    title="打开输入监控设置",
                    action_id="open_input",
                    url=permissions.PRIVACY_SETTINGS_URLS["input"],
                )
            )
        if perms.microphone != "authorized":
            items.append(
                MenuItemSpec(
                    kind="action",
                    title="请求麦克风权限" if perms.microphone == "not_determined" else "打开麦克风设置",
                    action_id="open_mic",
                    url=permissions.PRIVACY_SETTINGS_URLS["mic"],
                )
            )
        items.append(MenuItemSpec(kind="separator"))

    # Status summary row (same口径 as Omarchy status_summary_label).
    headline = _format_status_headline(
        status=status,
        perms=perms,
        summary=summary,
        backend_running=running,
    )
    items.append(MenuItemSpec(kind="info", title=headline, enabled=False))
    if status == STATUS_ERROR and error_detail.strip():
        reason = error_detail.strip()
        if len(reason) > 80:
            reason = reason[:77] + "..."
        items.append(MenuItemSpec(kind="info", title=f"原因：{reason}", enabled=False))

    items.extend(
        [
            MenuItemSpec(kind="separator"),
            MenuItemSpec(
                kind="action",
                title=backend_toggle_label(running),
                action_id="toggle_backend",
                enabled=perms.recording_ready or running,
            ),
            MenuItemSpec(kind="action", title="设置...", action_id="open_settings"),
            MenuItemSpec(
                kind="action",
                title="复制上次文字",
                action_id="copy_last_text",
                enabled=has_last_text,
            ),
            MenuItemSpec(
                kind="action",
                title="确认上次文字（记入词库＋标金标）",
                action_id="confirm_last_text",
                enabled=has_last_text,
            ),
            MenuItemSpec(kind="separator"),
            MenuItemSpec(
                kind="action",
                title="文字润色",
                action_id="toggle_text_refine",
                checked=bool(summary.enable_text_refine),
            ),
        ]
    )

    preset_list = list(presets) if presets is not None else list_tray_refine_presets()
    current_preset = str(summary.refine_preset or "default").strip() or "default"
    preset_children = tuple(
        MenuItemSpec(
            kind="action",
            title=preset_display_label(preset),
            action_id="select_preset",
            enabled=bool(summary.enable_text_refine),
            checked=(preset == current_preset),
            represented=preset,
        )
        for preset in preset_list
    )
    items.append(
        MenuItemSpec(
            kind="submenu",
            title=preset_menu_parent_label(current_preset),
            enabled=bool(summary.enable_text_refine),
            children=preset_children,
        )
    )

    items.extend(
        [
            MenuItemSpec(kind="separator"),
            _build_diagnostics_submenu(perms=perms, summary=summary),
            MenuItemSpec(kind="action", title="退出", action_id="quit"),
        ]
    )
    return items


class InProcessDaemonController:
    """Manages the dictation daemon on a single background thread inside ``Recordian.app``.

    Running the event tap inside the app's own Mach-O process keeps macOS TCC attribution
    pinned to ``com.zz8011.recordian`` and enables seamless restart when permissions are granted.
    """

    def __init__(
        self,
        *,
        on_event: Callable[[dict[str, object]], None],
        daemon_args: list[str] | None = None,
        runner: Callable[..., None] | None = None,
    ) -> None:
        self._on_event = on_event
        self._daemon_args = list(daemon_args) if daemon_args else []
        self._runner = runner
        self._lock = threading.Lock()
        self._stop_event: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            stop_event = threading.Event()
            self._stop_event = stop_event

            def _entry() -> None:
                try:
                    runner = self._runner
                    if runner is None:
                        from .. import hotkey_dictate

                        runner = hotkey_dictate.run_daemon
                    runner(
                        argv=self._daemon_args,
                        stop_event=stop_event,
                        on_event=self._on_event,
                        install_signal_handlers=False,
                    )
                except SystemExit as exc:
                    if exc.code not in (None, 0):
                        logger.error("In-process dictation daemon exited with code %s", exc.code)
                        self._on_event({"event": "error", "error": f"守护进程异常退出 (exit={exc.code})"})
                except Exception as exc:  # noqa: BLE001 - surface daemon errors to UI
                    logger.exception("In-process dictation daemon exited with error")
                    self._on_event({"event": "error", "error": str(exc)})
                finally:
                    self._on_event({"event": "stopped"})

            thread = threading.Thread(target=_entry, daemon=True, name="recordian-dictation-daemon")
            self._thread = thread
            thread.start()
            return True

    def stop(self, *, timeout_s: float = 4.0) -> None:
        with self._lock:
            stop_event = self._stop_event
            thread = self._thread
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._stop_event = None

    def reload(self, *, permissions_granted: bool) -> bool:
        self.stop()
        if not permissions_granted:
            return False
        return self.start()


def open_log_file(log_path: Path | None = None) -> bool:
    target = (log_path or DEFAULT_LOG_PATH).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.touch()
        return subprocess.run(["open", str(target)], check=False).returncode == 0
    except OSError:
        return False


def open_settings_file(config_path: Path | None = None) -> bool:
    """Open ``~/.config/recordian/hotkey.json`` for editing without clobbering existing fields."""
    target = (config_path or DEFAULT_CONFIG_PATH).expanduser()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            ConfigManager.save(target, {})
        return subprocess.run(["open", "-t", str(target)], check=False).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _bundle_icons_dir() -> Path | None:
    bundle = os.environ.get("RECORDIAN_APP_BUNDLE", "")
    if bundle:
        candidate = Path(bundle) / "Contents" / "Resources" / "icons"
        if candidate.is_dir():
            return candidate
    return None


def _extract_event_text(event_name: str, payload: dict[str, object]) -> str | None:
    if event_name == "result":
        result = payload.get("result")
        if isinstance(result, dict):
            text = str(result.get("text", "") or "").strip()
            return text or None
    elif event_name in {"realtime_asr_partial", "stream_partial"}:
        text = str(payload.get("text", "") or "").strip()
        return text or None
    elif event_name == "refine_stream_chunk":
        text = str(payload.get("accumulated", "") or "").strip()
        return text or None
    return None


@dataclass(frozen=True, slots=True)
class _AppKitModules:
    """Lazily imported PyObjC modules, injected so the delegate factory stays Linux-testable."""

    appkit: Any
    foundation: Any
    objc: Any


@dataclass(slots=True)
class MenuDelegateHandle:
    """Wiring surface of the native menu delegate, exposed for tests and the run loop."""

    delegate: Any
    delegate_ref: dict[str, Any]
    on_daemon_event: Callable[[dict[str, object]], None]
    request_shutdown: Callable[[], None]
    request_mic_permission: Callable[[], str]
    maybe_auto_request_mic: Callable[[PermissionSnapshot], None]
    is_reload_pending: Callable[[], bool]


def _disable_autoenables(menu: Any) -> None:
    """Disable AppKit's default autoenablesItems=YES so setEnabled_(False) is honored."""
    setter = getattr(menu, "setAutoenablesItems_", None)
    if callable(setter):
        setter(False)


def _render_menu_specs(
    *,
    AppKit: Any,
    menu: Any,
    specs: list[MenuItemSpec] | tuple[MenuItemSpec, ...],
    target: Any,
    action_map: dict[str, str],
) -> None:
    _disable_autoenables(menu)
    on_state = int(getattr(AppKit, "NSControlStateValueOn", 1))
    off_state = int(getattr(AppKit, "NSControlStateValueOff", 0))
    for spec in specs:
        if spec.kind == "separator":
            menu.addItem_(AppKit.NSMenuItem.separatorItem())
            continue
        if spec.kind == "submenu":
            parent_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(spec.title, None, "")
            submenu = AppKit.NSMenu.alloc().init()
            _disable_autoenables(submenu)
            _render_menu_specs(
                AppKit=AppKit,
                menu=submenu,
                specs=spec.children,
                target=target,
                action_map=action_map,
            )
            parent_item.setSubmenu_(submenu)
            parent_item.setEnabled_(spec.enabled)
            menu.addItem_(parent_item)
            continue
        item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            spec.title,
            action_map.get(spec.action_id, None) if spec.kind == "action" else None,
            "",
        )
        if spec.kind == "action":
            item.setTarget_(target)
            if spec.checked:
                set_state = getattr(item, "setState_", None)
                if callable(set_state):
                    set_state(on_state)
            else:
                set_state = getattr(item, "setState_", None)
                if callable(set_state):
                    set_state(off_state)
            if spec.represented:
                set_rep = getattr(item, "setRepresentedObject_", None)
                if callable(set_rep):
                    set_rep(spec.represented)
        item.setEnabled_(spec.enabled)
        menu.addItem_(item)


def create_menu_delegate(
    *,
    appkit: _AppKitModules,
    state_machine: StatusStateMachine,
    controller: InProcessDaemonController,
    status_item: Any,
    loaded_images: dict[str, Any],
    config_path: Path,
    log_path: Path,
    app: Any,
    overlay_hud: Any | None = None,
    sound_player: Any | None = None,
) -> MenuDelegateHandle:
    """Build the PyObjC ``NSStatusItem`` menu delegate.

    The delegate class must subclass the *injected* ``Foundation.NSObject`` (PyObjC in
    production, a stub in tests), so it is defined here rather than at module top level.
    All behavior is driven through this factory to keep Linux CI able to exercise
    ``pollTimer_`` / ``openMic_`` / config toggles / busy guards directly.
    """
    AppKit: Any = appkit.appkit
    Foundation: Any = appkit.foundation
    objc: Any = appkit.objc

    hud = overlay_hud if overlay_hud is not None else overlay.NoOpOverlay()
    player = sound_player if sound_player is not None else sound.SoundPlayer(appkit=AppKit)

    delegate_ref: dict[str, Any] = {}
    shutdown_requested = False
    mic_auto_requested = False
    pending_reload = False
    off_cue_armed = False

    def _schedule_selector(selector: str) -> None:
        delegate = delegate_ref.get("delegate")
        if delegate is not None:
            delegate.performSelectorOnMainThread_withObject_waitUntilDone_(selector, None, False)

    def _schedule_refresh() -> None:
        _schedule_selector("refreshUI:")

    def _play_cue(cue: str) -> None:
        try:
            cfg = ConfigManager.load(config_path)
            if not isinstance(cfg, dict):
                cfg = {}
            key = "sound_on_path" if cue == "on" else "sound_off_path"
            custom = str(cfg.get(key, "") or "").strip() or None
            legacy = str(cfg.get("wake_beep_path", "") or "").strip() or None
            player.play(cue, custom_path=custom, legacy_beep_path=legacy)
        except Exception:  # noqa: BLE001 - sound cue must never break dictation
            pass

    def _apply_config_update(updates: dict[str, object]) -> str:
        """Atomically persist *updates* and reload safely — NEVER reload while dictating."""
        nonlocal pending_reload
        patch_config_atomic(config_path, updates)
        current_status, current_perms = state_machine.snapshot()
        if is_dictation_busy(current_status):
            pending_reload = True
            logger.info("听写进行中，已延后配置重载：%s", sorted(updates))
            return "deferred"
        if not current_perms.recording_ready:
            return "saved"
        if controller.is_running():
            reloaded = bool(controller.reload(permissions_granted=True))
            pending_reload = not reloaded
            return "reloaded" if reloaded else "deferred"
        pending_reload = False
        return "saved"

    def _flush_pending_reload() -> bool:
        """Execute a deferred reload strictly on the main thread; clear flag only on success."""
        nonlocal pending_reload
        if not pending_reload:
            return False
        current_status, current_perms = state_machine.snapshot()
        if is_dictation_busy(current_status):
            return False
        if not current_perms.recording_ready or not controller.is_running():
            # No live daemon to reload right now; next start reads updated config from disk.
            pending_reload = False
            return False
        logger.info("听写已结束，在主线程执行延后的配置重载")
        reloaded = bool(controller.reload(permissions_granted=True))
        if reloaded:
            pending_reload = False
        else:
            logger.warning("延后配置重载未成功启动（保留 pending_reload 等待下次主线程重试）")
        return reloaded

    def _on_daemon_event(payload: dict[str, object]) -> None:
        nonlocal off_cue_armed
        event_name = str(payload.get("event", ""))
        if not event_name:
            return
        hud.apply_daemon_event(event_name, payload)
        if event_name == "recording_started":
            off_cue_armed = True
            _play_cue("on")
        elif event_name in {"processing_started", "error", "stopped"} and off_cue_armed:
            off_cue_armed = False
            _play_cue("off")
        if event_name == "audio_level":
            return
        error_msg = str(payload.get("error", "")) if event_name == "error" else ""
        text = _extract_event_text(event_name, payload)
        state_machine.handle_daemon_event(event_name, error=error_msg, text=text)
        if event_name in {"ready", "result", "stopped"} and pending_reload:
            # Never call controller.reload() synchronously inside the daemon thread:
            # stop() skips joining current_thread() and start() sees it still alive.
            _schedule_selector("flushPendingReload:")
        _schedule_refresh()

    def _request_mic_permission() -> str:
        def _on_result(_status: str) -> None:
            _schedule_refresh()

        return permissions.request_microphone_permission(_on_result)

    class _RecordianMenuDelegate(Foundation.NSObject):  # type: ignore[misc]
        def init(self) -> Any:
            # PyObjC 13 rejects direct Foundation.NSObject.init(self) with TypeError;
            # objc.super is required when chaining NSObject initializers.
            self = objc.super(_RecordianMenuDelegate, self).init()
            if self is None:
                return None
            return self

        def refreshUI_(self, _sender: Any) -> None:
            current_status, current_perms, error_detail, last_text = state_machine.snapshot_full()
            button = status_item.button()
            if button is not None:
                badge = STATUS_BADGES.get(current_status, "●")
                image = loaded_images.get(current_status)
                if image is not None:
                    button.setImage_(image)
                    if current_status == STATUS_PERMISSION_NEEDED:
                        button.setTitle_("!")
                    elif current_status == STATUS_ERROR:
                        button.setTitle_("×")
                    else:
                        button.setTitle_("")
                else:
                    button.setTitle_(f"R{badge}")
                button.setToolTip_(f"Recordian — {STATUS_LABELS.get(current_status, current_status)}")

            menu = status_item.menu()
            if menu is None:
                menu = AppKit.NSMenu.alloc().init()
                _disable_autoenables(menu)
                menu.setDelegate_(self)
                status_item.setMenu_(menu)
            menu.removeAllItems()

            summary = load_config_summary(config_path)
            action_map = {
                "toggle_backend": "toggleBackend:",
                "open_settings": "openSettings:",
                "copy_last_text": "copyLastText:",
                "confirm_last_text": "confirmLastText:",
                "toggle_text_refine": "toggleTextRefine:",
                "select_preset": "selectPreset:",
                "open_accessibility": "openAccessibility:",
                "open_input": "openInput:",
                "open_mic": "openMic:",
                "open_logs": "openLogs:",
                "reload": "reloadService:",
                "quit": "quitApp:",
            }
            specs = build_menu_items(
                status=current_status,
                perms=current_perms,
                summary=summary,
                error_detail=error_detail,
                last_text=last_text,
                backend_running=controller.is_running(),
            )
            _render_menu_specs(
                AppKit=AppKit,
                menu=menu,
                specs=specs,
                target=self,
                action_map=action_map,
            )

        def flushPendingReload_(self, _sender: Any) -> None:
            if _flush_pending_reload():
                self.refreshUI_(None)

        def pollTimer_(self, _timer: Any) -> None:
            nonlocal mic_auto_requested
            if shutdown_requested:
                self.shutdownFromSignal_(None)
                return
            perms = probe_permissions()
            state_machine.update_permissions(perms)
            if should_auto_request_mic(
                hotkey_ready=perms.hotkey_ready,
                microphone=perms.microphone,
                auto_requested=mic_auto_requested,
            ):
                outcome = _request_mic_permission()
                mic_auto_requested = True
                if outcome == permissions.MIC_REQUEST_UNAVAILABLE:
                    logger.warning(
                        "麦克风授权弹窗不可用（可能缺少 pyobjc-framework-AVFoundation）："
                        "已停止自动重试，请安装 .[macos] 依赖或从菜单打开系统设置"
                    )
            _flush_pending_reload()
            self.refreshUI_(None)

        def menuWillOpen_(self, _menu: Any) -> None:
            state_machine.update_permissions(probe_permissions())
            self.refreshUI_(None)

        def toggleBackend_(self, _sender: Any) -> None:
            if controller.is_running():
                controller.stop()
                state_machine.handle_daemon_event("stopped")
            else:
                perms = probe_permissions()
                state_machine.update_permissions(perms)
                if perms.recording_ready:
                    controller.start()
            self.refreshUI_(None)

        def openSettings_(self, _sender: Any) -> None:
            open_settings_file(config_path)

        def copyLastText_(self, _sender: Any) -> None:
            _status, _perms, _err, last_text = state_machine.snapshot_full()
            if not last_text:
                return
            try:
                commit.write_clipboard_text(last_text)
            except Exception as exc:  # noqa: BLE001
                logger.warning("复制上次文字失败：%s", exc)

        def confirmLastText_(self, _sender: Any) -> None:
            _status, _perms, _err, last_text = state_machine.snapshot_full()
            if not last_text:
                return
            confirm_last_text_lexicon_and_gold(config_path, last_text)

        def toggleTextRefine_(self, _sender: Any) -> None:
            summary = load_config_summary(config_path)
            _apply_config_update({"enable_text_refine": not summary.enable_text_refine})
            self.refreshUI_(None)

        def selectPreset_(self, sender: Any) -> None:
            summary = load_config_summary(config_path)
            if not summary.enable_text_refine:
                return
            rep_fn = getattr(sender, "representedObject", None)
            chosen = str(rep_fn() if callable(rep_fn) else "").strip()
            if not chosen:
                return
            _apply_config_update({"refine_preset": chosen})
            self.refreshUI_(None)

        def openAccessibility_(self, _sender: Any) -> None:
            permissions.open_privacy_settings("accessibility")

        def openInput_(self, _sender: Any) -> None:
            permissions.open_privacy_settings("input")

        def openMic_(self, _sender: Any) -> None:
            perms = probe_permissions()
            run_mic_permission_prompt(microphone=perms.microphone, request=_request_mic_permission)

        def openLogs_(self, _sender: Any) -> None:
            open_log_file(log_path)

        def reloadService_(self, _sender: Any) -> None:
            perms = probe_permissions()
            state_machine.update_permissions(perms)
            controller.reload(permissions_granted=perms.recording_ready)
            self.refreshUI_(None)

        def quitApp_(self, _sender: Any) -> None:
            hud.close()
            player.close()
            controller.stop()
            app.terminate_(None)

        def applicationWillTerminate_(self, _notification: Any) -> None:
            hud.close()
            player.close()
            controller.stop()

        def shutdownFromSignal_(self, _sender: Any) -> None:
            hud.close()
            player.close()
            controller.stop()
            app.terminate_(None)

    delegate = _RecordianMenuDelegate.alloc().init()
    if delegate is None:
        raise RuntimeError("Failed to initialize _RecordianMenuDelegate")
    delegate_ref["delegate"] = delegate

    def request_shutdown() -> None:
        nonlocal shutdown_requested
        shutdown_requested = True

    def maybe_auto_request_mic(perms: PermissionSnapshot) -> None:
        nonlocal mic_auto_requested
        if mic_auto_requested or not perms.hotkey_ready or perms.microphone != "not_determined":
            return
        outcome = _request_mic_permission()
        mic_auto_requested = True
        if outcome == permissions.MIC_REQUEST_UNAVAILABLE:
            logger.warning(
                "麦克风授权弹窗不可用（可能缺少 pyobjc-framework-AVFoundation）："
                "请安装 .[macos] 依赖，或从菜单打开系统设置麦克风页"
            )

    return MenuDelegateHandle(
        delegate=delegate,
        delegate_ref=delegate_ref,
        on_daemon_event=_on_daemon_event,
        request_shutdown=request_shutdown,
        request_mic_permission=_request_mic_permission,
        maybe_auto_request_mic=maybe_auto_request_mic,
        is_reload_pending=lambda: pending_reload,
    )


def _run_appkit_loop(
    *,
    config_path: Path,
    log_path: Path,
    daemon_args: list[str],
    poll_interval_s: float,
) -> int:
    import AppKit  # type: ignore[import-not-found]
    import Foundation  # type: ignore[import-not-found]
    import objc  # type: ignore[import-not-found]

    icons_dir = _bundle_icons_dir()
    loaded_images: dict[str, Any] = {}
    if icons_dir is not None:
        for state, icon_key in STATUS_ICON_KEYS.items():
            icon_file = icons_dir / f"{icon_key}.png"
            if icon_file.exists():
                image = AppKit.NSImage.alloc().initWithContentsOfFile_(str(icon_file))
                if image is not None:
                    image.setSize_(Foundation.NSMakeSize(18.0, 18.0))
                    loaded_images[state] = image

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

    status_bar = AppKit.NSStatusBar.systemStatusBar()
    status_item = status_bar.statusItemWithLength_(AppKit.NSVariableStatusItemLength)

    overlay_hud = overlay.build_default_overlay(appkit=AppKit, foundation=Foundation, objc=objc)
    sound_player = sound.SoundPlayer(appkit=AppKit)

    handle_cell: dict[str, MenuDelegateHandle] = {}

    def _schedule_refresh() -> None:
        handle = handle_cell.get("handle")
        delegate = handle.delegate_ref.get("delegate") if handle is not None else None
        if delegate is not None:
            delegate.performSelectorOnMainThread_withObject_waitUntilDone_("refreshUI:", None, False)

    def _on_daemon_event(payload: dict[str, object]) -> None:
        handle = handle_cell.get("handle")
        if handle is not None:
            handle.on_daemon_event(payload)

    controller = InProcessDaemonController(on_event=_on_daemon_event, daemon_args=daemon_args)

    def _on_permissions_restored() -> None:
        logger.info("TCC + microphone permissions granted; starting dictation daemon")
        controller.reload(permissions_granted=True)
        _schedule_refresh()

    def _on_permissions_lost() -> None:
        logger.warning("TCC/microphone permissions lost; pausing dictation daemon")
        controller.stop()
        _schedule_refresh()

    initial_perms = probe_permissions()
    state_machine = StatusStateMachine(
        permissions=initial_perms,
        on_permissions_restored=_on_permissions_restored,
        on_permissions_lost=_on_permissions_lost,
    )

    handle = create_menu_delegate(
        appkit=_AppKitModules(appkit=AppKit, foundation=Foundation, objc=objc),
        state_machine=state_machine,
        controller=controller,
        status_item=status_item,
        loaded_images=loaded_images,
        config_path=config_path,
        log_path=log_path,
        app=app,
        overlay_hud=overlay_hud,
        sound_player=sound_player,
    )
    handle_cell["handle"] = handle
    delegate = handle.delegate
    app.setDelegate_(delegate)

    def _signal_handler(_signum: int, _frame: Any) -> None:
        # Defer ObjC/controller shutdown to the main NSRunLoop timer instead of
        # invoking ObjC messaging from Python signal-handler context.
        handle_cell["handle"].request_shutdown()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    delegate.refreshUI_(None)
    handle.maybe_auto_request_mic(initial_perms)
    if initial_perms.recording_ready:
        controller.start()

    timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        poll_interval_s, delegate, "pollTimer:", None, True
    )
    try:
        app.run()
    finally:
        timer.invalidate()
        overlay_hud.close()
        sound_player.close()
        controller.stop()
    return 0


def run_status_app(
    *,
    config_path: Path | None = None,
    log_path: Path | None = None,
    daemon_args: list[str] | None = None,
    poll_interval_s: float = 2.0,
) -> int:
    """Launch the native PyObjC AppKit menu-bar application."""
    if sys.platform != "darwin":
        print("Recordian 原生菜单栏应用仅支持 macOS。", file=sys.stderr)
        return 1
    try:
        import AppKit  # noqa: F401  # type: ignore[import-not-found]
        import Foundation  # noqa: F401  # type: ignore[import-not-found]
        import objc  # noqa: F401  # type: ignore[import-not-found]
    except ImportError as exc:
        print(f"无法启动原生菜单栏应用：缺少 PyObjC AppKit/Foundation/objc ({exc})", file=sys.stderr)
        return 1
    return _run_appkit_loop(
        config_path=(config_path or DEFAULT_CONFIG_PATH).expanduser(),
        log_path=(log_path or DEFAULT_LOG_PATH).expanduser(),
        daemon_args=list(daemon_args) if daemon_args else [],
        poll_interval_s=max(0.5, float(poll_interval_s)),
    )
