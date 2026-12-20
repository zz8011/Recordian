"""Privacy-permission probes (ctypes only, no PyObjC), System Settings deep links and connectivity checks."""

from __future__ import annotations

import ctypes
import subprocess
import urllib.error
import urllib.request

# Key → System Settings pane. Keys are the only values `open_privacy_settings` accepts,
# so the URL handed to `open` can never be caller-controlled.
PRIVACY_SETTINGS_URLS = {
    "mic": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "input": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
    "automation": "x-apple.systempreferences:com.apple.preference.security?Privacy_Automation",
}

_MIC_STATUS = {0: "not_determined", 1: "restricted", 2: "denied", 3: "authorized"}


def _framework(name: str) -> ctypes.CDLL:
    return ctypes.CDLL(f"/System/Library/Frameworks/{name}.framework/{name}")


def microphone_authorization_status() -> str:
    """AVCaptureDevice authorization for audio; ``unknown`` when the framework call is unavailable."""
    try:
        objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.objc_msgSend.restype = ctypes.c_uint64
        objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        avfoundation = _framework("AVFoundation")
        media_type = ctypes.c_void_p.in_dll(avfoundation, "AVMediaTypeAudio")
        status = objc.objc_msgSend(
            objc.objc_getClass(b"AVCaptureDevice"),
            objc.sel_registerName(b"authorizationStatusForMediaType:"),
            media_type,
        )
    except (OSError, AttributeError, ValueError):
        return "unknown"
    return _MIC_STATUS.get(int(status), "unknown")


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
