"""A movable, resizable floating card for streaming Agent replies."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

try:
    import tkinter as tk
except ImportError:  # pragma: no cover - headless environments without Tk
    tk = None  # type: ignore[assignment]

from .deskflow_active_screen import CoordinateMapper, MonitorGeometry

_TclError: type[Exception] = tk.TclError if tk is not None else RuntimeError

FINISHED = {"completed", "failed", "cancelled", "interrupted"}
HIDE_AFTER_MS = 20000
MAX_REPLY = 60000


def card_content(task: dict, agent_name: str) -> tuple[str, str, str]:
    status = str(task.get("status", ""))
    activity = str(task.get("activity", "")).strip()
    reply = str(task.get("reply", ""))[:MAX_REPLY]
    if status == "completed":
        return f"{agent_name} · 已完成", reply or "任务已完成，Hermes 没有返回文字。", "#bfe6a0"
    if status == "failed":
        return f"{agent_name} · 任务未完成", str(task.get("error") or "请查看任务面板。"), "#ffb5a8"
    if status in {"cancelled", "interrupted"}:
        return f"{agent_name} · 已停止", str(task.get("error") or "任务已停止。"), "#ffd79b"
    return f"{agent_name} · 正在回复", reply or activity or "正在连接 Hermes…", "#d5eaa1"


def active_monitor_geometry() -> tuple[int, int, int, int, float] | None:
    """Use compositor logical coordinates; do not switch monitors or focus."""
    try:
        from .wayland_desktop import desktop_query

        monitors = desktop_query("monitors")
        active = desktop_query("activewindow")
        monitor = next((m for m in monitors if m.get("id") == active.get("monitor")), None)
        if monitor is None:
            monitor = next(m for m in monitors if m.get("focused"))
        scale = float(monitor.get("scale") or 1)
        return (
            int(monitor["x"]),
            int(monitor["y"]),
            round(int(monitor["width"]) / scale),
            round(int(monitor["height"]) / scale),
            scale,
        )
    except (OSError, ValueError, KeyError, StopIteration, TypeError):
        return None


class AgentResponseOverlay:
    def __init__(self, root: tk.Tk) -> None:
        if tk is None:
            raise RuntimeError("tkinter is unavailable in this environment")
        self.root = root
        self.task_id = ""
        self.current_status = ""
        self.dismissed_id = ""
        self._dismissed_ids: dict[str, None] = {}
        self._user_moved = False
        self.last_body = ""
        self.hide_job: str | None = None
        self._drag_origin: tuple[int, int, int, int] | None = None
        self._resize_origin: tuple[int, int, int, int] | None = None
        self._desired_position: tuple[int, int] | None = None
        self._scale = 1.0
        self.window = tk.Toplevel(root, class_="RecordianAgentFeedback")
        self.window.withdraw()
        self.window.title("Recordian Agent Feedback")
        self.window.resizable(True, True)
        self.window.configure(background="#202521", highlightbackground="#8da56d", highlightthickness=1)
        try:
            # Utility windows float under Hyprland, but still receive real
            # pointer events and can be moved/resized by the user.
            self.window.wm_attributes("-type", "utility")
        except _TclError:
            pass
        self.window.focusmodel("passive")

        self.frame = tk.Frame(self.window, background="#202521", padx=18, pady=14)
        frame = self.frame
        frame.pack(fill="both", expand=True)
        self.header = tk.Frame(frame, background="#202521", cursor="fleur")
        self.header.pack(fill="x")
        self.heading = tk.Label(
            self.header,
            text="",
            background="#202521",
            foreground="#d5eaa1",
            font=("Noto Sans CJK SC", 15, "bold"),
            anchor="w",
            cursor="fleur",
        )
        self.heading.pack(side="left", fill="x", expand=True)
        self.close_button = tk.Button(
            self.header,
            text="×",
            command=self._dismiss,
            takefocus=False,
            background="#394039",
            foreground="#f0f2eb",
            activebackground="#526052",
            activeforeground="#ffffff",
            borderwidth=0,
            font=("Sans", 15),
            cursor="hand2",
        )
        self.close_button.pack(side="right", padx=(10, 0))
        self.hint = tk.Label(
            frame,
            text="拖动标题移动 · 拖动右下角缩放 · 点击 × 关闭",
            background="#202521",
            foreground="#aeb9a8",
            font=("Noto Sans CJK SC", 10),
            anchor="w",
        )
        self.hint.pack(fill="x", pady=(2, 10))
        body_frame = tk.Frame(frame, background="#202521")
        body_frame.pack(fill="both", expand=True)
        self.body = tk.Text(
            body_frame,
            wrap="word",
            background="#202521",
            foreground="#f0f2eb",
            insertbackground="#f0f2eb",
            borderwidth=0,
            highlightthickness=0,
            font=("Noto Sans CJK SC", 12),
            cursor="hand2",
            state="disabled",
            width=1,
            height=1,
            spacing2=4,
            spacing3=7,
        )
        self.body.pack(side="left", fill="both", expand=True)
        self.scroll = tk.Scrollbar(body_frame, orient="vertical", command=self.body.yview)
        self.scroll.pack(side="right", fill="y")
        self.body.configure(yscrollcommand=self.scroll.set)
        self.footer = tk.Frame(frame, background="#202521")
        self.footer.pack(fill="x", side="bottom", before=body_frame, pady=(8, 0))
        self.grip = tk.Label(
            self.footer,
            text="◢",
            background="#202521",
            foreground="#aeb9a8",
            font=("Sans", 15),
            cursor="bottom_right_corner",
        )
        self.grip.pack(side="right")
        for widget in (self.header, self.heading):
            widget.bind("<ButtonPress-1>", self._begin_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._end_interaction)
        self.grip.bind("<ButtonPress-1>", self._begin_resize)
        self.grip.bind("<B1-Motion>", self._resize)
        self.grip.bind("<ButtonRelease-1>", self._end_interaction)
        for target in (self.window, frame, self.body, self.scroll):
            target.bind("<MouseWheel>", self._extend_hide, add="+")
            target.bind("<Button-4>", self._extend_hide, add="+")
            target.bind("<Button-5>", self._extend_hide, add="+")

    def _place(self) -> None:
        monitor = active_monitor_geometry()
        if monitor is None:
            monitor = (0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight(), 1.0)
        mx, my, mw, mh, scale = monitor
        self._scale = scale
        self._scale_widgets(scale)
        width = min(700, max(320, mw - 64))
        height = min(410, max(220, mh - 110))
        x = mx + mw - width - 28
        y = my + 48
        self._desired_position = (x, y)
        self.window.minsize(round(420 * scale), round(250 * scale))
        # Tk's XWayland geometry is in physical pixels. Hyprland's monitor
        # coordinates are logical, so scale the size and local position.
        self.window.geometry(
            f"{round(width * scale)}x{round(height * scale)}+{round((x - mx) * scale)}+{round((y - my) * scale)}"
        )

    def _scale_widgets(self, scale: float) -> None:
        """Tk runs in physical XWayland pixels on a scaled display."""

        def px(size: int) -> int:
            return max(1, round(size * scale))

        self.frame.configure(padx=px(18), pady=px(14))
        self.heading.configure(font=("Noto Sans CJK SC", px(15), "bold"))
        self.close_button.configure(font=("Sans", px(15)), padx=px(9), pady=px(1))
        self.close_button.pack_configure(padx=(px(10), 0))
        self.hint.configure(font=("Noto Sans CJK SC", px(10)))
        self.hint.pack_configure(pady=(px(2), px(10)))
        self.body.configure(font=("Noto Sans CJK SC", px(12)), spacing2=px(4), spacing3=px(7))
        self.scroll.configure(width=px(12))
        self.footer.pack_configure(pady=(px(8), 0))
        self.grip.configure(font=("Sans", px(15)), padx=px(6), pady=px(3))

    def _place_with_compositor(self) -> None:
        if self._desired_position is None or not self.window.winfo_viewable():
            return
        try:
            from .wayland_desktop import desktop_query

            client = next(
                c
                for c in desktop_query("clients")
                if c.get("class") == "RecordianAgentFeedback" and c.get("pid") == os.getpid()
            )
            x, y = self._desired_position
            selector = json.dumps("address:" + client["address"])
            lua = (
                f"hl.dispatch(hl.dsp.window.move({{x={x},y={y},relative=false,window={selector}}}));"
                f'return hl.dispatch(hl.dsp.window.alter_zorder({{mode="top",window={selector}}}))'
            )
            subprocess.run(["hyprctl", "eval", lua], capture_output=True, text=True, timeout=0.6, check=False)
        except (OSError, ValueError, KeyError, StopIteration, subprocess.SubprocessError):
            pass

    def _cancel_hide(self) -> None:
        if self.hide_job is not None:
            self.root.after_cancel(self.hide_job)
            self.hide_job = None

    def _dismiss(self, event=None) -> None:  # noqa: ANN001
        self.dismissed_id = self.task_id
        if self.task_id:
            dismissed_ids = getattr(self, "_dismissed_ids", None)
            if dismissed_ids is None:
                dismissed_ids = {}
                self._dismissed_ids = dismissed_ids
            dismissed_ids[self.task_id] = None
            while len(dismissed_ids) > 256:
                dismissed_ids.pop(next(iter(dismissed_ids)))
        self.hide()

    def _begin_drag(self, event) -> None:  # noqa: ANN001
        self._drag_origin = (event.x_root, event.y_root, self.window.winfo_x(), self.window.winfo_y())
        self._cancel_hide()

    def _drag(self, event) -> None:  # noqa: ANN001
        if self._drag_origin is None:
            return
        px, py, wx, wy = self._drag_origin
        x, y = wx + event.x_root - px, wy + event.y_root - py
        self._user_moved = True
        self.window.geometry(f"{x:+d}{y:+d}")

    def _begin_resize(self, event) -> None:  # noqa: ANN001
        self._resize_origin = (event.x_root, event.y_root, self.window.winfo_width(), self.window.winfo_height())
        self._cancel_hide()

    def _resize(self, event) -> None:  # noqa: ANN001
        if self._resize_origin is None:
            return
        px, py, width, height = self._resize_origin
        width = max(round(420 * self._scale), width + event.x_root - px)
        height = max(round(250 * self._scale), height + event.y_root - py)
        self.window.geometry(f"{width}x{height}")

    def _end_interaction(self, event=None) -> None:  # noqa: ANN001
        self._drag_origin = None
        self._resize_origin = None
        self._extend_hide()

    def _extend_hide(self, event=None) -> None:  # noqa: ANN001
        if self.current_status in FINISHED and self.window.winfo_viewable():
            self._cancel_hide()
            self.hide_job = self.root.after(HIDE_AFTER_MS, self.hide)

    def hide(self) -> None:
        self._cancel_hide()
        self.window.withdraw()

    def show_task(self, task: dict, agent_name: str) -> None:
        ident = str(task.get("id", ""))
        if not ident:
            return
        dismissed_ids = getattr(self, "_dismissed_ids", None)
        if ident == self.dismissed_id or (dismissed_ids is not None and ident in dismissed_ids):
            return
        if ident != self.task_id:
            self.task_id = ident
            self.dismissed_id = ""
            self.last_body = ""
            if not getattr(self, "_user_moved", False):
                self._place()
        self.current_status = str(task.get("status", ""))
        self._cancel_hide()
        title, body, color = card_content(task, agent_name)
        self.heading.configure(text=title, foreground=color)
        if body != self.last_body:
            at_bottom = self.body.yview()[1] >= 0.98
            old_top = self.body.yview()[0]
            self.body.configure(state="normal")
            self.body.delete("1.0", "end")
            self.body.insert("1.0", body)
            self.body.configure(state="disabled")
            if at_bottom:
                self.body.see("end")
            else:
                self.body.yview_moveto(old_top)
            self.last_body = body
        if not self.window.winfo_viewable():
            self.window.deiconify()
            # Tk drops the alpha value set while withdrawn on XWayland.
            self.window.attributes("-alpha", 0.92)
            self.window.attributes("-topmost", True)
            if not getattr(self, "_user_moved", False):
                self.root.after(100, self._place_with_compositor)
        if self.current_status in FINISHED:
            self._extend_hide()

    def close(self) -> None:
        self._cancel_hide()
        self.window.destroy()


# ---------------------------------------------------------------------------
# Click-through visual annotation overlay (reuses registered "Recordian Overlay")
# ---------------------------------------------------------------------------

# Reusing this exact compositor window class and title keeps float / no_focus /
# no_shadow / no_anim rules intact without modifying ~/.config/hypr/.
OVERLAY_WINDOW_CLASS = "Recordian Overlay"
OVERLAY_WINDOW_TITLE = "Recordian Overlay"
ANNOTATION_KINDS = frozenset({"box", "arrow", "badge"})
DEFAULT_ANNOTATION_TTL_MS = 8000
TRANSPARENT_KEY_COLOR = "#010203"
_X11_SHAPE_BOUNDING = 0
_X11_SHAPE_INPUT = 2
_X11_SHAPE_SET = 0
_X11_UNSORTED = 0


def format_overlay_geometry(monitor: MonitorGeometry) -> str:
    """Format Tk geometry using logical dimensions and signed logical offsets.

    Uses ``{x:+d}{y:+d}`` so negative multi-monitor offsets render as ``-1920``
    instead of ``+-1920`` (which raises ``TclError``).
    """
    w = max(1, round(monitor.logical_width))
    h = max(1, round(monitor.logical_height))
    x = int(monitor.x)
    y = int(monitor.y)
    return f"{w}x{h}{x:+d}{y:+d}"


def configure_x11_shape_functions(x11: Any, xext: Any) -> None:
    """Declare strict 64-bit ctypes signatures for X11/XShape calls."""
    import ctypes

    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XFlush.argtypes = [ctypes.c_void_p]
    x11.XFlush.restype = ctypes.c_int
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.restype = ctypes.c_int
    xext.XShapeCombineRectangles.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    xext.XShapeCombineRectangles.restype = None


def compute_annotation_bounding_rects(
    commands: Sequence[dict[str, Any]],
    *,
    stroke_px: int = 4,
) -> list[tuple[int, int, int, int]]:
    """Compute compact ``(x, y, w, h)`` bounding rectangles for XShape clipping.

    Clips the overlay window's visual bounding shape down to the drawn outlines
    and badges so no opaque/dark full-screen backdrop is ever visible on X11 or
    XWayland compositors lacking ``-transparentcolor``.
    """
    rects: list[tuple[int, int, int, int]] = []
    t = max(2, int(stroke_px))
    for cmd in commands:
        kind = cmd.get("kind")
        x = int(round(float(cmd.get("x", 0.0))))
        y = int(round(float(cmd.get("y", 0.0))))
        if kind == "box":
            w = max(t, int(round(float(cmd.get("width", 0.0)))))
            h = max(t, int(round(float(cmd.get("height", 0.0)))))
            rects.append((x - t, y - t, w + 2 * t, t * 2))
            rects.append((x - t, y + h - t, w + 2 * t, t * 2))
            rects.append((x - t, y, t * 2, h))
            rects.append((x + w - t, y, t * 2, h))
            if cmd.get("label"):
                label_w = max(48, len(str(cmd["label"])) * 14 + 12)
                rects.append((max(0, x), max(0, y - 30), label_w, 28))
        elif kind == "arrow":
            x2 = int(round(float(cmd.get("x2", x))))
            y2 = int(round(float(cmd.get("y2", y))))
            min_x = max(0, min(x, x2) - 10)
            min_y = max(0, min(y, y2) - 10)
            max_x = max(x, x2) + 10
            max_y = max(y, y2) + 10
            rects.append((min_x, min_y, max(8, max_x - min_x), max(8, max_y - min_y)))
            if cmd.get("label"):
                label_w = max(48, len(str(cmd["label"])) * 14 + 12)
                rects.append((max(0, x - label_w // 2), max(0, y - 30), label_w, 26))
        elif kind == "badge":
            r = 16
            rects.append((max(0, x - r), max(0, y - r), r * 2, r * 2))
    return rects


@dataclass(frozen=True, slots=True)
class AnnotationItem:
    """One visual annotation primitive in normalized ``[0, 1]`` monitor space."""

    kind: str  # "box" | "arrow" | "badge"
    x: float
    y: float
    width: float = 0.0
    height: float = 0.0
    x2: float | None = None
    y2: float | None = None
    label: str = ""
    step: int | None = None
    color: str = "#9be564"

    def __post_init__(self) -> None:
        if self.kind not in ANNOTATION_KINDS:
            raise ValueError(f"unsupported annotation kind: {self.kind!r}")


class AnnotationOverlayState:
    """Headless state machine for click-through, no-focus monitor annotations."""

    window_class: str = OVERLAY_WINDOW_CLASS
    window_title: str = OVERLAY_WINDOW_TITLE
    no_focus: bool = True
    click_through: bool = True

    def __init__(self, *, default_ttl_ms: int = DEFAULT_ANNOTATION_TTL_MS) -> None:
        self._lock = threading.RLock()
        self.default_ttl_ms = max(100, int(default_ttl_ms))
        self.items: tuple[AnnotationItem, ...] = ()
        self.monitor_name: str = ""
        self.visible: bool = False
        self.suppressed_for_capture: bool = False
        self._was_visible_before_capture: bool = False
        self.fade_deadline_ms: float | None = None
        self.last_clear_reason: str = ""
        self.capture_hide_count: int = 0
        self.capture_restore_count: int = 0
        self._sync_callbacks: list[Callable[[], Any]] = []

    def add_sync_callback(self, callback: Callable[[], Any]) -> None:
        """Register a listener invoked whenever annotation visibility or items change."""
        with self._lock:
            if callback not in self._sync_callbacks:
                self._sync_callbacks.append(callback)

    def remove_sync_callback(self, callback: Callable[[], Any]) -> None:
        with self._lock:
            if callback in self._sync_callbacks:
                self._sync_callbacks.remove(callback)

    def _notify_sync(self) -> None:
        with self._lock:
            callbacks = list(self._sync_callbacks)
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _now_ms(now_ms: float | None) -> float:
        return time.monotonic() * 1000.0 if now_ms is None else float(now_ms)

    def set_annotations(
        self,
        items: Sequence[AnnotationItem],
        *,
        monitor_name: str = "",
        ttl_ms: int | None = None,
        now_ms: float | None = None,
    ) -> None:
        with self._lock:
            self.items = tuple(items)
            self.monitor_name = str(monitor_name or "")
            effective_ttl = self.default_ttl_ms if ttl_ms is None else max(0, int(ttl_ms))
            self.visible = bool(self.items) and not self.suppressed_for_capture
            self._was_visible_before_capture = bool(self.items)
            self.last_clear_reason = ""
            if self.items and effective_ttl > 0:
                self.fade_deadline_ms = self._now_ms(now_ms) + effective_ttl
            else:
                self.fade_deadline_ms = None
        self._notify_sync()

    def suspend_for_capture(self) -> bool:
        """Hide annotations before ``grim`` capture to prevent visual echo."""
        with self._lock:
            self.capture_hide_count += 1
            if self.suppressed_for_capture:
                return False
            self._was_visible_before_capture = self.visible
            self.suppressed_for_capture = True
            self.visible = False
        self._notify_sync()
        return True

    def restore_after_capture(self, *, now_ms: float | None = None) -> bool:
        """Restore annotations after capture unless cleared or expired."""
        expired = False
        with self._lock:
            self.capture_restore_count += 1
            if not self.suppressed_for_capture:
                return self.visible
            self.suppressed_for_capture = False
            if not self.items:
                self.visible = False
                restored = False
            elif self.fade_deadline_ms is not None and self._now_ms(now_ms) >= self.fade_deadline_ms:
                expired = True
                restored = False
            else:
                self.visible = self._was_visible_before_capture
                restored = self.visible
        if expired:
            self.clear(reason="expired")
            return False
        self._notify_sync()
        return restored

    @contextmanager
    def capture_guard(self, *, on_sync: Any | None = None, now_ms: float | None = None) -> Iterator[None]:
        """Context manager ensuring overlay is hidden during screen capture."""
        self.suspend_for_capture()
        if on_sync is not None:
            on_sync()
        try:
            yield
        finally:
            self.restore_after_capture(now_ms=now_ms)
            if on_sync is not None:
                on_sync()

    def tick(self, *, now_ms: float | None = None) -> bool:
        """Auto-fade expired annotations. Returns True if cleared."""
        with self._lock:
            should_clear = self.fade_deadline_ms is not None and self._now_ms(now_ms) >= self.fade_deadline_ms
        if should_clear:
            self.clear(reason="expired")
            return True
        return False

    def clear(self, *, reason: str = "manual") -> None:
        with self._lock:
            self.items = ()
            self.visible = False
            self._was_visible_before_capture = False
            self.fade_deadline_ms = None
            self.last_clear_reason = reason
        self._notify_sync()

    def emergency_clear(self) -> None:
        """Immediately wipe all annotations on physical kill-switch trigger."""
        with self._lock:
            self.suppressed_for_capture = False
        self.clear(reason="emergency_stop")

    def export_snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot for cross-process UI rendering."""
        with self._lock:
            return {
                "visible": bool(self.visible and not self.suppressed_for_capture),
                "suppressed_for_capture": bool(self.suppressed_for_capture),
                "monitor_name": self.monitor_name,
                "reason": self.last_clear_reason,
                "items": [
                    {
                        "kind": item.kind,
                        "x": item.x,
                        "y": item.y,
                        "width": item.width,
                        "height": item.height,
                        "x2": item.x2,
                        "y2": item.y2,
                        "label": item.label,
                        "step": item.step,
                        "color": item.color,
                    }
                    for item in self.items
                ],
            }

    def to_render_commands(self, mapper: CoordinateMapper) -> list[dict[str, Any]]:
        """Project active normalized annotations into monitor-local logical coords."""
        with self._lock:
            if not self.visible or self.suppressed_for_capture:
                return []
            items_snapshot = self.items
        commands: list[dict[str, Any]] = []
        for item in items_snapshot:
            lx, ly = mapper.norm_to_local_logical(item.x, item.y)
            cmd: dict[str, Any] = {
                "kind": item.kind,
                "x": lx,
                "y": ly,
                "label": item.label,
                "step": item.step,
                "color": item.color,
            }
            if item.kind == "box":
                cmd["width"] = max(0.0, item.width) * mapper.monitor.logical_width
                cmd["height"] = max(0.0, item.height) * mapper.monitor.logical_height
            elif item.kind == "arrow":
                tx = item.x if item.x2 is None else item.x2
                ty = item.y if item.y2 is None else item.y2
                lx2, ly2 = mapper.norm_to_local_logical(tx, ty)
                cmd["x2"] = lx2
                cmd["y2"] = ly2
            commands.append(cmd)
        return commands


class ClickThroughAnnotationOverlay:
    """Thin Tkinter wrapper rendering ``AnnotationOverlayState`` as ``Recordian Overlay``.

    Note: On Hyprland, compositor-level ``no_focus`` / ``no_initial_focus`` /
    ``float`` / ``no_shadow`` rules are registered for ``class="^Recordian Overlay$"``
    and ``title="^Recordian Overlay$"``. We keep the window managed (no
    ``overrideredirect(True)``) so compositor rules keep applying, and clip empty
    canvas pixels via XShape ``ShapeBounding`` (or ``-transparentcolor``) so no
    dark full-screen curtain ever covers the desktop or conflicts with
    ``WaveformRenderer``.
    """

    def __init__(
        self,
        root: tk.Tk,
        *,
        state: AnnotationOverlayState | None = None,
        on_visibility_change: Callable[[bool], Any] | None = None,
    ) -> None:
        if tk is None:
            raise RuntimeError("tkinter is unavailable in this environment")
        self.root = root
        self.state = state or AnnotationOverlayState()
        self._on_visibility_change = on_visibility_change
        self._last_mapper: CoordinateMapper | None = None
        self._syncing = False
        self._closed = False
        self._ui_thread_id = threading.get_ident()
        self._ui_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._has_colorkey_transparency = False
        self._transparency_fallback_hidden = False
        self.window = tk.Toplevel(root, class_=OVERLAY_WINDOW_CLASS)
        self.window.withdraw()
        self.window.title(OVERLAY_WINDOW_TITLE)
        self.window.configure(background=TRANSPARENT_KEY_COLOR)
        try:
            # Keep window managed (no overrideredirect) so Hyprland rules apply.
            self.window.wm_attributes("-type", "utility")
        except _TclError:
            pass
        self.window.focusmodel("passive")
        self.canvas = tk.Canvas(
            self.window,
            highlightthickness=0,
            borderwidth=0,
            takefocus=0,
            bg=TRANSPARENT_KEY_COLOR,
        )
        self.canvas.pack(fill="both", expand=True)
        try:
            self.window.attributes("-topmost", True)
        except _TclError:
            pass
        try:
            self.window.attributes("-transparentcolor", TRANSPARENT_KEY_COLOR)
            self._has_colorkey_transparency = True
        except _TclError:
            self._has_colorkey_transparency = False
        self._x11_shape_supported = self._apply_x11_shape_masks()
        self.state.add_sync_callback(self._on_state_sync)

    @property
    def transparency_available(self) -> bool:
        return bool(self._has_colorkey_transparency or getattr(self, "_x11_shape_supported", False))

    def _is_ui_thread(self) -> bool:
        ui_tid = getattr(self, "_ui_thread_id", None)
        return ui_tid is None or threading.get_ident() == ui_tid

    def _dispatch_ui(self, fn: Callable[[], None]) -> None:
        if getattr(self, "_closed", False):
            return
        if self._is_ui_thread():
            fn()
            return
        ui_queue = getattr(self, "_ui_queue", None)
        if ui_queue is None:
            ui_queue = queue.SimpleQueue()
            self._ui_queue = ui_queue
        ui_queue.put(fn)
        root = getattr(self, "root", None)
        if root is not None:
            try:
                root.after(0, self.process_pending_updates)
            except Exception:  # noqa: BLE001
                pass

    def process_pending_updates(self) -> int:
        """Drain queued UI updates on the Tk main thread."""
        if getattr(self, "_closed", False):
            return 0
        ui_queue = getattr(self, "_ui_queue", None)
        if ui_queue is None:
            return 0
        processed = 0
        while True:
            try:
                fn = ui_queue.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        return processed

    def _on_state_sync(self) -> None:
        if not getattr(self, "_syncing", False):
            self._dispatch_ui(lambda: self.sync(self._last_mapper))

    def _apply_x11_shape_masks(
        self,
        bounding_rects: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> bool:
        """Apply click-through ``ShapeInput`` and optional compact ``ShapeBounding``."""
        try:
            import ctypes
            import ctypes.util

            xext_name = ctypes.util.find_library("Xext")
            x11_name = ctypes.util.find_library("X11")
            if not xext_name or not x11_name:
                return False
            wid = self.window.winfo_id()
            if not wid:
                return False
            x11 = ctypes.CDLL(x11_name)
            xext = ctypes.CDLL(xext_name)
            configure_x11_shape_functions(x11, xext)
            dpy = x11.XOpenDisplay(None)
            if not dpy:
                return False
            try:
                # Empty ShapeInput => pointer events always pass through.
                xext.XShapeCombineRectangles(
                    dpy,
                    ctypes.c_ulong(wid),
                    _X11_SHAPE_INPUT,
                    0,
                    0,
                    None,
                    0,
                    _X11_SHAPE_SET,
                    _X11_UNSORTED,
                )
                if not self._has_colorkey_transparency and bounding_rects is not None:
                    class _XRectangle(ctypes.Structure):
                        _fields_ = [
                            ("x", ctypes.c_short),
                            ("y", ctypes.c_short),
                            ("width", ctypes.c_ushort),
                            ("height", ctypes.c_ushort),
                        ]

                    if bounding_rects:
                        arr = (_XRectangle * len(bounding_rects))(
                            *[
                                _XRectangle(
                                    max(-32768, min(32767, int(rx))),
                                    max(-32768, min(32767, int(ry))),
                                    max(1, min(65535, int(rw))),
                                    max(1, min(65535, int(rh))),
                                )
                                for rx, ry, rw, rh in bounding_rects
                            ]
                        )
                        xext.XShapeCombineRectangles(
                            dpy,
                            ctypes.c_ulong(wid),
                            _X11_SHAPE_BOUNDING,
                            0,
                            0,
                            ctypes.byref(arr),
                            len(bounding_rects),
                            _X11_SHAPE_SET,
                            _X11_UNSORTED,
                        )
                    else:
                        xext.XShapeCombineRectangles(
                            dpy,
                            ctypes.c_ulong(wid),
                            _X11_SHAPE_BOUNDING,
                            0,
                            0,
                            None,
                            0,
                            _X11_SHAPE_SET,
                            _X11_UNSORTED,
                        )
                x11.XFlush(dpy)
                return True
            finally:
                x11.XCloseDisplay(dpy)
        except Exception:
            return False

    def capture_guard(
        self,
        *,
        mapper: CoordinateMapper | None = None,
        now_ms: float | None = None,
    ) -> Any:
        """Context manager hiding the real Tk window before capture and restoring after."""
        effective_mapper = mapper if mapper is not None else self._last_mapper
        return self.state.capture_guard(
            on_sync=lambda: self.sync(effective_mapper),
            now_ms=now_ms,
        )

    def show(
        self,
        items: Sequence[AnnotationItem],
        mapper: CoordinateMapper,
        *,
        ttl_ms: int | None = None,
    ) -> None:
        self._last_mapper = mapper
        self.state.set_annotations(items, monitor_name=mapper.monitor.name, ttl_ms=ttl_ms)
        self.sync(mapper)

    def sync(self, mapper: CoordinateMapper | None = None) -> None:
        if not self._is_ui_thread():
            target_mapper = mapper

            def _run_sync() -> None:
                self.sync(target_mapper)

            self._dispatch_ui(_run_sync)
            return
        if self._syncing or getattr(self, "_closed", False):
            return
        self._syncing = True
        try:
            if mapper is not None:
                self._last_mapper = mapper
            else:
                mapper = self._last_mapper
            if not self.state.visible or self.state.suppressed_for_capture:
                self.window.withdraw()
                if self._on_visibility_change is not None:
                    self._on_visibility_change(False)
                return
            self.canvas.delete("all")
            commands: list[dict[str, Any]] = []
            if mapper is not None:
                mon = mapper.monitor
                self.window.geometry(format_overlay_geometry(mon))
                commands = self.state.to_render_commands(mapper)
                for cmd in commands:
                    color = cmd["color"]
                    x, y = cmd["x"], cmd["y"]
                    if cmd["kind"] == "box":
                        w, h = cmd["width"], cmd["height"]
                        self.canvas.create_rectangle(x, y, x + w, y + h, outline=color, width=3)
                        if cmd["label"]:
                            self.canvas.create_text(
                                x + 4,
                                max(12, y - 10),
                                text=cmd["label"],
                                fill=color,
                                anchor="sw",
                                font=("Noto Sans CJK SC", 12, "bold"),
                            )
                    elif cmd["kind"] == "arrow":
                        x2, y2 = cmd["x2"], cmd["y2"]
                        self.canvas.create_line(x, y, x2, y2, fill=color, width=3, arrow="last")
                        if cmd["label"]:
                            self.canvas.create_text(x, max(12, y - 8), text=cmd["label"], fill=color, anchor="s")
                    elif cmd["kind"] == "badge":
                        r = 14
                        self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="#101510", width=2)
                        text = str(cmd["step"] if cmd["step"] is not None else cmd["label"])
                        self.canvas.create_text(
                            x, y, text=text, fill="#101510", font=("Sans", 11, "bold")
                        )
            bounding_rects = compute_annotation_bounding_rects(commands) if commands else []
            if not self._has_colorkey_transparency:
                # Without -transparentcolor, refuse to deiconify unless XShape clipping
                # succeeds so we never pop up an opaque fullscreen black curtain.
                shape_ok = self._apply_x11_shape_masks(bounding_rects=bounding_rects)
                self._x11_shape_supported = shape_ok
                if not shape_ok:
                    self.canvas.delete("all")
                    self.window.withdraw()
                    self._transparency_fallback_hidden = True
                    if self._on_visibility_change is not None:
                        self._on_visibility_change(False)
                    return
            self._transparency_fallback_hidden = False
            self.window.deiconify()
            self._apply_x11_shape_masks(bounding_rects=bounding_rects)
            if self._on_visibility_change is not None:
                self._on_visibility_change(True)
        finally:
            self._syncing = False

    def clear(self, *, reason: str = "manual") -> None:
        self.state.clear(reason=reason)
        self._dispatch_ui(self._withdraw_ui)

    def emergency_clear(self) -> None:
        self.state.emergency_clear()
        self._dispatch_ui(self._withdraw_ui)

    def _withdraw_ui(self) -> None:
        if getattr(self, "_closed", False):
            return
        self.window.withdraw()
        if self._on_visibility_change is not None:
            self._on_visibility_change(False)

    def close(self) -> None:
        self._closed = True
        self.state.remove_sync_callback(self._on_state_sync)
        if self._is_ui_thread():
            self.window.destroy()
        else:
            root = getattr(self, "root", None)
            if root is not None:
                try:
                    root.after(0, self.window.destroy)
                except Exception:  # noqa: BLE001
                    pass
