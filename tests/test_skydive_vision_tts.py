from __future__ import annotations

import http.server
import io
import json
import socket
import struct
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian.agent_feedback import speak_agent_text, stop_agent_speech
from recordian.agent_response_overlay import (
    OVERLAY_WINDOW_CLASS,
    OVERLAY_WINDOW_TITLE,
    TRANSPARENT_KEY_COLOR,
    AnnotationItem,
    AnnotationOverlayState,
    ClickThroughAnnotationOverlay,
    compute_annotation_bounding_rects,
    configure_x11_shape_functions,
    format_overlay_geometry,
)
from recordian.audio_feedback import (
    DEFAULT_TTS_VOICE,
    HttpTTSPlayer,
    TTSConfig,
    build_tts_payload,
)
from recordian.deskflow_active_screen import (
    CoordinateMapper,
    MonitorGeometry,
    ScreenCapture,
    capture_active_screen,
    parse_cursorpos,
    parse_monitors,
    parse_png_size,
    resolve_active_monitor,
)
from recordian.desktop_control import (
    WLRCTL_INSTALL_HINT,
    ControlServer,
    DesktopActionResult,
    EmergencyStopGuard,
    HyprlandDesktopController,
    build_hyprland_cursor_move_cmd,
    build_hyprland_focus_last_cmd,
    send_action,
)
from recordian.linux_commit import CommitResult
from recordian.vision_planner import (
    PlannedAction,
    PrivacyBlockedError,
    VisionPlanner,
    VisionRouter,
    VisionRouterConfig,
    assess_action_safety,
    build_vision_runtime,
    build_vlm_payload,
    is_privacy_locked,
    parse_actions,
    parse_annotations,
)

# Sample 5-monitor @2x layout (all scale=2)
SAMPLE_MONITORS_JSON = [
    {"id": 0, "name": "eDP-1", "x": 0, "y": 1080, "width": 2560, "height": 1600, "scale": 2, "focused": False, "transform": 0},
    {"id": 1, "name": "DP-1", "x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 2, "focused": True, "transform": 0},
    {"id": 2, "name": "HDMI-A-1", "x": 1920, "y": 0, "width": 3840, "height": 2160, "scale": 2, "focused": False, "transform": 0},
    {"id": 3, "name": "USB-1", "x": 3840, "y": 0, "width": 1668, "height": 2224, "scale": 2, "focused": False, "transform": 0},
    {"id": 4, "name": "USB-2", "x": 4674, "y": 0, "width": 1536, "height": 2048, "scale": 2, "focused": False, "transform": 0},
]

SAMPLE_PRIVATE_VLM = "http://10.0.0.2:18080/v1/chat/completions"
SAMPLE_FAST_VLM = "http://127.0.0.1:18081/v1/chat/completions"
SAMPLE_TTS_VOICE = "speaker-default"


def _make_wav_bytes(duration_s: float = 0.05, sample_rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * int(duration_s * sample_rate))
    return buf.getvalue()


def _make_png_header(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


# ---------------------------------------------------------------------------
# 1. Multi-monitor active screen capture, IHDR size, & coordinate normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cursorpos,expected_name",
    [
        ({"x": 100, "y": 1200}, "eDP-1"),
        ({"x": 500, "y": 500}, "DP-1"),
        ({"x": 2500, "y": 400}, "HDMI-A-1"),
        ({"x": 4000, "y": 300}, "USB-1"),
        ({"x": 5000, "y": 900}, "USB-2"),
    ],
)
def test_five_monitor_cursorpos_active_resolution(cursorpos: dict[str, int], expected_name: str) -> None:
    monitors = parse_monitors(SAMPLE_MONITORS_JSON)
    active = resolve_active_monitor(monitors, cursorpos=parse_cursorpos(cursorpos))
    assert active.name == expected_name


def test_monitor_locked_output_overrides_cursor() -> None:
    monitors = parse_monitors(SAMPLE_MONITORS_JSON)
    active = resolve_active_monitor(monitors, cursorpos=(100, 1200), locked_output="USB-2")
    assert active.name == "USB-2"
    with pytest.raises(ValueError, match="not found"):
        resolve_active_monitor(monitors, locked_output="NONEXISTENT-9")


@pytest.mark.parametrize("raw_mon", SAMPLE_MONITORS_JSON)
def test_coordinate_mapper_round_trip_all_sample_monitors(raw_mon: dict) -> None:
    mon = parse_monitors([raw_mon])[0]
    mapper = CoordinateMapper(mon, image_size=(960, 540))
    for nx, ny in [(0.0, 0.0), (0.25, 0.75), (0.5, 0.5), (1.0, 1.0)]:
        lx, ly = mapper.norm_to_local_logical(nx, ny)
        assert mapper.local_logical_to_norm(lx, ly) == pytest.approx((nx, ny))

        gx, gy = mapper.norm_to_global_logical(nx, ny)
        assert gx == pytest.approx(mon.x + lx)
        assert gy == pytest.approx(mon.y + ly)
        # norm=1.0 MUST remain strictly inside the current monitor bounds.
        assert mon.contains_logical(gx, gy) is True
        assert mapper.global_logical_to_norm(gx, gy) == pytest.approx((nx, ny))

        px, py = mapper.local_logical_to_physical(lx, ly)
        assert px == pytest.approx(nx * mon.physical_width)
        assert py == pytest.approx(ny * mon.physical_height)
        assert mapper.physical_to_local_logical(px, py) == pytest.approx((lx, ly))
        assert mapper.global_logical_to_physical_on_monitor(gx, gy) == pytest.approx((px, py))

        ix, iy = mapper.norm_to_image_px(nx, ny)
        assert mapper.image_px_to_norm(ix, iy) == pytest.approx((nx, ny))
        assert mapper.image_px_to_global_logical(ix, iy) == pytest.approx((gx, gy))


def test_coordinate_mapper_rejects_nan_and_inf() -> None:
    mon = parse_monitors([SAMPLE_MONITORS_JSON[1]])[0]
    mapper = CoordinateMapper(mon)
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            mapper.norm_to_local_logical(bad, 0.5)
        with pytest.raises(ValueError, match="finite"):
            mapper.norm_to_global_logical(0.5, bad)
        with pytest.raises(ValueError, match="finite"):
            parse_cursorpos({"x": bad, "y": 10})


def test_coordinate_mapper_handles_rotated_monitor() -> None:
    mon = MonitorGeometry(id=9, name="DP-2", x=100, y=200, width=3840, height=2160, scale=2.0, transform=1)
    assert mon.physical_width == 2160
    assert mon.physical_height == 3840
    assert mon.logical_width == pytest.approx(1080.0)
    assert mon.logical_height == pytest.approx(1920.0)


def test_capture_active_screen_parses_png_ihdr_and_guards_overlay() -> None:
    events: list[str] = []
    captured_cmds: list[list[str]] = []
    png_sample = _make_png_header(1280, 720)
    assert parse_png_size(png_sample) == (1280, 720)
    assert parse_png_size(b"not-a-png") is None

    def query(subject: str):
        if subject == "monitors":
            return SAMPLE_MONITORS_JSON
        return {"x": 2000, "y": 500}  # HDMI-A-1

    def runner(cmd: list[str]) -> bytes:
        captured_cmds.append(cmd)
        events.append("grim")
        return png_sample

    res = capture_active_screen(
        hide_overlay=lambda: events.append("hide"),
        restore_overlay=lambda: events.append("restore"),
        query_fn=query,
        run_fn=runner,
    )
    assert res.monitor.name == "HDMI-A-1"
    assert res.image_size == (1280, 720)
    assert captured_cmds == [["grim", "-o", "HDMI-A-1", "-t", "png", "-l", "1", "-"]]
    assert events == ["hide", "grim", "restore"]

    # Must still restore overlay when grim fails
    events.clear()

    def failing_runner(cmd: list[str]) -> bytes:
        events.append("grim_fail")
        raise RuntimeError("grim crashed")

    with pytest.raises(RuntimeError, match="grim crashed"):
        capture_active_screen(
            hide_overlay=lambda: events.append("hide"),
            restore_overlay=lambda: events.append("restore"),
            query_fn=query,
            run_fn=failing_runner,
        )
    assert events == ["hide", "grim_fail", "restore"]


# ---------------------------------------------------------------------------
# 2. Privacy-tiered VLM routing, proxy bypass, & mandatory enable_thinking=false
# ---------------------------------------------------------------------------


def test_privacy_locked_tiers_fail_closed_and_never_fallback_to_cloud() -> None:
    assert is_privacy_locked("confidential") is True
    assert is_privacy_locked("owner_only") is True
    assert is_privacy_locked("unknown_tier") is True
    assert is_privacy_locked("") is True
    assert is_privacy_locked("public") is False
    assert is_privacy_locked("internal") is False

    called: list[tuple[str, dict]] = []

    def failing_post(endpoint: str, payload: dict, timeout_s: float) -> dict:
        called.append((endpoint, payload))
        raise RuntimeError("gpu_heavy: local tier busy")

    cfg = VisionRouterConfig(
        private_endpoint=SAMPLE_PRIVATE_VLM,
        private_model="local-vlm",
        fast_endpoint=SAMPLE_FAST_VLM,
        fast_model="fast-vlm",
        prefer_fast=True,
        allow_fast_fallback=True,
    )
    router = VisionRouter(cfg, post_fn=failing_post)

    for tier in ("confidential", "owner_only", "mystery"):
        called.clear()
        with pytest.raises(PrivacyBlockedError) as exc_info:
            router.call(prompt="看下这个屏幕", png_bytes=b"png", classification=tier)
        assert exc_info.value.privacy_locked is True
        assert exc_info.value.fallback_blocked is True
        assert [ep for ep, _ in called] == [SAMPLE_PRIVATE_VLM]
        assert called[0][1]["model"] == "local-vlm"
        assert called[0][1]["chat_template_kwargs"] == {"enable_thinking": False}


def test_private_http_post_bypasses_env_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            seen.append(json.loads(self.rfile.read(length).decode("utf-8")))
            body = json.dumps({"choices": [{"message": {"content": '{"speech":"ok","annotations":[]}'}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9999")

    try:
        router = VisionRouter(
            VisionRouterConfig(
                private_endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
                fast_endpoint="https://api.example.com/v1/chat/completions",
            )
        )
        resp = router.call(prompt="机密截屏", png_bytes=b"png", classification="confidential")
        assert resp.tier == "private"
        assert len(seen) == 1
        assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
    finally:
        server.shutdown()
        server.server_close()


def test_private_endpoint_equal_to_fast_or_shared_loopback_proxy_rejected() -> None:
    # Exact match
    cfg_same = VisionRouterConfig(private_endpoint=SAMPLE_FAST_VLM, fast_endpoint=SAMPLE_FAST_VLM)
    with pytest.raises(PrivacyBlockedError) as exc_info:
        VisionRouter(cfg_same, post_fn=lambda *a: {}).call(
            prompt="hi", png_bytes=b"png", classification="confidential"
        )
    assert exc_info.value.cause == "private_matches_fast_endpoint"

    # Normalized loopback alias match (localhost vs 127.0.0.1)
    cfg_alias = VisionRouterConfig(
        private_endpoint="http://localhost:18081/v1/chat/completions/",
        fast_endpoint="http://127.0.0.1:18081/v1/chat/completions",
    )
    with pytest.raises(PrivacyBlockedError):
        VisionRouter(cfg_alias, post_fn=lambda *a: {}).call(
            prompt="hi", png_bytes=b"png", classification="owner_only"
        )

    # Same loopback port (proxy gateway), different path, allow_private_loopback_proxy=False
    cfg_shared_gw = VisionRouterConfig(
        private_endpoint="http://127.0.0.1:18081/private/v1/chat/completions",
        fast_endpoint="http://127.0.0.1:18081/cloud/v1/chat/completions",
        allow_private_loopback_proxy=False,
    )
    with pytest.raises(PrivacyBlockedError) as exc_gw:
        VisionRouter(cfg_shared_gw, post_fn=lambda *a: {}).call(
            prompt="hi", png_bytes=b"png", classification="confidential"
        )
    assert exc_gw.value.cause == "private_shares_fast_loopback_proxy"

    # Allowlist enforcement
    cfg_allowlist = VisionRouterConfig(
        private_endpoint=SAMPLE_PRIVATE_VLM,
        trusted_private_endpoints=("http://10.0.0.99:18080/v1/chat/completions",),
    )
    with pytest.raises(PrivacyBlockedError) as exc_allow:
        VisionRouter(cfg_allowlist, post_fn=lambda *a: {}).call(
            prompt="hi", png_bytes=b"png", classification="confidential"
        )
    assert exc_allow.value.cause == "private_endpoint_not_trusted"


def test_external_private_endpoint_rejected_for_confidential() -> None:
    cfg = VisionRouterConfig(private_endpoint="https://api.example.com/v1/chat/completions")
    router = VisionRouter(cfg, post_fn=lambda *a: {})
    with pytest.raises(PrivacyBlockedError):
        router.call(prompt="hi", png_bytes=b"png", classification="owner_only")


def test_public_and_internal_allow_fast_tier_and_fallback() -> None:
    called: list[str] = []

    def flaky_post(endpoint: str, payload: dict, timeout_s: float) -> dict:
        called.append(endpoint)
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
        if endpoint == SAMPLE_PRIVATE_VLM:
            raise RuntimeError("gpu_heavy")
        return {"choices": [{"message": {"content": '{"speech":"好了","annotations":[]}'}}]}

    router = VisionRouter(
        VisionRouterConfig(
            private_endpoint=SAMPLE_PRIVATE_VLM,
            fast_endpoint=SAMPLE_FAST_VLM,
            prefer_fast=False,
            allow_fast_fallback=True,
        ),
        post_fn=flaky_post,
    )
    resp = router.call(prompt="描述界面", png_bytes=b"png", classification="internal")
    assert resp.tier == "fast"
    assert resp.fallback_used is True
    assert called == [SAMPLE_PRIVATE_VLM, SAMPLE_FAST_VLM]

    called.clear()
    router.update_config(prefer_fast=True)
    resp2 = router.call(prompt="描述界面", png_bytes=b"png", classification="public")
    assert resp2.tier == "fast"
    assert resp2.fallback_used is False
    assert called == [SAMPLE_FAST_VLM]


def test_vlm_payload_always_disables_thinking() -> None:
    payload = build_vlm_payload(model="local-vlm", prompt="分析", png_bytes=b"abc")
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


# ---------------------------------------------------------------------------
# 3. Click-through annotation overlay, X11 64-bit ctypes, & anti-self-occlusion
# ---------------------------------------------------------------------------


def test_x11_shape_ctypes_signatures_configured() -> None:
    import ctypes

    fake_x11 = SimpleNamespace(
        XOpenDisplay=SimpleNamespace(),
        XFlush=SimpleNamespace(),
        XCloseDisplay=SimpleNamespace(),
    )
    fake_xext = SimpleNamespace(XShapeCombineRectangles=SimpleNamespace())
    configure_x11_shape_functions(fake_x11, fake_xext)

    assert fake_x11.XOpenDisplay.argtypes == [ctypes.c_char_p]
    assert fake_x11.XOpenDisplay.restype is ctypes.c_void_p
    assert fake_x11.XFlush.argtypes == [ctypes.c_void_p]
    assert fake_x11.XFlush.restype is ctypes.c_int
    assert fake_x11.XCloseDisplay.argtypes == [ctypes.c_void_p]
    assert fake_x11.XCloseDisplay.restype is ctypes.c_int
    assert fake_xext.XShapeCombineRectangles.argtypes == [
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
    assert fake_xext.XShapeCombineRectangles.restype is None


def test_overlay_geometry_logical_and_negative_offsets_and_transparent_backdrop() -> None:
    mon_neg = MonitorGeometry(id=5, name="DP-LEFT", x=-1920, y=-100, width=3840, height=2160, scale=2.0)
    assert format_overlay_geometry(mon_neg) == "1920x1080-1920-100"
    assert "+-" not in format_overlay_geometry(mon_neg)
    assert TRANSPARENT_KEY_COLOR != "#000000"

    rects = compute_annotation_bounding_rects(
        [
            {"kind": "box", "x": 100, "y": 200, "width": 300, "height": 120, "label": "提交"},
            {"kind": "arrow", "x": 50, "y": 50, "x2": 100, "y2": 200, "label": "这里"},
            {"kind": "badge", "x": 120, "y": 220, "step": 1},
        ]
    )
    assert len(rects) >= 7
    # Ensure box uses hollow outline strips rather than a single fullscreen rect
    assert all(w < 1920 or h < 1080 for _, _, w, h in rects)


def test_annotation_overlay_reuses_registered_identity_and_guards_capture() -> None:
    state = AnnotationOverlayState(default_ttl_ms=5000)
    assert state.window_class == OVERLAY_WINDOW_CLASS == "Recordian Overlay"
    assert state.window_title == OVERLAY_WINDOW_TITLE == "Recordian Overlay"
    assert state.no_focus is True
    assert state.click_through is True

    mon = parse_monitors([SAMPLE_MONITORS_JSON[1]])[0]  # DP-1 1920x1080 logical
    mapper = CoordinateMapper(mon)
    items = [
        AnnotationItem(kind="box", x=0.1, y=0.2, width=0.25, height=0.1, label="提交按钮"),
        AnnotationItem(kind="arrow", x=0.05, y=0.05, x2=0.1, y2=0.2, label="这里"),
        AnnotationItem(kind="badge", x=0.1, y=0.2, step=1),
    ]

    # Attach fake ClickThroughAnnotationOverlay sync callback
    win_events: list[str] = []
    fake_overlay = ClickThroughAnnotationOverlay.__new__(ClickThroughAnnotationOverlay)
    fake_overlay.state = state
    fake_overlay._last_mapper = mapper
    fake_overlay._syncing = False
    fake_overlay._on_visibility_change = None
    fake_overlay._has_colorkey_transparency = True
    fake_overlay._apply_x11_shape_masks = lambda bounding_rects=None: True  # type: ignore[method-assign]
    fake_overlay.canvas = SimpleNamespace(
        delete=lambda _: None,
        create_rectangle=lambda *a, **kw: None,
        create_text=lambda *a, **kw: None,
        create_line=lambda *a, **kw: None,
        create_oval=lambda *a, **kw: None,
    )
    fake_overlay.window = SimpleNamespace(
        geometry=lambda g: win_events.append(f"geom:{g}"),
        withdraw=lambda: win_events.append("withdraw"),
        deiconify=lambda: win_events.append("deiconify"),
    )
    state.add_sync_callback(fake_overlay._on_state_sync)

    state.set_annotations(items, monitor_name="DP-1", now_ms=1000.0)
    assert state.visible is True
    assert "geom:1920x1080+0+0" in win_events
    assert win_events[-1] == "deiconify"
    cmds = state.to_render_commands(mapper)
    assert len(cmds) == 3
    assert cmds[0]["x"] == pytest.approx(192.0)
    assert cmds[0]["width"] == pytest.approx(480.0)
    assert cmds[1]["x2"] == pytest.approx(192.0)
    assert cmds[2]["step"] == 1

    win_events.clear()
    with state.capture_guard(now_ms=2000.0):
        assert state.suppressed_for_capture is True
        assert state.visible is False
        assert state.to_render_commands(mapper) == []
        assert "withdraw" in win_events
    assert state.suppressed_for_capture is False
    assert state.visible is True
    assert win_events[-1] == "deiconify"
    assert state.capture_hide_count == 1
    assert state.capture_restore_count == 1

    # Expiry auto-fades
    assert state.tick(now_ms=5999.0) is False
    assert state.tick(now_ms=6001.0) is True
    assert state.visible is False
    assert state.last_clear_reason == "expired"

    # Emergency clear wipes immediately even mid-capture
    state.set_annotations(items, monitor_name="DP-1", now_ms=7000.0)
    state.suspend_for_capture()
    state.emergency_clear()
    assert state.visible is False
    assert state.suppressed_for_capture is False
    assert state.items == ()
    assert state.last_clear_reason == "emergency_stop"


# ---------------------------------------------------------------------------
# 4. Hyprland v0.57.2 Lua control backend, strict checks, & physical kill-switch
# ---------------------------------------------------------------------------


def test_hyprland_lua_commands_never_use_legacy_movecursor() -> None:
    move_cmd = build_hyprland_cursor_move_cmd(1234.6, 567.2)
    assert move_cmd == ["hyprctl", "dispatch", "hl.dsp.cursor.move({ x = 1235, y = 567 })"]
    assert "movecursor" not in " ".join(move_cmd)
    focus_cmd = build_hyprland_focus_last_cmd()
    assert focus_cmd == ["hyprctl", "dispatch", "hl.dsp.focus({ last = true })"]
    with pytest.raises(ValueError, match="finite"):
        build_hyprland_cursor_move_cmd(float("nan"), 10.0)


def test_desktop_controller_prefers_cua_and_reports_wlrctl_install_hint() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    ctrl_cua = HyprlandDesktopController(
        which_fn=lambda name: "/usr/local/bin/cua-driver" if name == "cua-driver" else None,
        run_fn=fake_run,
    )
    assert ctrl_cua.click(100, 200, ref="@btn1").backend == "cua-driver"
    assert calls[-1] == ["/usr/local/bin/cua-driver", "click", "--", "@btn1"]

    # Fallback without cua-driver and without wlrctl (hyprctl available)
    calls.clear()
    ctrl_fb = HyprlandDesktopController(
        which_fn=lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else None,
        run_fn=fake_run,
    )
    mv = ctrl_fb.move_cursor(300, 400)
    assert mv.ok is True and mv.backend == "hyprctl-lua"
    assert calls[-1] == ["/usr/bin/hyprctl", "dispatch", "hl.dsp.cursor.move({ x = 300, y = 400 })"]
    clk = ctrl_fb.click(300, 400)
    assert clk.ok is False
    assert clk.error == "missing_wlrctl"
    assert clk.install_hint == WLRCTL_INSTALL_HINT == "omarchy pkg aur add wlrctl"
    scr = ctrl_fb.scroll(3)
    assert scr.ok is False and scr.install_hint == "omarchy pkg aur add wlrctl"


def test_desktop_controller_ref_failure_never_blind_clicks_and_validates_inputs() -> None:
    calls: list[list[str]] = []

    def failing_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "element not found")

    ctrl = HyprlandDesktopController(
        which_fn=lambda name: f"/usr/bin/{name}" if name in {"cua-driver", "wlrctl", "hyprctl"} else None,
        run_fn=failing_run,
    )
    res = ctrl.click(ref="@missing")
    assert res.ok is False
    assert res.error.startswith("ref_click_failed:@missing:")
    # MUST NOT fall back to wlrctl pointer click!
    assert all("wlrctl" not in c[0] for c in calls)

    # Validation guards (CLI injection / bad button / NaN / Inf)
    assert ctrl.click(10, 20, button="--bad").ok is False
    assert ctrl.click(ref="-rf").ok is False
    assert ctrl.click(10, None).ok is False
    assert ctrl.scroll(float("nan")).ok is False
    assert ctrl.scroll(float("inf")).ok is False
    assert ctrl.move_cursor(float("nan"), 10).ok is False

    # Subprocess exceptions return structured DesktopActionResult
    def raising_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, timeout=1.0)

    ctrl_err = HyprlandDesktopController(
        which_fn=lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else None,
        run_fn=raising_run,
    )
    mv_err = ctrl_err.move_cursor(10, 20)
    assert mv_err.ok is False
    assert "TimeoutExpired" in mv_err.error

    # strict positive hyprctl stdout == "ok" check + missing hyprctl
    ctrl_missing = HyprlandDesktopController(which_fn=lambda name: None, run_fn=failing_run)
    assert ctrl_missing.move_cursor(10, 20).error == "missing_hyprctl"

    for bad_out in ("", "syntax error 3", "unknown dispatcher"):
        ctrl_bad = HyprlandDesktopController(
            which_fn=lambda name: "/usr/bin/hyprctl" if name == "hyprctl" else ("/usr/bin/wlrctl" if name == "wlrctl" else None),
            run_fn=lambda cmd, out=bad_out: subprocess.CompletedProcess(cmd, 0, out, ""),
        )
        clk = ctrl_bad.click(100, 200)
        assert clk.ok is False
        assert clk.backend == "hyprctl-lua"


def test_desktop_controller_delegates_text_to_recordian_committer() -> None:
    committed: list[str] = []

    class FakeCommitter:
        def commit(self, text: str) -> CommitResult:
            committed.append(text)
            return CommitResult(backend="fcitx", committed=True, detail="ok")

    ctrl = HyprlandDesktopController(text_committer=FakeCommitter(), which_fn=lambda _: None)
    res = ctrl.type_text("你好世界")
    assert res.ok is True and res.backend == "fcitx"
    assert committed == ["你好世界"]


def test_physical_kill_switch_cursor_takeover_and_control_socket(tmp_path: Path) -> None:
    aborts: list[str] = []
    guard = EmergencyStopGuard(displacement_threshold_px=40.0, on_abort=aborts.append)
    guard.record_intended_cursor(500, 500)
    assert guard.check_cursor_takeover(520, 510) is False
    assert guard.check_cursor_takeover(560, 500) is True
    assert guard.is_triggered is True
    assert len(aborts) == 1
    assert aborts[0].startswith("cursor_takeover:")

    # Controller refuses further actions once tripped
    ctrl = HyprlandDesktopController(kill_switch=guard, which_fn=lambda _: None)
    res = ctrl.move_cursor(100, 100)
    assert res.ok is False and res.backend == "kill_switch"

    # Control socket emergency-stop action
    sock_aborts: list[str] = []
    sock_path = tmp_path / "private" / "control.sock"
    with ControlServer(
        lambda _: None,
        lambda _: None,
        set(),
        set(),
        None,
        path=sock_path,
        on_emergency_stop=lambda: sock_aborts.append("hotkey"),
    ) as server:
        t = threading.Thread(target=server.poll)
        t.start()
        assert send_action("emergency-stop", path=sock_path) == "ok"
        t.join(2)
    assert sock_aborts == ["hotkey"]


def test_parse_actions_and_annotations_tolerate_malformed_values() -> None:
    actions = parse_actions(
        [
            {"type": "click", "x": "abc", "y": 0.5},
            {"type": "click", "x": float("nan"), "y": 0.5},
            {"type": "scroll", "dy": "inf"},
            {"type": "click", "x": 0.2, "y": 0.3, "button": "--evil"},
            {"type": "click", "x": 0.4, "y": 0.6, "button": "left", "risk": "safe"},
        ]
    )
    assert len(actions) == 1
    assert actions[0].x == pytest.approx(0.4)
    assert actions[0].y == pytest.approx(0.6)

    anns = parse_annotations(
        [
            {"kind": "box", "x": float("nan"), "y": 0.1, "width": 0.2, "height": 0.2},
            {"kind": "badge", "x": 0.5, "y": 0.5, "step": 2},
        ]
    )
    assert len(anns) == 1
    assert anns[0].step == 2


def test_assess_action_safety_fail_closed_and_chinese_verbs_and_jev_locality(monkeypatch: pytest.MonkeyPatch) -> None:
    # Chinese high-risk verb requires confirmation
    zh_action = PlannedAction(action_type="type", text="执行删除操作", risk="safe")
    allowed, reason = assess_action_safety(zh_action, confirm_fn=None)
    assert allowed is False and reason == "confirmation_required"

    # jev_judge returning {} / None / unknown / raising must fail closed (with local SEMIF_BASE_URL)
    monkeypatch.setenv("SEMIF_BASE_URL", "http://127.0.0.1:42171")
    safe_act = PlannedAction(action_type="click", x=0.5, y=0.5, risk="safe")
    for judge_return in ({}, None, {"safety": "maybe"}):
        ok, why = assess_action_safety(
            safe_act,
            jev_judge_fn=lambda *a, jr=judge_return, **kw: jr,
            confirm_fn=None,
        )
        assert ok is False and why == "confirmation_required"

    def boom_judge(*a, **kw):
        raise RuntimeError("judge crashed")

    ok, why = assess_action_safety(safe_act, jev_judge_fn=boom_judge, confirm_fn=None)
    assert ok is False and why == "confirmation_required"

    # Confidential session blocks public SEMIF_BASE_URL without calling judge
    monkeypatch.setenv("SEMIF_BASE_URL", "https://judge.example.com")
    invoked = False

    def spy_judge(*a, **kw):
        nonlocal invoked
        invoked = True
        return {"safety": "safe"}

    ok, why = assess_action_safety(
        safe_act,
        jev_judge_fn=spy_judge,
        confirm_fn=None,
        classification="confidential",
    )
    assert invoked is False
    assert ok is False and why == "confirmation_required"


def test_vision_planner_mentor_post_vlm_kill_switch_and_multistep_feedback() -> None:
    spoken: list[str] = []
    overlay = AnnotationOverlayState()
    mon = parse_monitors([SAMPLE_MONITORS_JSON[1]])[0]
    capture = ScreenCapture(monitor=mon, png_bytes=b"png", capture_ms=10.0)
    acted: list[str] = []

    class FakeController:
        def move_cursor(self, x, y):
            acted.append(f"move:{x:.0f},{y:.0f}")
            return DesktopActionResult(ok=True, backend="fake", action="move")

        def click(self, x=None, y=None, button="left", ref=""):
            acted.append(f"click:{x:.0f},{y:.0f}")
            return DesktopActionResult(ok=True, backend="fake", action="click")

        def scroll(self, dy, dx=0):
            acted.append("scroll")
            return DesktopActionResult(ok=True, backend="fake", action="scroll")

        def type_text(self, text):
            acted.append(f"type:{text}")
            return DesktopActionResult(ok=True, backend="fake", action="type")

        def focus_last(self):
            acted.append("focus_last")
            return DesktopActionResult(ok=True, backend="fake", action="focus_last")

    # External kill_switch still gets planner abort callback registered
    ext_guard = EmergencyStopGuard()
    mentor_reply = json.dumps(
        {
            "speech": "请点击右上角按钮。",
            "annotations": [{"kind": "box", "x": 0.5, "y": 0.5, "width": 0.1, "height": 0.1, "label": "按钮"}],
        }
    )
    stopped_reasons: list[str] = []
    router = VisionRouter(
        VisionRouterConfig(mode="mentor", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=lambda ep, pl, t: {"choices": [{"message": {"content": mentor_reply}}]},
    )
    planner = VisionPlanner(
        router,
        overlay=overlay,
        controller=FakeController(),  # type: ignore[arg-type]
        kill_switch=ext_guard,
        speak_fn=spoken.append,
        stop_speech_fn=stopped_reasons.append,
    )
    res = planner.run_mentor(prompt="怎么提交？", capture_fn=lambda: capture)
    assert res.done is True
    assert res.speech == "请点击右上角按钮。"
    assert len(res.annotations) == 1
    assert acted == []
    assert spoken == ["请点击右上角按钮。"]

    # Tripping external kill switch clears overlay and stops speech
    ext_guard.trigger("hotkey")
    assert overlay.visible is False
    assert overlay.last_clear_reason == "emergency_stop"
    assert stopped_reasons == ["hotkey"]

    # Empty annotations clear stale overlay
    ext_guard.reset()
    overlay.set_annotations([AnnotationItem(kind="badge", x=0.5, y=0.5, step=1)], monitor_name="DP-1")
    router_empty = VisionRouter(
        VisionRouterConfig(mode="mentor", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=lambda ep, pl, t: {"choices": [{"message": {"content": '{"speech":"无","annotations":[]}'}}]},
    )
    planner_empty = VisionPlanner(router_empty, overlay=overlay, controller=FakeController())  # type: ignore[arg-type]
    planner_empty.run_mentor(prompt="clear", capture_fn=lambda: capture)
    assert overlay.visible is False
    assert overlay.last_clear_reason == "empty_annotations"

    # In-flight kill switch during VLM call blocks overlay, speech, and actions
    guard_inflight = EmergencyStopGuard()
    spoken.clear()
    acted.clear()

    def trip_during_call(ep, pl, t):
        guard_inflight.trigger("mid_flight")
        return {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "speech": "不应该播报",
                                "annotations": [{"kind": "badge", "x": 0.5, "y": 0.5, "step": 1}],
                                "actions": [{"type": "click", "x": 0.5, "y": 0.5, "risk": "safe"}],
                            }
                        )
                    }
                }
            ]
        }

    router_trip = VisionRouter(
        VisionRouterConfig(mode="act", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=trip_during_call,
    )
    planner_trip = VisionPlanner(
        router_trip,
        overlay=overlay,
        controller=FakeController(),  # type: ignore[arg-type]
        kill_switch=guard_inflight,
        speak_fn=spoken.append,
    )
    hist_trip = planner_trip.run_execution_loop(prompt="测试急停", capture_fn=lambda: capture, max_steps=2)
    assert hist_trip[0].aborted is True
    assert hist_trip[0].abort_reason == "mid_flight"
    assert spoken == []
    assert acted == []
    assert overlay.visible is False

    # user_rejected and denied_by_jev_judge in execution loop
    acted.clear()
    risky_reply = json.dumps(
        {
            "speech": "准备删除文件",
            "actions": [{"type": "type", "text": "rm -rf /tmp/foo", "risk": "confirm", "reason": "delete"}],
        }
    )
    router_risky = VisionRouter(
        VisionRouterConfig(mode="act", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=lambda ep, pl, t: {"choices": [{"message": {"content": risky_reply}}]},
    )
    planner_reject = VisionPlanner(
        router_risky,
        overlay=overlay,
        controller=FakeController(),  # type: ignore[arg-type]
        confirm_fn=lambda action: False,
    )
    hist_reject = planner_reject.run_execution_loop(prompt="清理", capture_fn=lambda: capture, max_steps=3)
    assert len(hist_reject) == 1
    assert hist_reject[0].aborted is True
    assert hist_reject[0].abort_reason == "user_rejected"
    assert acted == []

    safe_reply = json.dumps({"speech": "点击", "actions": [{"type": "click", "x": 0.5, "y": 0.5, "risk": "safe"}]})
    router_deny = VisionRouter(
        VisionRouterConfig(mode="act", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=lambda ep, pl, t: {"choices": [{"message": {"content": safe_reply}}]},
    )
    planner_deny = VisionPlanner(
        router_deny,
        overlay=overlay,
        controller=FakeController(),  # type: ignore[arg-type]
        jev_judge_fn=lambda *a, **kw: {"safety": "deny"},
        jev_endpoint="http://127.0.0.1:42171",
    )
    hist_deny = planner_deny.run_execution_loop(prompt="点击", capture_fn=lambda: capture)
    assert hist_deny[0].aborted is True
    assert hist_deny[0].abort_reason == "denied_by_jev_judge"
    assert acted == []

    # Multi-step execution feeds step 1 outcome into step 2 prompt
    prompts_seen: list[str] = []

    def two_step_post(ep, pl, t):
        text = pl["messages"][1]["content"][0]["text"]
        prompts_seen.append(text)
        if len(prompts_seen) == 1:
            return {"choices": [{"message": {"content": '{"speech":"s1","actions":[{"type":"click","x":0.5,"y":0.5,"risk":"safe"}]}'}}]}
        return {"choices": [{"message": {"content": '{"speech":"s2","done":true,"actions":[]}'}}]}

    router_multi = VisionRouter(
        VisionRouterConfig(mode="act", private_endpoint=SAMPLE_PRIVATE_VLM),
        post_fn=two_step_post,
    )
    planner_multi = VisionPlanner(
        router_multi,
        overlay=overlay,
        controller=FakeController(),  # type: ignore[arg-type]
        jev_judge_fn=lambda *a, **kw: {"safety": "safe"},
        jev_endpoint="http://127.0.0.1:42171",
    )
    hist_multi = planner_multi.run_execution_loop(prompt="多步", capture_fn=lambda: capture, max_steps=3)
    assert len(hist_multi) == 2
    assert "Previous steps:" in prompts_seen[1]
    assert "click:ok" in prompts_seen[1]
    assert acted == ["click:960,540"]


def test_build_vision_runtime_wires_default_cursorpos_and_hotkey_dictate_emergency_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RECORDIAN_TTS_VOICE", raising=False)
    guard, overlay, player, planner = build_vision_runtime()
    assert player is None
    assert planner.controller._cursorpos_fn is not None
    overlay.set_annotations([AnnotationItem(kind="badge", x=0.5, y=0.5, step=1)], monitor_name="DP-1")
    guard.trigger("test")
    assert overlay.visible is False
    # Verify hotkey_dictate wires on_emergency_stop into ControlServer
    src = Path(__file__).resolve().parent.parent / "src" / "recordian" / "hotkey_dictate.py"
    text = src.read_text(encoding="utf-8")
    assert "on_emergency_stop=_on_emergency_stop" in text
    assert "build_vision_runtime()" in text


# ---------------------------------------------------------------------------
# 5. OpenAI-compatible HTTP TTS client, barge-in, timeout reap, & privacy
# ---------------------------------------------------------------------------


def test_tts_config_and_payload_require_explicit_voice_forbid_alloy() -> None:
    assert DEFAULT_TTS_VOICE == ""
    cfg = TTSConfig(voice=SAMPLE_TTS_VOICE, model="local-tts")
    assert cfg.voice == SAMPLE_TTS_VOICE
    assert cfg.model == "local-tts"
    payload = build_tts_payload("你好，我是语音助手。", cfg)
    assert payload == {
        "model": "local-tts",
        "input": "你好，我是语音助手。",
        "voice": SAMPLE_TTS_VOICE,
        "response_format": "wav",
    }
    with pytest.raises(ValueError, match="forbidden"):
        TTSConfig(voice="alloy")
    with pytest.raises(ValueError, match="forbidden"):
        TTSConfig(voice="")
    # require_local_endpoint blocks external URLs
    with pytest.raises(ValueError, match="forbidden"):
        TTSConfig(
            endpoint="https://tts.example.com/v1/audio/speech",
            voice=SAMPLE_TTS_VOICE,
            require_local_endpoint=True,
        )


def test_tts_http_synthesize_and_sigterm_barge_in_and_proxy_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    wav_data = _make_wav_bytes(0.05)
    received: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(wav_data)))
            self.end_headers()
            self.wfile.write(wav_data)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    spawned: list[subprocess.Popen[bytes]] = []
    started_evt = threading.Event()

    def fake_popen(cmd, **kwargs):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, lambda *_: exit(0)); time.sleep(10)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spawned.append(proc)
        started_evt.set()
        return proc

    player = HttpTTSPlayer(
        TTSConfig(
            endpoint=f"http://127.0.0.1:{port}/v1/audio/speech",
            model="local-tts",
            voice=SAMPLE_TTS_VOICE,
            require_local_endpoint=True,
        ),
        popen_fn=fake_popen,
    )
    try:
        speak_agent_text("测试播报打断", player)
        assert started_evt.wait(timeout=3.0)
        assert received and received[0]["voice"] == SAMPLE_TTS_VOICE
        assert received[0]["model"] == "local-tts"
        cancel_ms = stop_agent_speech(player, reason="vad_barge_in")
        assert cancel_ms < 1000.0
        assert spawned[0].poll() is not None
        assert spawned[0].pid in player.interrupted_pids
        assert player.last_interrupt_reason == "vad_barge_in"
    finally:
        player.close()
        server.shutdown()
        server.server_close()

    # Closed player rejects new speak/enqueue
    with pytest.raises(RuntimeError, match="closed"):
        player.speak("after close")
    with pytest.raises(RuntimeError, match="closed"):
        player.enqueue("after close")


def test_tts_timeout_kills_and_reaps_subprocess_and_non_wav_and_bounded_pids() -> None:
    events: list[str] = []

    class FakeProc:
        def __init__(self, *a, **kw):
            self.pid = 4242
            self.stdin = io.BytesIO()
            self._wait_calls = 0

        def poll(self):
            return None

        def wait(self, timeout=None):
            self._wait_calls += 1
            if self._wait_calls == 1:
                raise subprocess.TimeoutExpired("pw-play", timeout or 1.0)
            events.append("wait_reap")
            return -9

        def kill(self):
            events.append("kill")

        def send_signal(self, sig):
            events.append(f"sig:{sig}")

    player = HttpTTSPlayer(
        TTSConfig(endpoint="http://127.0.0.1:18080/v1/audio/speech", voice=SAMPLE_TTS_VOICE, response_format="mp3"),
        popen_fn=FakeProc,
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            player._play_wav_bytes(b"ID3mp3bytes", 0)
        assert events == ["kill", "wait_reap"]
        for i in range(200):
            player._record_interrupted_pid(i)
        assert len(player.interrupted_pids) == 128
    finally:
        player.close()


def test_tts_interrupt_closes_inflight_http_socket() -> None:
    connected = threading.Event()
    release = threading.Event()

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def stall_server():
        try:
            conn, _ = listener.accept()
            with conn:
                connected.set()
                release.wait(timeout=5.0)
        except OSError:
            pass

    srv = threading.Thread(target=stall_server, daemon=True)
    srv.start()

    player = HttpTTSPlayer(
        TTSConfig(endpoint=f"http://127.0.0.1:{port}/v1/audio/speech", voice=SAMPLE_TTS_VOICE, timeout_s=5.0)
    )
    errors: list[Exception] = []

    def do_synth():
        try:
            player.synthesize("长时间请求测试")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=do_synth, daemon=True)
    worker.start()
    try:
        assert connected.wait(timeout=2.0)
        t0 = time.perf_counter()
        player.interrupt(reason="user_spoke")
        worker.join(timeout=1.5)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert not worker.is_alive()
        assert elapsed_ms < 1000.0
        assert errors
    finally:
        release.set()
        listener.close()
        player.close()


def test_tts_concurrent_speak_and_interrupt_no_deadlock() -> None:
    player = HttpTTSPlayer(
        TTSConfig(endpoint="http://127.0.0.1:1/v1/audio/speech", voice=SAMPLE_TTS_VOICE, timeout_s=0.2)
    )
    errors: list[Exception] = []

    def spam_speak():
        for i in range(40):
            try:
                player.speak(f"第{i}句")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    def spam_interrupt():
        for i in range(40):
            try:
                player.interrupt(reason=f"r{i}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    t1 = threading.Thread(target=spam_speak)
    t2 = threading.Thread(target=spam_interrupt)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    player.close()
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == []


# ---------------------------------------------------------------------------
# 6. Hardening Tests
# ---------------------------------------------------------------------------


def _make_agent_hub(tmp_path: Path, *, vision_planner: VisionPlanner | None = None, tts_player=None):
    from recordian.agent_entry import AgentHub

    exe = tmp_path / "fake_agent.sh"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = tmp_path / "agents.json"
    cfg.write_text(
        json.dumps(
            {
                "default_agent": "a1",
                "instances": [
                    {
                        "id": "a1",
                        "name": "TestAgent",
                        "kind": "hermes",
                        "executable": str(exe),
                        "workspace": str(ws),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class BlockingAdapter:
        def run(self, instance, text, session_id, cancel, on_event):
            while not cancel.is_set():
                time.sleep(0.01)
            raise InterruptedError("cancelled")

    return AgentHub(
        cfg,
        tmp_path / "agent-tasks.json",
        adapters={"hermes": BlockingAdapter},
        vision_planner=vision_planner,
        tts_player=tts_player,
    )


def test_p1_1_cancel_text_task_does_not_latch_vision_and_mentor_ignores_cursor_move(tmp_path: Path) -> None:
    guard = EmergencyStopGuard(displacement_threshold_px=30.0)
    cursor_pos = [(100.0, 100.0)]

    def fake_cursorpos() -> tuple[float, float]:
        return cursor_pos[0]

    ctrl = HyprlandDesktopController(
        kill_switch=guard,
        which_fn=lambda _: None,
        cursorpos_fn=fake_cursorpos,
    )
    mon = parse_monitors([SAMPLE_MONITORS_JSON[1]])[0]
    png = _make_png_header(1280, 720)
    round_num = [0]

    def vlm_post(ep: str, pl: dict, t: float) -> dict:
        round_num[0] += 1
        # Simulate user moving mouse freely during VLM inference
        cursor_pos[0] = (900.0, 900.0)
        return {"choices": [{"message": {"content": '{"speech":"请看这里","annotations":[]}'}}]}

    router = VisionRouter(VisionRouterConfig(mode="mentor", private_endpoint=SAMPLE_PRIVATE_VLM), post_fn=vlm_post)
    planner = VisionPlanner(router, controller=ctrl, kill_switch=guard)
    hub = _make_agent_hub(tmp_path, vision_planner=planner)
    capture_kwargs = {
        "query_fn": lambda subj: SAMPLE_MONITORS_JSON if subj == "monitors" else {"x": 100, "y": 100},
        "run_fn": lambda cmd: png,
    }
    try:
        # 1) Cancelling an ordinary text task MUST NOT trip vision kill_switch
        hub.submit("普通文本任务", "a1")
        hub.cancel("a1")
        assert guard.is_triggered is False

        # 2) Subsequent mentor run succeeds even while cursor moves far (mentor ignores cursor_takeover)
        res1 = hub.run_vision("看下屏幕", mode="mentor", capture_kwargs=capture_kwargs)
        assert not isinstance(res1, list)
        assert res1.aborted is False
        assert res1.done is True
        assert res1.speech == "请看这里"
        assert guard.is_triggered is False

        # 3) Mid-flight emergency stop aborts Round 1, then Round 2 auto-resets and succeeds
        def aborting_post(ep: str, pl: dict, t: float) -> dict:
            guard.trigger("hotkey_stop")
            return {"choices": [{"message": {"content": '{"speech":"blocked","annotations":[]}'}}]}

        router._post = aborting_post
        aborted_res = hub.run_vision("第1轮急停", mode="mentor", capture_kwargs=capture_kwargs)
        assert not isinstance(aborted_res, list)
        assert aborted_res.aborted is True
        assert aborted_res.abort_reason == "hotkey_stop"
        assert guard.is_triggered is True

        # Round 2 user-initiated run_vision auto-resets prior-round kill_switch
        router._post = vlm_post
        res2 = hub.run_vision("第2轮恢复", mode="mentor", capture_kwargs=capture_kwargs)
        assert not isinstance(res2, list)
        assert res2.aborted is False
        assert res2.done is True
        assert res2.speech == "请看这里"

        # 4) In act mode, moving cursor mid-flight DOES trigger cursor_takeover abort
        cursor_pos[0] = (100.0, 100.0)
        act_capture = ScreenCapture(monitor=mon, png_bytes=png, capture_ms=5.0)
        act_hist = planner.run_execution_loop(prompt="操控测试", capture_fn=lambda: act_capture, max_steps=2)
        assert len(act_hist) == 1
        assert act_hist[0].aborted is True
        assert act_hist[0].abort_reason.startswith("cursor_takeover:")
    finally:
        hub.close()


def test_p1_2_jev_confidential_requires_local_semif_and_strips_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from recordian.jev_judge import request_jev_choices

    safe_act = PlannedAction(action_type="click", x=0.5, y=0.5, risk="safe")

    # 1) Unset SEMIF_BASE_URL under confidential/owner_only/unknown -> skip jev_judge_fn & fail-closed confirm
    monkeypatch.delenv("SEMIF_BASE_URL", raising=False)
    for cls in ("confidential", "owner_only", "unknown_level"):
        called = False

        def spy(*a, **kw):
            nonlocal called
            called = True
            return {"safety": "safe"}

        ok, reason = assess_action_safety(safe_act, jev_judge_fn=spy, confirm_fn=None, classification=cls)
        assert called is False
        assert ok is False
        assert reason == "confirmation_required"

    # 2) Local SEMIF_BASE_URL + poisoned proxy env -> request_jev_choices strips ALL proxy vars in child env
    seen_env_path = tmp_path / "child_env.json"
    fake_jev = tmp_path / "fake_jev.py"
    fake_jev.write_text(
        f"""import json, os, sys
sys.stdin.buffer.read()
keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "SEMIF_BASE_URL")
open({str(seen_env_path)!r}, "w", encoding="utf-8").write(json.dumps({{k: os.environ.get(k) for k in keys}}))
ans = {{"type": "choice", "choice": "safe", "probabilities": {{"safe": 0.95, "confirm": 0.03, "deny": 0.02}}}}
sys.stdout.write(json.dumps({{"answers": {{"safety": ans}}}}))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("SEMIF_BASE_URL", "http://127.0.0.1:42171")
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(var, "http://198.51.100.10:8888")

    def real_local_jev(timeout_s, state, questions, **kwargs):
        return request_jev_choices(timeout_s, state, questions, argv=[sys.executable, str(fake_jev)], **kwargs)

    ok, reason = assess_action_safety(
        safe_act,
        jev_judge_fn=real_local_jev,
        confirm_fn=None,
        classification="confidential",
    )
    assert ok is True and reason == "approved"
    child_env = json.loads(seen_env_path.read_text(encoding="utf-8"))
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert child_env[var] is None
    assert child_env["SEMIF_BASE_URL"] == "http://127.0.0.1:42171"


def test_p1_3_agent_reply_tts_blocks_public_endpoint_for_confidential(monkeypatch: pytest.MonkeyPatch) -> None:
    from recordian.agent_feedback import should_require_local_tts
    from recordian.hotkey_dictate import _speak_agent_task_reply

    # Even if cloud TTS env is set, confidential/owner_only/missing classification stays locked to local
    monkeypatch.setenv("RECORDIAN_TTS_ALLOW_CLOUD", "1")
    assert should_require_local_tts("confidential") is True
    assert should_require_local_tts("owner_only") is True
    assert should_require_local_tts(None) is True
    assert should_require_local_tts("public") is False
    monkeypatch.delenv("RECORDIAN_TTS_ALLOW_CLOUD", raising=False)
    assert should_require_local_tts("public") is True

    public_player = HttpTTSPlayer(
        TTSConfig(
            endpoint="https://tts.example.com/v1/audio/speech",
            voice=SAMPLE_TTS_VOICE,
            require_local_endpoint=False,
        )
    )
    try:
        task_default = {"event_type": "finished", "status": "completed", "reply": "机密回复内容"}
        assert _speak_agent_task_reply(task_default, public_player) is None
        assert public_player._worker is None

        task_owner = {
            "event_type": "finished",
            "status": "completed",
            "reply": "极密内容",
            "classification": "owner_only",
        }
        monkeypatch.setenv("RECORDIAN_TTS_ALLOW_CLOUD", "1")
        assert _speak_agent_task_reply(task_owner, public_player) is None
        assert public_player._worker is None
    finally:
        public_player.close()


def test_p1_4_startup_fault_tolerance_real_entrypoints_and_tk_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import recordian.agent_response_overlay as aro
    from recordian.agent_entry import parse_vision_command
    from recordian.hotkey_dictate import _build_vision_control_handlers, _init_vision_runtime

    # 1) Invalid env vars never crash build_vision_runtime or _init_vision_runtime
    monkeypatch.setenv("RECORDIAN_VISION_MODE", "not-a-valid-mode")
    monkeypatch.setenv("RECORDIAN_TTS_VOICE", "alloy")
    guard, overlay, player, planner = build_vision_runtime()
    assert guard is not None
    assert overlay is not None
    assert player is None
    assert planner.router.config.mode == "mentor"

    # 2) Simulated tkinter ImportError during vision runtime init degrades gracefully without crashing daemon
    logs: list[str] = []
    monkeypatch.setattr("recordian.vision_planner.build_vision_runtime", lambda: (_ for _ in ()).throw(ImportError("No module named 'tkinter'")))
    res_tuple = _init_vision_runtime(on_log=logs.append)
    assert res_tuple == (None, None, None, None)
    assert any("vision_runtime_unavailable" in msg and "tkinter" in msg for msg in logs)

    # Headless AnnotationOverlayState still functions even if tk is None
    monkeypatch.setattr(aro, "tk", None)
    headless_state = AnnotationOverlayState()
    headless_state.set_annotations([AnnotationItem(kind="badge", x=0.5, y=0.5, step=1)], monitor_name="DP-1")
    assert headless_state.visible is True
    with pytest.raises(RuntimeError, match="tkinter"):
        ClickThroughAnnotationOverlay(SimpleNamespace())  # type: ignore[arg-type]

    # 3) Real control socket entrypoints ("vision-mentor", "vision-act") invoke AgentHub.run_vision end-to-end
    called_vision: list[tuple[str, str]] = []
    emitted: list[dict] = []

    class FakeHub:
        def run_vision(self, prompt: str, *, mode: str = "mentor", **kwargs):
            called_vision.append((mode, prompt))
            return SimpleNamespace(speech=f"ok:{mode}:{prompt}", aborted=False, abort_reason="")

    on_mentor, on_act = _build_vision_control_handlers(
        get_agent_hub=lambda: FakeHub(),
        vision_planner=None,
        emit=emitted.append,
        async_run=False,
    )
    sock_path = tmp_path / "private" / "vision.sock"
    with ControlServer(
        lambda _: None,
        lambda _: None,
        set(),
        set(),
        None,
        path=sock_path,
        on_vision_mentor=on_mentor,
        on_vision_act=on_act,
    ) as server:
        for cmd in ("vision-mentor 帮我看下这个界面", "vision-act 点击确认"):
            t = threading.Thread(target=server.poll)
            t.start()
            assert send_action(cmd, path=sock_path) == "ok"
            t.join(2)
    assert called_vision == [("mentor", "帮我看下这个界面"), ("act", "点击确认")]
    assert [e["mode"] for e in emitted if e.get("event") == "vision_result"] == ["mentor", "act"]

    # Explicit voice command prefix parsing (leaves ordinary text untouched)
    assert parse_vision_command("普通指令不触发视觉") is None
    assert parse_vision_command("视觉指导：指出提交按钮") == ("mentor", "指出提交按钮")
    assert parse_vision_command("/vision-act 点击关闭") == ("act", "点击关闭")

    # 4) ClickThroughAnnotationOverlay: cross-thread sync queues via root.after(0, ...) and never touches Tk off-thread
    mon = parse_monitors([SAMPLE_MONITORS_JSON[1]])[0]
    mapper = CoordinateMapper(mon)
    state = AnnotationOverlayState()
    ui_thread_id = threading.get_ident()
    tk_call_threads: list[int] = []
    scheduled_after: list[object] = []

    fake_overlay = ClickThroughAnnotationOverlay.__new__(ClickThroughAnnotationOverlay)
    fake_overlay.state = state
    fake_overlay._last_mapper = mapper
    fake_overlay._syncing = False
    fake_overlay._closed = False
    fake_overlay._ui_thread_id = ui_thread_id
    fake_overlay._ui_queue = __import__("queue").SimpleQueue()
    fake_overlay._on_visibility_change = None
    fake_overlay._has_colorkey_transparency = True
    fake_overlay._x11_shape_supported = True
    fake_overlay._transparency_fallback_hidden = False
    fake_overlay.root = SimpleNamespace(after=lambda delay, cb: scheduled_after.append((delay, cb)))
    fake_overlay._apply_x11_shape_masks = lambda bounding_rects=None: True  # type: ignore[method-assign]
    fake_overlay.canvas = SimpleNamespace(
        delete=lambda _: tk_call_threads.append(threading.get_ident()),
        create_rectangle=lambda *a, **kw: tk_call_threads.append(threading.get_ident()),
        create_text=lambda *a, **kw: tk_call_threads.append(threading.get_ident()),
        create_line=lambda *a, **kw: tk_call_threads.append(threading.get_ident()),
        create_oval=lambda *a, **kw: tk_call_threads.append(threading.get_ident()),
    )
    win_ops: list[str] = []
    fake_overlay.window = SimpleNamespace(
        geometry=lambda g: (tk_call_threads.append(threading.get_ident()), win_ops.append(f"geom:{g}")),
        withdraw=lambda: (tk_call_threads.append(threading.get_ident()), win_ops.append("withdraw")),
        deiconify=lambda: (tk_call_threads.append(threading.get_ident()), win_ops.append("deiconify")),
    )
    state.add_sync_callback(fake_overlay._on_state_sync)

    worker_err: list[Exception] = []

    def bg_mutate():
        try:
            state.set_annotations([AnnotationItem(kind="badge", x=0.5, y=0.5, step=1)], monitor_name="DP-1")
        except Exception as exc:  # noqa: BLE001
            worker_err.append(exc)

    wt = threading.Thread(target=bg_mutate)
    wt.start()
    wt.join(2)
    assert worker_err == []
    # ZERO Tk calls occurred on the background thread
    assert tk_call_threads == []
    assert len(scheduled_after) == 1
    assert scheduled_after[0][0] == 0
    # Draining on UI thread performs the actual Tk rendering
    assert fake_overlay.process_pending_updates() == 1
    assert all(tid == ui_thread_id for tid in tk_call_threads)
    assert "deiconify" in win_ops

    # 5) Transparency init failure -> never deiconifies opaque fullscreen curtain
    win_ops.clear()
    fake_overlay._has_colorkey_transparency = False
    fake_overlay._apply_x11_shape_masks = lambda bounding_rects=None: False  # type: ignore[method-assign]
    fake_overlay.sync(mapper)
    assert "deiconify" not in win_ops
    assert "withdraw" in win_ops
    assert fake_overlay._transparency_fallback_hidden is True


def test_p2_1_and_p2_2_wlrctl_no_double_dash_and_cua_ref_cursor_and_no_coord_fallback() -> None:
    # wlrctl pointer click / scroll omit "--" while keeping strict allowlist & finite checks
    calls: list[list[str]] = []

    def ok_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    ctrl_wlr = HyprlandDesktopController(
        which_fn=lambda name: f"/usr/bin/{name}" if name in {"hyprctl", "wlrctl"} else None,
        run_fn=ok_run,
    )
    assert ctrl_wlr.click(120, 240, button="right").ok is True
    assert calls[-1] == ["/usr/bin/wlrctl", "pointer", "click", "right"]
    assert "--" not in calls[-1]

    assert ctrl_wlr.scroll(-3, 2).ok is True
    assert calls[-1] == ["/usr/bin/wlrctl", "pointer", "scroll", "-3", "2"]
    assert "--" not in calls[-1]

    # cua-driver ref-only click refreshes intended_cursor from cursorpos_fn (prevents false takeover)
    cursor = [(100.0, 100.0)]

    def ref_click_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        cursor[0] = (820.0, 640.0)  # semantic driver moved cursor to the button
        return subprocess.CompletedProcess(cmd, 0, "clicked", "")

    guard = EmergencyStopGuard(displacement_threshold_px=40.0)
    guard.record_intended_cursor(100.0, 100.0)
    ctrl_ref = HyprlandDesktopController(
        kill_switch=guard,
        which_fn=lambda name: "/usr/bin/cua-driver" if name == "cua-driver" else None,
        run_fn=ref_click_run,
        cursorpos_fn=lambda: cursor[0],
    )
    assert ctrl_ref.click(ref="@submit").ok is True
    # Next step checks cursor takeover; must NOT false-trip because intended_cursor was refreshed to (820, 640)
    assert ctrl_ref.check_cursor_takeover() is None
    assert guard.is_triggered is False

    # cua-driver ref failure MUST NOT fall back to coordinate click even when (x, y) are also supplied
    fail_calls: list[list[str]] = []

    def fail_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        fail_calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "ref_not_found")

    ctrl_fail_both = HyprlandDesktopController(
        which_fn=lambda name: f"/usr/bin/{name}" if name in {"cua-driver", "hyprctl", "wlrctl"} else None,
        run_fn=fail_run,
    )
    res_fail = ctrl_fail_both.click(500, 600, ref="@missing-btn")
    assert res_fail.ok is False
    assert res_fail.error.startswith("ref_click_failed:@missing-btn:")
    assert len(fail_calls) == 1
    assert "cua-driver" in fail_calls[0][0]

    # Driver unavailable with ref + coords also fails closed without blind-clicking coords
    no_driver_calls: list[list[str]] = []
    ctrl_no_driver = HyprlandDesktopController(
        which_fn=lambda name: f"/usr/bin/{name}" if name in {"hyprctl", "wlrctl"} else None,
        run_fn=lambda cmd: (no_driver_calls.append(cmd), subprocess.CompletedProcess(cmd, 0, "ok", ""))[1],
    )
    res_unavail = ctrl_no_driver.click(500, 600, ref="@missing-btn")
    assert res_unavail.ok is False
    assert res_unavail.error == "ref_driver_unavailable:@missing-btn"
    assert no_driver_calls == []


def test_p2_3_private_vlm_blocks_3xx_redirect_and_lan_shared_gateway() -> None:
    # 1) LAN/Tailnet private_endpoint sharing host:port with fast_endpoint is rejected
    cfg_lan_shared = VisionRouterConfig(
        private_endpoint="http://10.0.0.2:8080/private/v1/chat/completions",
        fast_endpoint="http://10.0.0.2:8080/cloud/v1/chat/completions",
        allow_private_loopback_proxy=False,
    )
    with pytest.raises(PrivacyBlockedError) as exc_lan:
        VisionRouter(cfg_lan_shared, post_fn=lambda *a: {}).call(
            prompt="hi", png_bytes=b"png", classification="confidential"
        )
    assert exc_lan.value.cause == "private_shares_fast_lan_proxy"

    # 2) HTTP 302 redirect from local endpoint is blocked and never followed
    trap_hits: list[str] = []

    class TrapHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            trap_hits.append("POST")
            self.send_response(200)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            trap_hits.append("GET")
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    trap_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TrapHandler)
    trap_port = trap_server.server_address[1]
    trap_thread = threading.Thread(target=trap_server.serve_forever, daemon=True)
    trap_thread.start()

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{trap_port}/exfil")
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    redir_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    redir_port = redir_server.server_address[1]
    redir_thread = threading.Thread(target=redir_server.serve_forever, daemon=True)
    redir_thread.start()

    try:
        router = VisionRouter(
            VisionRouterConfig(private_endpoint=f"http://127.0.0.1:{redir_port}/v1/chat/completions")
        )
        with pytest.raises(PrivacyBlockedError) as exc_redir:
            router.call(prompt="机密画面", png_bytes=b"png", classification="confidential")
        assert "redirect" in exc_redir.value.cause.lower()
        assert trap_hits == []
    finally:
        redir_server.shutdown()
        redir_server.server_close()
        trap_server.shutdown()
        trap_server.server_close()
