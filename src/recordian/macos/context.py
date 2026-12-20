"""Frontmost-app context for lexicon scope hints on macOS.

Reads ``NSWorkspace.frontmostApplication`` through libobjc (ctypes only, no PyObjC, no permission
prompt, no window title text). A locked screen, a background/SSH session or any framework error
degrades to an empty context.
"""

from __future__ import annotations

import ctypes

from ..lexicon.context import DesktopContext

_ENCODING_UTF8 = 0x08000100


def frontmost_app_name() -> str:
    # Classes are only registered once their framework is loaded, so link AppKit first.
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.objc_msgSend.restype = ctypes.c_void_p
    objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    workspace = objc.objc_getClass(b"NSWorkspace")
    app = objc.objc_msgSend(
        objc.objc_msgSend(workspace, objc.sel_registerName(b"sharedWorkspace")),
        objc.sel_registerName(b"frontmostApplication"),
    )
    if not app:
        return ""
    name = objc.objc_msgSend(app, objc.sel_registerName(b"localizedName"))
    if not name:
        return ""
    return ctypes.string_at(objc.objc_msgSend(name, objc.sel_registerName(b"UTF8String"))).decode(
        "utf-8", errors="replace"
    ).strip()


def probe_darwin_window(*, timeout_s: float = 0.0) -> DesktopContext:
    """Drop-in for :func:`recordian.lexicon.context.probe_hyprland_window`; always fails closed."""
    try:
        return DesktopContext(app_class=frontmost_app_name())
    except Exception:
        return DesktopContext()
