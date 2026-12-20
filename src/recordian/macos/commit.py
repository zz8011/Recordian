"""Pasteboard commit: save the user's clipboard, paste with ⌘V, restore it losslessly."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import time

from ..linux_commit import CommitError, CommitResult, TextCommitter
from .permissions import accessibility_trusted

logger = logging.getLogger(__name__)

BACKEND = "macos-pasteboard"
_NO_ACCESSIBILITY = (
    "未授予辅助功能权限：Recordian 无法模拟 ⌘V。请在「系统设置 → 隐私与安全性 → 辅助功能」中"
    "允许运行 Recordian 的终端或应用，或运行 `recordian-macos check --open accessibility`"
)

_VK_ANSI_V = 9
_VK_COMMAND = 55
_COMMAND_FLAG = 1 << 20
# Apps read the pasteboard while handling the ⌘V event; restoring earlier can leave them with the old text.
_PASTE_SETTLE_S = 0.15


def read_clipboard_text() -> str | None:
    """Current plain-text clipboard, or ``None`` when it is not text / unreadable."""
    proc = subprocess.run(["pbpaste"], capture_output=True, check=False, timeout=5)
    if proc.returncode != 0:
        return None
    try:
        return proc.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return None


def write_clipboard_text(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=5)


def _load_core_graphics() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    return cg, cf


def _post_key(cg: ctypes.CDLL, cf: ctypes.CDLL, key: int, down: bool, *, flags: int = 0) -> None:
    event = cg.CGEventCreateKeyboardEvent(None, key, down)
    cg.CGEventSetFlags(event, flags)
    cg.CGEventPost(0, event)  # kCGHIDEventTap: delivered to the frontmost app
    cf.CFRelease(event)


def press_command_v() -> None:
    """Post a real ⌘V chord through CoreGraphics."""
    if not accessibility_trusted():
        raise CommitError(_NO_ACCESSIBILITY)
    cg, cf = _load_core_graphics()
    for key, down in (
        (_VK_COMMAND, True),
        (_VK_ANSI_V, True),
        (_VK_ANSI_V, False),
        (_VK_COMMAND, False),
    ):
        _post_key(cg, cf, key, down, flags=_COMMAND_FLAG)


class NonTextClipboardWithoutSnapshot(CommitError):
    """Raised instead of destroying a non-text clipboard that cannot be snapshotted."""


def snapshot_pasteboard() -> list[list[tuple[str, bytes | None]]] | None:
    """Every item with every flavour's raw data, or ``None`` when AppKit is unavailable.

    ``None`` data is a promised type its owner never materialised; it cannot be restored.
    """
    try:
        from AppKit import NSPasteboard
    except ImportError:
        return None
    board = NSPasteboard.generalPasteboard()
    return [
        [(str(flavour), item.dataForType_(flavour)) for flavour in item.types()] for item in board.pasteboardItems()
    ]


def pasteboard_change_count() -> int | None:
    try:
        from AppKit import NSPasteboard
    except ImportError:
        return None
    return int(NSPasteboard.generalPasteboard().changeCount())


def clipboard_holds_plain_text() -> bool:
    """True when the pasteboard offers plain text or is empty (ctypes only: used when AppKit is absent)."""
    try:
        # Link AppKit first: Objective-C classes only register once their framework is loaded.
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.CDLL("/usr/lib/libobjc.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        def send(selector: bytes, receiver: int, *arguments: tuple[type, object]) -> int | None:
            # The ABI is declared per call: an undeclared Python int is passed as 32 bits and truncates
            # a pointer, which turns the next message into a crash. Results are pointers or NULL.
            objc.objc_msgSend.restype = ctypes.c_void_p
            objc.objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p, *(kind for kind, _ in arguments)]
            result = objc.objc_msgSend(receiver, objc.sel_registerName(selector), *(value for _, value in arguments))
            return int(result) if result is not None else None

        board = send(b"generalPasteboard", objc.objc_getClass(b"NSPasteboard"))
        flavour = send(
            b"stringWithUTF8String:", objc.objc_getClass(b"NSString"), (ctypes.c_char_p, b"public.utf8-plain-text")
        )
        if send(b"stringForType:", board, (ctypes.c_void_p, flavour)):
            return True
        # No plain text: only an empty pasteboard (no types array, or a NULL count of 0) is safe to overwrite.
        return not send(b"count", send(b"types", board) or 0)
    except (OSError, AttributeError, ValueError, TypeError):
        return True


def _restore_pasteboard(snapshot: list[list[tuple[str, bytes | None]]]) -> bool:
    """Put the snapshot back and confirm it reads back identical.

    Data is handed to the pasteboard server (owner ``None``, as ``pbcopy`` does) so nothing depends
    on an Objective-C object outliving this call. ``addTypes:owner:`` inserts at the head, so items
    are written in reverse to keep their order.
    """
    from AppKit import NSPasteboard

    board = NSPasteboard.generalPasteboard()
    board.clearContents()
    for flavours in reversed(snapshot):
        materialised = [(flavour, data) for flavour, data in flavours if data is not None]
        if not materialised:
            continue
        if not board.addTypes_owner_([flavour for flavour, _ in materialised], None):
            return False
        for flavour, data in materialised:
            if not board.setData_forType_(data, flavour):
                return False
    return snapshot_pasteboard() == snapshot


def paste_with_clipboard_restore(text: str, *, settle_s: float = _PASTE_SETTLE_S) -> str:
    """Paste *text* and give the clipboard back. Returns the restore outcome.

    The clipboard is only rewritten when its change counter still matches the value read right
    after our own write: if another app copied something in between, that newer content is left alone.
    """
    snapshot = snapshot_pasteboard()
    if snapshot is None and not clipboard_holds_plain_text():
        raise NonTextClipboardWithoutSnapshot(
            "剪贴板当前不是纯文本且无法快照（缺少 PyObjC）：为避免破坏原内容，已取消上屏。"
            "请安装 pynput/PyObjC 后重试，或先复制一段文本"
        )
    saved = read_clipboard_text()
    write_clipboard_text(text)
    try:
        written_count = pasteboard_change_count()
        press_command_v()
        time.sleep(settle_s)
    finally:
        if snapshot is not None:
            if pasteboard_change_count() != written_count:
                outcome = "clipboard_kept_external_change"
            elif saved == text:
                outcome = "clipboard_unchanged"
            else:
                outcome = "clipboard_restored" if _restore_pasteboard(snapshot) else "clipboard_restore_mismatch"
        elif saved == text:
            outcome = "clipboard_unchanged"
        elif read_clipboard_text() == text:
            write_clipboard_text(saved)
            outcome = "clipboard_restored" if read_clipboard_text() == saved else "clipboard_restore_mismatch"
        else:
            outcome = "clipboard_kept_external_change"
    return outcome


class MacPasteboardCommitter(TextCommitter):
    backend_name = BACKEND

    def commit(self, text: str) -> CommitResult:
        if not text:
            return CommitResult(backend=BACKEND, committed=True, detail="empty")
        try:
            outcome = paste_with_clipboard_restore(text)
        except (CommitError, OSError, subprocess.SubprocessError) as exc:
            return CommitResult(backend=BACKEND, committed=False, detail=str(exc))
        return CommitResult(backend=BACKEND, committed=True, detail=f"paste:cmd+v;{outcome}")

    def send_enter(self) -> CommitResult:
        if not accessibility_trusted():
            raise CommitError(_NO_ACCESSIBILITY)
        cg, cf = _load_core_graphics()
        for down in (True, False):
            _post_key(cg, cf, 36, down)  # kVK_Return
        return CommitResult(backend=BACKEND, committed=True, detail="hard_enter_sent")
