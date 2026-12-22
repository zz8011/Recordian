"""Native non-activating floating orb & waveform HUD for macOS.

Mirrors Omarchy's floating orb state machine and visual semantics from
``waveform_renderer.py`` + ``orb_shader.py`` using a pure-Python core so Linux
and macOS CI run full unit and negative tests without AppKit.

Focus invariant: the floating panel is borderless, non-activating, mouse-
passthrough, and floating-level. It is shown exclusively with
``orderFrontRegardless()`` and hidden with ``orderOut_(None)`` so keyboard
focus in the user's active input box is never stolen.
"""

from __future__ import annotations

import logging
import math
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .. import orb_shader
from ..text_cleanup import wrap_overlay_caption

logger = logging.getLogger(__name__)

OVERLAY_STATES: frozenset[str] = frozenset({"idle", "recording", "processing", "error"})

# Match Omarchy waveform_renderer.py timing and damping constants (SSOT).
PROCESSING_HIDE_DELAY_S = 0.50
ERROR_HIDE_DELAY_S = 1.55
IDLE_HIDE_DELAY_WITH_DETAIL_S = 1.10
IDLE_HIDE_DELAY_EMPTY_S = 0.35
ACTIVE_TICK_S = 1.0 / 60.0
IDLE_TICK_S = 0.25

PANEL_WIDTH = 280.0
PANEL_HEIGHT = 152.0
ORB_DIAMETER = 76.0
BOTTOM_MARGIN = 48.0
WAVE_BAR_COUNT = 12

# AppKit fallback bitmask constants (used when a minimal stub omits them).
_BORDERLESS_STYLE_MASK = 0
_NONACTIVATING_PANEL_STYLE_MASK = 1 << 7  # NSWindowStyleMaskNonactivatingPanel
_FLOATING_WINDOW_LEVEL = 3  # NSFloatingWindowLevel
_CAN_JOIN_ALL_SPACES = 1 << 0  # NSWindowCollectionBehaviorCanJoinAllSpaces
_FULL_SCREEN_AUXILIARY = 1 << 8  # NSWindowCollectionBehaviorFullScreenAuxiliary


@dataclass(frozen=True, slots=True)
class OverlaySnapshot:
    """Immutable view snapshot produced on the main thread each animation tick."""

    visible: bool
    state: str
    detail: str
    amplitude: float
    smooth_audio: float
    phase: float
    alpha: float
    bar_levels: tuple[float, ...]
    primary_rgb: tuple[float, float, float]
    secondary_rgb: tuple[float, float, float]
    highlight_rgb: tuple[float, float, float]
    glow_rgb: tuple[float, float, float]


def palette_for_state(state: str) -> dict[str, tuple[float, float, float]]:
    """Resolve RGB colors for *state* from Omarchy's ``orb_shader`` palette (SSOT)."""
    colors = dict(orb_shader.RECORDING_COLORS)
    colors.update(orb_shader.STATE_COLOR_OVERRIDES.get(state, {}))
    return {
        "primary": orb_shader.hex_to_rgb(colors["u_colorB"]),
        "secondary": orb_shader.hex_to_rgb(colors["u_colorC"]),
        "accent": orb_shader.hex_to_rgb(colors["u_colorD"]),
        "highlight": orb_shader.hex_to_rgb(colors["u_highlightColor"]),
        "glow": orb_shader.hex_to_rgb(colors["u_glowColor"]),
        "canvas": orb_shader.hex_to_rgb(colors["u_canvasColor"]),
    }


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _normalize_state(state: str) -> str:
    raw = str(state or "").strip().lower()
    if raw in {"transcribing", "busy"}:
        return "processing"
    if raw in {"ready", "paused", "stopped", "permission_needed"}:
        return "idle"
    return raw if raw in OVERLAY_STATES else "idle"


class OverlayStateMachine:
    """Thread-safe state + damped waveform energy model for the floating HUD.

    Background dictation/hotkey threads may call :meth:`set_state`,
    :meth:`set_level`, and :meth:`apply_daemon_event` freely; zero AppKit
    objects are touched here.
    """

    def __init__(self, *, clock: Any | None = None) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._state = "idle"
        self._detail = ""
        self._visible = False
        self._amplitude = 0.0
        self._target_amplitude = 0.0
        self._level_boost = 0.0
        self._smooth_audio = 0.0
        self._phase = 0.0
        self._hide_deadline: float | None = None
        self._bars: list[float] = [0.0] * WAVE_BAR_COUNT
        self._pending_state_change = False

    def set_state(self, state: str, detail: str = "", *, now: float | None = None) -> None:
        normalized = _normalize_state(state)
        text = str(detail or "").strip()
        ts = float(self._clock() if now is None else now)
        with self._lock:
            # Repeated same-state calls (e.g. streaming partials updating caption)
            # keep phase and amplitude continuity instead of stuttering the orb.
            changed = normalized != self._state
            self._state = normalized
            self._detail = text
            self._hide_deadline = None
            if normalized == "recording":
                if changed:
                    self._target_amplitude = 0.0
                    self._level_boost = 0.0
                    self._amplitude = 0.0
                self._visible = True
            elif normalized == "processing":
                self._target_amplitude = 0.0
                self._level_boost = 0.0
                self._amplitude = 0.0
                self._visible = True
                self._hide_deadline = ts + PROCESSING_HIDE_DELAY_S
            elif normalized == "error":
                self._target_amplitude = 0.50
                self._visible = True
                self._hide_deadline = ts + ERROR_HIDE_DELAY_S
            else:
                self._target_amplitude = 0.0
                self._level_boost = 0.0
                if self._visible:
                    delay = IDLE_HIDE_DELAY_WITH_DETAIL_S if text else IDLE_HIDE_DELAY_EMPTY_S
                    self._hide_deadline = ts + delay
                else:
                    self._visible = False
                    self._hide_deadline = None
            self._pending_state_change = True

    def set_level(self, level: float) -> None:
        try:
            clamped = _clamp01(float(level))
        except (TypeError, ValueError):
            clamped = 0.0
        with self._lock:
            self._level_boost = max(0.0, clamped - 0.04)

    def apply_daemon_event(
        self,
        event_name: str,
        payload: Mapping[str, object] | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        """Translate daemon lifecycle/stream events into overlay commands.

        Returns ``True`` when the event changed overlay state or level.
        """
        data = payload or {}
        if event_name == "recording_started":
            self.set_state("recording", "正在聆听…", now=now)
            return True
        if event_name == "audio_level":
            raw_level = data.get("level", 0.0)
            self.set_level(float(raw_level) if isinstance(raw_level, (int, float)) else 0.0)
            return True
        if event_name in {"realtime_asr_partial", "stream_partial"}:
            partial = str(data.get("text", "") or "").strip()
            if not partial:
                return False
            with self._lock:
                if self._state in {"recording", "processing"}:
                    self._detail = partial
                    return True
            return False
        if event_name == "refine_stream_chunk":
            accumulated = str(data.get("accumulated", "") or "").strip()
            if not accumulated:
                return False
            with self._lock:
                if self._state == "processing":
                    self._detail = accumulated
                    return True
            return False
        if event_name == "processing_started":
            self.set_state("processing", "正在识别…", now=now)
            return True
        if event_name == "recording_duration_limit":
            self.set_state("processing", "已达分段上限，正在收尾…", now=now)
            return True
        if event_name == "error":
            reason = str(data.get("error", "") or "出错").strip()
            short = reason if len(reason) <= 36 else reason[:33] + "..."
            self.set_state("error", short, now=now)
            return True
        if event_name == "result":
            result = data.get("result")
            text = ""
            if isinstance(result, Mapping):
                text = str(result.get("text", "") or "").strip()
            caption = text if len(text) <= 42 else text[:39] + "..."
            self.set_state("idle", caption, now=now)
            return True
        if event_name in {"stopped", "ready"}:
            self.hide_immediately()
            return True
        return False

    def hide_immediately(self) -> None:
        with self._lock:
            self._state = "idle"
            self._detail = ""
            self._visible = False
            self._amplitude = 0.0
            self._target_amplitude = 0.0
            self._level_boost = 0.0
            self._smooth_audio = 0.0
            self._hide_deadline = None
            self._bars = [0.0] * WAVE_BAR_COUNT
            self._pending_state_change = True

    def desired_tick_interval(self) -> float:
        with self._lock:
            if not self._visible:
                return IDLE_TICK_S
            if self._state in {"recording", "processing", "error"}:
                return ACTIVE_TICK_S
            if self._hide_deadline is not None:
                return ACTIVE_TICK_S
            return IDLE_TICK_S

    def is_visible(self) -> bool:
        with self._lock:
            return self._visible

    def state(self) -> str:
        with self._lock:
            return self._state

    def step(self, dt: float, *, now: float | None = None) -> OverlaySnapshot:
        """Advance damping/phase by *dt* seconds and return an immutable snapshot."""
        safe_dt = max(0.0, min(0.1, float(dt) if math.isfinite(dt) else 0.0))
        ts = float(self._clock() if now is None else now)
        with self._lock:
            time_scale = float(orb_shader.STATE_TIME_SCALE.get(self._state, 0.95))
            self._phase += safe_dt * time_scale

            target = self._target_amplitude
            if self._state == "recording":
                target = min(1.0, target + self._level_boost)
                self._smooth_audio += (self._amplitude - self._smooth_audio) * 0.34
            else:
                self._smooth_audio += (0.0 - self._smooth_audio) * 0.34

            # Fast attack for responsive voice peaks, gentler release for smoothness.
            delta = target - self._amplitude
            rate = 0.35 if delta >= 0.0 else 0.15
            self._amplitude += delta * rate

            for i in range(WAVE_BAR_COUNT):
                if self._state == "recording":
                    wave = 0.5 + 0.5 * math.sin(self._phase * 4.2 + i * 0.65)
                    secondary = 0.5 + 0.5 * math.cos(self._phase * 2.1 - i * 0.42)
                    energy = max(0.12, min(1.0, self._amplitude * 1.65))
                    bar_target = min(1.0, energy * (0.42 + 0.58 * (0.65 * wave + 0.35 * secondary)))
                elif self._state == "processing":
                    bar_target = 0.18 + 0.24 * (0.5 + 0.5 * math.sin(self._phase * 5.0 - i * 0.55))
                elif self._state == "error":
                    bar_target = 0.28 + 0.12 * (0.5 + 0.5 * math.sin(self._phase * 8.0))
                else:
                    bar_target = 0.0
                b_delta = bar_target - self._bars[i]
                b_rate = 0.38 if b_delta >= 0.0 else 0.18
                self._bars[i] += b_delta * b_rate

            alpha = 1.0
            if self._hide_deadline is not None:
                remaining = self._hide_deadline - ts
                if remaining <= 0.0:
                    self._visible = False
                    self._hide_deadline = None
                    if self._state in {"processing", "error"}:
                        self._state = "idle"
                    self._detail = ""
                    alpha = 0.0
                elif remaining < 0.28:
                    alpha = max(0.0, remaining / 0.28)

            palette = palette_for_state(self._state)
            self._pending_state_change = False
            return OverlaySnapshot(
                visible=self._visible,
                state=self._state,
                detail=self._detail,
                amplitude=self._amplitude,
                smooth_audio=self._smooth_audio,
                phase=self._phase,
                alpha=alpha,
                bar_levels=tuple(self._bars),
                primary_rgb=palette["primary"],
                secondary_rgb=palette["secondary"],
                highlight_rgb=palette["highlight"],
                glow_rgb=palette["glow"],
            )


class NoOpOverlay:
    """Safe no-op overlay used on non-macOS hosts or when AppKit is absent."""

    def __init__(self) -> None:
        self._machine = OverlayStateMachine()

    def set_state(self, state: str, detail: str = "") -> None:
        self._machine.set_state(state, detail)

    def set_level(self, level: float) -> None:
        self._machine.set_level(level)

    def apply_daemon_event(self, event_name: str, payload: Mapping[str, object] | None = None) -> None:
        self._machine.apply_daemon_event(event_name, payload)

    def is_visible(self) -> bool:
        return self._machine.is_visible()

    def close(self) -> None:
        self._machine.hide_immediately()


def compute_panel_frame(
    screen_origin: tuple[float, float],
    screen_size: tuple[float, float],
    *,
    width: float = PANEL_WIDTH,
    height: float = PANEL_HEIGHT,
    bottom_margin: float = BOTTOM_MARGIN,
) -> tuple[float, float, float, float]:
    """Center the floating HUD near the bottom edge of the active screen."""
    sx, sy = screen_origin
    sw, _sh = screen_size
    x = sx + max(0.0, (sw - width) * 0.5)
    y = sy + bottom_margin
    return (x, y, width, height)


def create_overlay_hud(
    *,
    appkit: Any,
    foundation: Any,
    objc: Any,
    clock: Any | None = None,
) -> Any:
    """Build a native AppKit ``NSPanel`` non-activating floating HUD.

    Uses injected ``AppKit`` / ``Foundation`` / ``objc`` modules so Linux CI can
    verify panel flags, focus-preservation invariants, and main-thread updates
    using lightweight stubs.
    """
    state_machine = OverlayStateMachine(clock=clock)

    style_mask = int(getattr(appkit, "NSWindowStyleMaskNonactivatingPanel", _NONACTIVATING_PANEL_STYLE_MASK)) | int(
        getattr(appkit, "NSWindowStyleMaskBorderless", _BORDERLESS_STYLE_MASK)
    )
    floating_level = int(getattr(appkit, "NSFloatingWindowLevel", _FLOATING_WINDOW_LEVEL))
    collection_behavior = int(getattr(appkit, "NSWindowCollectionBehaviorCanJoinAllSpaces", _CAN_JOIN_ALL_SPACES)) | int(
        getattr(appkit, "NSWindowCollectionBehaviorFullScreenAuxiliary", _FULL_SCREEN_AUXILIARY)
    )
    backing = int(getattr(appkit, "NSBackingStoreBuffered", 2))

    def _screen_frame() -> tuple[float, float, float, float]:
        screen_cls = getattr(appkit, "NSScreen", None)
        if screen_cls is not None:
            screen = screen_cls.mainScreen()
            if screen is not None:
                vf = screen.visibleFrame()
                origin = getattr(vf, "origin", None)
                size = getattr(vf, "size", None)
                if origin is not None and size is not None:
                    return compute_panel_frame(
                        (float(origin.x), float(origin.y)),
                        (float(size.width), float(size.height)),
                    )
        return compute_panel_frame((0.0, 0.0), (1440.0, 900.0))

    def _make_rect(x: float, y: float, w: float, h: float) -> Any:
        make_rect = getattr(foundation, "NSMakeRect", None)
        if callable(make_rect):
            return make_rect(x, y, w, h)
        return ((x, y), (w, h))

    def _ns_color(rgb: tuple[float, float, float], alpha: float) -> Any:
        return appkit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
            float(rgb[0]), float(rgb[1]), float(rgb[2]), float(max(0.0, min(1.0, alpha)))
        )

    px, py, pw, ph = _screen_frame()
    panel_rect = _make_rect(px, py, pw, ph)
    panel = appkit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(panel_rect, style_mask, backing, False)
    panel.setLevel_(floating_level)
    panel.setOpaque_(False)
    panel.setBackgroundColor_(appkit.NSColor.clearColor())
    panel.setHasShadow_(False)
    panel.setHidesOnDeactivate_(False)
    panel.setCollectionBehavior_(collection_behavior)
    panel.setIgnoresMouseEvents_(True)

    snapshot_holder: dict[str, OverlaySnapshot] = {"snap": state_machine.step(0.0)}

    class _RecordianOverlayView(appkit.NSView):  # type: ignore[misc]
        def initWithFrame_(self, frame: Any) -> Any:
            self = objc.super(_RecordianOverlayView, self).initWithFrame_(frame)
            if self is None:
                return None
            return self

        def drawRect_(self, _rect: Any) -> None:
            snap = snapshot_holder["snap"]
            if not snap.visible or snap.alpha <= 0.01:
                return
            bounds = self.bounds()
            bw = float(bounds.size.width)
            bh = float(bounds.size.height)
            cx = bw * 0.5
            cy = bh - 50.0
            a = snap.alpha

            # Outer glowing halo breathing with audio level (Omarchy orb feel).
            pulse = 1.0 + 0.16 * snap.smooth_audio + 0.035 * math.sin(snap.phase * 2.4)
            halo_r = (ORB_DIAMETER * 0.5 + 14.0) * pulse
            _ns_color(snap.glow_rgb, 0.20 * a).setFill()
            appkit.NSBezierPath.bezierPathWithOvalInRect_(
                _make_rect(cx - halo_r, cy - halo_r, halo_r * 2.0, halo_r * 2.0)
            ).fill()

            # Dark translucent glass body.
            orb_r = (ORB_DIAMETER * 0.5) * (1.0 + 0.07 * snap.smooth_audio)
            _ns_color((0.03, 0.02, 0.06), 0.88 * a).setFill()
            appkit.NSBezierPath.bezierPathWithOvalInRect_(
                _make_rect(cx - orb_r, cy - orb_r, orb_r * 2.0, orb_r * 2.0)
            ).fill()

            # Inner luminous rim.
            rim = appkit.NSBezierPath.bezierPathWithOvalInRect_(
                _make_rect(cx - orb_r + 1.5, cy - orb_r + 1.5, (orb_r - 1.5) * 2.0, (orb_r - 1.5) * 2.0)
            )
            rim.setLineWidth_(2.2)
            _ns_color(snap.primary_rgb, 0.82 * a).setStroke()
            rim.stroke()

            if snap.state == "processing":
                # Smooth rotating arc while transcribing/refining.
                arc = appkit.NSBezierPath.bezierPath()
                start_deg = (snap.phase * 210.0) % 360.0
                point_fn = getattr(foundation, "NSMakePoint", lambda x, y: (x, y))
                arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(
                    point_fn(cx, cy), orb_r - 6.0, start_deg, start_deg + 110.0
                )
                arc.setLineWidth_(3.2)
                arc.setLineCapStyle_(int(getattr(appkit, "NSLineCapStyleRound", 1)))
                _ns_color(snap.highlight_rgb, 0.95 * a).setStroke()
                arc.stroke()
            elif snap.state == "error":
                # Alert cross inside orb.
                cross = appkit.NSBezierPath.bezierPath()
                point_fn = getattr(foundation, "NSMakePoint", lambda x, y: (x, y))
                d = 10.0
                cross.moveToPoint_(point_fn(cx - d, cy - d))
                cross.lineToPoint_(point_fn(cx + d, cy + d))
                cross.moveToPoint_(point_fn(cx - d, cy + d))
                cross.lineToPoint_(point_fn(cx + d, cy - d))
                cross.setLineWidth_(3.0)
                cross.setLineCapStyle_(int(getattr(appkit, "NSLineCapStyleRound", 1)))
                _ns_color(snap.highlight_rgb, 0.95 * a).setStroke()
                cross.stroke()
            else:
                # Reactive waveform bars centered inside the orb.
                bar_count = len(snap.bar_levels)
                bar_w = 2.6
                gap = 1.9
                total_w = bar_count * bar_w + (bar_count - 1) * gap
                x0 = cx - total_w * 0.5
                for idx, level in enumerate(snap.bar_levels):
                    bar_h = 5.0 + max(0.0, min(1.0, level)) * 34.0
                    bx = x0 + idx * (bar_w + gap)
                    by = cy - bar_h * 0.5
                    color = snap.highlight_rgb if idx % 3 == 1 else snap.secondary_rgb
                    _ns_color(color, 0.92 * a).setFill()
                    bar_path = appkit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                        _make_rect(bx, by, bar_w, bar_h), bar_w * 0.5, bar_w * 0.5
                    )
                    bar_path.fill()

            # Optional compact caption pill underneath the orb.
            caption = wrap_overlay_caption(snap.detail, max_chars=24, max_lines=2)
            if caption:
                pill_w = min(bw - 16.0, max(120.0, len(caption.splitlines()[0]) * 14.0 + 28.0))
                pill_h = 28.0 if "\n" not in caption else 44.0
                pill_x = (bw - pill_w) * 0.5
                pill_y = 10.0
                _ns_color((0.05, 0.04, 0.09), 0.78 * a).setFill()
                appkit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                    _make_rect(pill_x, pill_y, pill_w, pill_h), 12.0, 12.0
                ).fill()
                paragraph = appkit.NSMutableParagraphStyle.alloc().init()
                paragraph.setAlignment_(int(getattr(appkit, "NSTextAlignmentCenter", 1)))
                attrs = {
                    appkit.NSFontAttributeName: appkit.NSFont.systemFontOfSize_(12.5),
                    appkit.NSForegroundColorAttributeName: _ns_color((1.0, 1.0, 1.0), 0.94 * a),
                    appkit.NSParagraphStyleAttributeName: paragraph,
                }
                ns_str = foundation.NSString.stringWithString_(caption)
                ns_str.drawInRect_withAttributes_(_make_rect(pill_x + 8.0, pill_y + 5.0, pill_w - 16.0, pill_h - 8.0), attrs)

    content_view = _RecordianOverlayView.alloc().initWithFrame_(_make_rect(0.0, 0.0, pw, ph))
    if content_view is None:
        raise RuntimeError("Failed to initialize _RecordianOverlayView")
    panel.setContentView_(content_view)

    return _MacOverlayController(
        panel=panel,
        view=content_view,
        state_machine=state_machine,
        snapshot_holder=snapshot_holder,
        foundation=foundation,
        objc=objc,
        screen_frame_fn=_screen_frame,
        make_rect_fn=_make_rect,
    )


class _MacOverlayController:
    """Drives the non-activating ``NSPanel`` strictly on the AppKit main thread."""

    def __init__(
        self,
        *,
        panel: Any,
        view: Any,
        state_machine: OverlayStateMachine,
        snapshot_holder: dict[str, OverlaySnapshot],
        foundation: Any,
        objc: Any,
        screen_frame_fn: Any,
        make_rect_fn: Any,
    ) -> None:
        self._panel = panel
        self._view = view
        self._machine = state_machine
        self._snapshot_holder = snapshot_holder
        self._foundation = foundation
        self._objc = objc
        self._screen_frame_fn = screen_frame_fn
        self._make_rect_fn = make_rect_fn
        self._shown = False
        self._last_tick_ts = time.monotonic()
        self._timer: Any = None
        self._closed = False
        self._driver = _build_main_thread_driver(self, foundation=foundation, objc=objc)

    def _schedule_sync(self) -> None:
        if self._closed or self._driver is None:
            return
        self._driver.performSelectorOnMainThread_withObject_waitUntilDone_("syncState:", None, False)

    def _ensure_timer_main_thread(self) -> None:
        if self._closed or self._timer is not None:
            return
        timer_cls = getattr(self._foundation, "NSTimer", None)
        if timer_cls is None:
            return
        self._last_tick_ts = time.monotonic()
        self._timer = timer_cls.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            ACTIVE_TICK_S, self._driver, "tick:", None, True
        )

    def _stop_timer_main_thread(self) -> None:
        if self._timer is not None:
            try:
                self._timer.invalidate()
            except Exception:  # noqa: BLE001
                pass
            self._timer = None

    def _reposition_main_thread(self) -> None:
        x, y, w, h = self._screen_frame_fn()
        set_frame = getattr(self._panel, "setFrame_display_", None)
        if callable(set_frame):
            set_frame(self._make_rect_fn(x, y, w, h), False)

    def _tick_main_thread(self) -> None:
        if self._closed:
            self._stop_timer_main_thread()
            return
        now = time.monotonic()
        dt = max(0.0, now - self._last_tick_ts)
        self._last_tick_ts = now
        snap = self._machine.step(dt, now=now)
        self._snapshot_holder["snap"] = snap
        if snap.visible:
            if not self._shown:
                self._reposition_main_thread()
                # Focus invariant: orderFrontRegardless() never steals active input focus.
                self._panel.orderFrontRegardless()
                self._shown = True
            self._ensure_timer_main_thread()
            set_needs_display = getattr(self._view, "setNeedsDisplay_", None)
            if callable(set_needs_display):
                set_needs_display(True)
        else:
            if self._shown:
                self._panel.orderOut_(None)
                self._shown = False
            self._stop_timer_main_thread()

    def set_state(self, state: str, detail: str = "") -> None:
        self._machine.set_state(state, detail)
        self._schedule_sync()

    def set_level(self, level: float) -> None:
        self._machine.set_level(level)

    def apply_daemon_event(self, event_name: str, payload: Mapping[str, object] | None = None) -> None:
        changed = self._machine.apply_daemon_event(event_name, payload)
        if changed and event_name != "audio_level":
            self._schedule_sync()

    def is_visible(self) -> bool:
        return self._machine.is_visible()

    def close(self) -> None:
        self._closed = True
        self._machine.hide_immediately()
        self._stop_timer_main_thread()
        if self._shown:
            try:
                self._panel.orderOut_(None)
            except Exception:  # noqa: BLE001
                pass
            self._shown = False


def _build_main_thread_driver(owner: _MacOverlayController, *, foundation: Any, objc: Any) -> Any:
    class _RecordianOverlayDriver(foundation.NSObject):  # type: ignore[misc]
        def init(self) -> Any:
            self = objc.super(_RecordianOverlayDriver, self).init()
            if self is None:
                return None
            return self

        def syncState_(self, _sender: Any) -> None:
            owner._tick_main_thread()

        def tick_(self, _timer: Any) -> None:
            owner._tick_main_thread()

    driver = _RecordianOverlayDriver.alloc().init()
    if driver is None:
        raise RuntimeError("Failed to initialize _RecordianOverlayDriver")
    return driver


def build_default_overlay(*, appkit: Any = None, foundation: Any = None, objc: Any = None) -> Any:
    """Create the native AppKit overlay on macOS, or return :class:`NoOpOverlay` otherwise."""
    if sys.platform != "darwin":
        return NoOpOverlay()
    try:
        if appkit is None:
            import AppKit as appkit  # type: ignore[import-not-found,no-redef]
        if foundation is None:
            import Foundation as foundation  # type: ignore[import-not-found,no-redef]
        if objc is None:
            import objc  # type: ignore[import-not-found,no-redef]
        if not all(hasattr(appkit, name) for name in ("NSPanel", "NSView", "NSColor", "NSBezierPath")):
            logger.warning("AppKit 缺少 NSPanel/NSView/NSBezierPath，悬浮状态球降级为 NoOp")
            return NoOpOverlay()
        return create_overlay_hud(appkit=appkit, foundation=foundation, objc=objc)
    except Exception as exc:  # noqa: BLE001 - HUD failure must never block dictation
        logger.warning("初始化 macOS 悬浮状态球失败，降级为 NoOp：%s", exc)
        return NoOpOverlay()
