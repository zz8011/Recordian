"""Privacy-permission probes (ctypes only, no PyObjC), System Settings deep links and connectivity checks."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from . import objc_runtime

logger = logging.getLogger(__name__)

# Key → System Settings pane. Keys are the only values `open_privacy_settings` accepts,
# so the URL handed to `open` can never be caller-controlled.
PRIVACY_SETTINGS_URLS = {
    "mic": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "input": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
    "automation": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation",
}

_MIC_STATUS = {0: "not_determined", 1: "restricted", 2: "denied", 3: "authorized"}

# request_microphone_permission() 的三态返回：调用方必须能区分「正在请求中」
# （in-flight，勿误跳系统设置）、「成功发起」与「不可用/异常失败」（须回退+停重试）。
MIC_REQUEST_REQUESTED = "requested"
MIC_REQUEST_IN_PROGRESS = "in_progress"
MIC_REQUEST_UNAVAILABLE = "unavailable"

# In-flight guard: macOS shows the prompt at most once per app, but a burst of
# poll/menu clicks must never stack concurrent requestAccess calls.
_mic_request_lock = threading.Lock()
_mic_request_in_flight = False


def _framework(name: str) -> ctypes.CDLL:
    return ctypes.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


def microphone_authorization_status() -> str:
    """AVCaptureDevice authorization for audio; ``unknown`` when the framework call is unavailable."""
    try:
        media_type = ctypes.c_void_p.in_dll(_framework("AVFoundation"), "AVMediaTypeAudio")
        device_class = objc_runtime.get_class(b"AVCaptureDevice")
        if not device_class:
            return "unknown"
        status = objc_runtime.send_integer(
            device_class, b"authorizationStatusForMediaType:", (ctypes.c_void_p, media_type)
        )
    except (OSError, AttributeError, ValueError):
        return "unknown"
    return _MIC_STATUS.get(int(status), "unknown")


def request_microphone_permission(callback: Callable[[str], None] | None = None) -> str:
    """Trigger the native macOS microphone prompt via ``requestAccessForMediaType:completionHandler:``.

    The system settings microphone list cannot accept drag-and-drop apps; the app must
    call this once while status is ``not_determined``. Returns a tristate string so callers
    can distinguish ``MIC_REQUEST_REQUESTED`` (prompt shown) / ``MIC_REQUEST_IN_PROGRESS``
    (already asking — never fall back to settings or double-prompt) / ``MIC_REQUEST_UNAVAILABLE``
    (missing ``pyobjc-framework-AVFoundation`` or call failure — log + fallback + stop retrying).

    The completion handler fires on an arbitrary background queue — callers that touch
    UI must dispatch back to the main thread themselves.
    """
    global _mic_request_in_flight
    if sys.platform != "darwin":
        return MIC_REQUEST_UNAVAILABLE
    try:
        import AVFoundation  # type: ignore[import-not-found]
    except ImportError:
        # 静默失败会让菜单「请求麦克风权限」变成死按钮（App 卡死在
        # permission_needed）：必须留下可诊断的告警日志。
        logger.warning(
            "缺少 pyobjc-framework-AVFoundation，无法弹出麦克风授权框："
            "请在 macOS venv 中安装 macOS 依赖（uv pip install -e '.[macos]'）"
        )
        return MIC_REQUEST_UNAVAILABLE
    with _mic_request_lock:
        if _mic_request_in_flight:
            return MIC_REQUEST_IN_PROGRESS
        _mic_request_in_flight = True

    def _done(granted: Any) -> None:
        global _mic_request_in_flight
        try:
            status = microphone_authorization_status()
            if callback is not None:
                callback("authorized" if bool(granted) and status == "authorized" else status)
        finally:
            with _mic_request_lock:
                _mic_request_in_flight = False

    try:
        AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_("soun", _done)
    except Exception as exc:  # noqa: BLE001 - a failed prompt must not crash the menu-bar app
        logger.warning("麦克风授权弹窗调用失败：%s", exc)
        with _mic_request_lock:
            _mic_request_in_flight = False
        return MIC_REQUEST_UNAVAILABLE
    return MIC_REQUEST_REQUESTED


def accessibility_trusted() -> bool:
    try:
        app_services = _framework("ApplicationServices")
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(app_services.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return False


def input_monitoring_trusted() -> bool:
    try:
        core_graphics = _framework("CoreGraphics")
        core_graphics.CGPreflightListenEventAccess.restype = ctypes.c_bool
        return bool(core_graphics.CGPreflightListenEventAccess())
    except (OSError, AttributeError):
        return False


def open_privacy_settings(kind: str) -> bool:
    if kind not in PRIVACY_SETTINGS_URLS:
        raise ValueError(f"unknown privacy pane: {kind}")
    return subprocess.run(["open", PRIVACY_SETTINGS_URLS[kind]], check=False).returncode == 0


def probe_endpoint(endpoint: str, *, timeout_s: float = 3.0) -> tuple[bool, int | None, str]:
    """GET ``<endpoint>/v1/models``; returns ``(ok, status, detail)``."""
    base = endpoint.strip().rstrip("/")
    if not base:
        return False, None, "empty endpoint"
    try:
        with urllib.request.urlopen(f"{base}/v1/models", timeout=timeout_s) as response:
            return True, response.status, "ok"
    except urllib.error.HTTPError as exc:
        # Any HTTP answer proves the service is reachable (401 simply means auth is configured).
        return True, exc.code, f"http_{exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, None, str(getattr(exc, "reason", exc))
