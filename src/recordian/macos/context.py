"""Frontmost-app context for lexicon scope hints on macOS.

Reads ``NSWorkspace.frontmostApplication`` through libobjc (ctypes only, no PyObjC, no permission
prompt, no window title text). A locked screen, a background/SSH session or any framework error
degrades to an empty context.
"""

from __future__ import annotations

import ctypes

from ..lexicon.context import DesktopContext
from . import objc_runtime

_ENCODING_UTF8 = 0x08000100


def frontmost_app_name() -> str:
    # Classes are only registered once their framework is loaded, so link AppKit first.
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
    workspace = objc_runtime.get_class(b"NSWorkspace")
    if not workspace:
        return ""
    space = objc_runtime.send(workspace, b"sharedWorkspace")
    app = objc_runtime.send(space, b"frontmostApplication") if space else None
    name = objc_runtime.send(app, b"localizedName") if app else None
    utf8 = objc_runtime.send(name, b"UTF8String") if name else None
    if not utf8:
        return ""
    return ctypes.string_at(utf8).decode("utf-8", errors="replace").strip()


def probe_darwin_window(*, timeout_s: float = 0.0) -> DesktopContext:
    """Drop-in for :func:`recordian.lexicon.context.probe_hyprland_window`; always fails closed."""
    try:
        return DesktopContext(app_class=frontmost_app_name())
    except Exception:
        return DesktopContext()
