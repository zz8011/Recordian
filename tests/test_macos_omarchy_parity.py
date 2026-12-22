"""Unit and fail-closed negative tests for macOS Omarchy 1:1 parity:

1. Non-activating floating orb / waveform HUD (``recordian.macos.overlay``)
2. Start/stop cue audio playback and bundle packaging (``recordian.macos.sound``)
3. 1:1 Omarchy top menu parity, atomic config patch, and busy reload guard
4. Streaming commit preview-only safety and hotword correction on macOS
"""

from __future__ import annotations

import ast
import json
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian import linux_commit
from recordian.hotword_corrector import compose_effective_hotwords
from recordian.macos import app_bundle, audio, commit, overlay, sound, status_app
from recordian.postprocess_pipeline import _apply_hotword_correction

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Floating non-activating orb / waveform HUD
# ---------------------------------------------------------------------------


def _make_fake_appkit_for_overlay():
    calls: list[tuple[str, tuple]] = []

    class _FakePanel:
        def __init__(self) -> None:
            self.style_mask = None
            self.level = None
            self.opaque = None
            self.hides_on_deactivate = None
            self.collection_behavior = None
            self.ignores_mouse_events = None
            self.content_view = None

        @classmethod
        def alloc(cls):
            return cls()

        def initWithContentRect_styleMask_backing_defer_(self, rect, mask, backing, defer):
            self.style_mask = mask
            calls.append(("initPanel", (rect, mask, backing, defer)))
            return self

        def setLevel_(self, level):
            self.level = level

        def setOpaque_(self, val):
            self.opaque = val

        def setBackgroundColor_(self, color):
            calls.append(("setBackgroundColor_", (color,)))

        def setHasShadow_(self, val):
            calls.append(("setHasShadow_", (val,)))

        def setHidesOnDeactivate_(self, val):
            self.hides_on_deactivate = val

        def setCollectionBehavior_(self, val):
            self.collection_behavior = val

        def setIgnoresMouseEvents_(self, val):
            self.ignores_mouse_events = val

        def setContentView_(self, view):
            self.content_view = view

        def setFrame_display_(self, frame, display):
            calls.append(("setFrame_display_", (frame, display)))

        def orderFrontRegardless(self):
            calls.append(("orderFrontRegardless", ()))

        def orderOut_(self, sender):
            calls.append(("orderOut_", (sender,)))

        def makeKeyAndOrderFront_(self, _sender):
            calls.append(("FORBIDDEN_makeKeyAndOrderFront_", ()))
            raise AssertionError("Floating overlay MUST NEVER call makeKeyAndOrderFront_!")

    class _FakeView:
        @classmethod
        def alloc(cls):
            return object.__new__(cls)

        def initWithFrame_(self, frame):
            self._frame = frame
            return self

        def setNeedsDisplay_(self, val):
            calls.append(("setNeedsDisplay_", (val,)))

    class _FakeNSObject:
        @classmethod
        def alloc(cls):
            return object.__new__(cls)

        def init(self):
            return self

        def performSelectorOnMainThread_withObject_waitUntilDone_(self, sel, obj, _wait):
            calls.append(("mainThread", (sel,)))
            getattr(self, sel.replace(":", "_"))(obj)

    class _FakeTimer:
        @staticmethod
        def scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(interval, target, sel, _u, _r):
            calls.append(("scheduleTimer", (interval, sel)))
            return SimpleNamespace(invalidate=lambda: calls.append(("timerInvalidate", ())))

    class _FakeNSApp:
        @staticmethod
        def activateIgnoringOtherApps_(flag):
            calls.append(("FORBIDDEN_activateIgnoringOtherApps_", (flag,)))
            raise AssertionError("Floating overlay MUST NEVER call activateIgnoringOtherApps_!")

    appkit = SimpleNamespace(
        NSWindowStyleMaskNonactivatingPanel=1 << 7,
        NSWindowStyleMaskBorderless=0,
        NSFloatingWindowLevel=3,
        NSWindowCollectionBehaviorCanJoinAllSpaces=1 << 0,
        NSWindowCollectionBehaviorFullScreenAuxiliary=1 << 8,
        NSBackingStoreBuffered=2,
        NSPanel=_FakePanel,
        NSView=_FakeView,
        NSColor=SimpleNamespace(clearColor=lambda: "clear", colorWithCalibratedRed_green_blue_alpha_=lambda *a: a),
        NSBezierPath=SimpleNamespace(),
        NSScreen=SimpleNamespace(
            mainScreen=lambda: SimpleNamespace(
                visibleFrame=lambda: SimpleNamespace(
                    origin=SimpleNamespace(x=0.0, y=0.0),
                    size=SimpleNamespace(width=1440.0, height=900.0),
                )
            )
        ),
        NSApplication=_FakeNSApp,
    )
    foundation = SimpleNamespace(
        NSObject=_FakeNSObject,
        NSTimer=_FakeTimer,
        NSMakeRect=lambda x, y, w, h: ((x, y), (w, h)),
        NSMakePoint=lambda x, y: (x, y),
    )
    objc = SimpleNamespace(super=super)
    return appkit, foundation, objc, calls


class TestMacOverlayHUD:
    def test_panel_flags_and_strict_non_activating_show_hide(self) -> None:
        appkit, foundation, objc, calls = _make_fake_appkit_for_overlay()
        hud = overlay.create_overlay_hud(appkit=appkit, foundation=foundation, objc=objc)
        panel = hud._panel

        assert panel.style_mask == ((1 << 7) | 0)
        assert panel.level == 3
        assert panel.opaque is False
        assert panel.hides_on_deactivate is False
        assert panel.collection_behavior == ((1 << 0) | (1 << 8))
        assert panel.ignores_mouse_events is True

        hud.set_state("recording", "正在聆听…")
        assert hud.is_visible() is True
        assert any(name == "orderFrontRegardless" for name, _ in calls)
        assert not any(name.startswith("FORBIDDEN_") for name, _ in calls)

        hud.close()
        assert hud.is_visible() is False
        assert any(name == "orderOut_" for name, _ in calls)
        assert any(name == "timerInvalidate" for name, _ in calls)

    def test_static_negative_never_calls_focus_stealing_selectors(self) -> None:
        src = (REPO_ROOT / "src" / "recordian" / "macos" / "overlay.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        called_attrs = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert "makeKeyAndOrderFront_" not in called_attrs
        assert "activateIgnoringOtherApps_" not in called_attrs
        assert "orderFrontRegardless" in called_attrs

    def test_state_machine_damping_and_auto_hide(self) -> None:
        now = {"t": 100.0}
        sm = overlay.OverlayStateMachine(clock=lambda: now["t"])
        assert sm.is_visible() is False

        sm.apply_daemon_event("recording_started", now=now["t"])
        assert sm.state() == "recording" and sm.is_visible() is True
        sm.apply_daemon_event("audio_level", {"level": 0.85}, now=now["t"])
        s1 = sm.step(1.0 / 60.0, now=now["t"])
        assert s1.amplitude > 0.2 and max(s1.bar_levels) > 0.05

        # Partial caption updates preserve phase & amplitude continuity.
        prev_phase = s1.phase
        sm.apply_daemon_event("realtime_asr_partial", {"text": "你好世界"}, now=now["t"])
        s2 = sm.step(1.0 / 60.0, now=now["t"])
        assert s2.detail == "你好世界"
        assert s2.phase > prev_phase
        assert s2.amplitude >= s1.amplitude

        # Processing transitions and auto-hides after PROCESSING_HIDE_DELAY_S.
        sm.apply_daemon_event("processing_started", now=now["t"])
        assert sm.state() == "processing" and sm.is_visible() is True
        now["t"] += overlay.PROCESSING_HIDE_DELAY_S + 0.05
        s3 = sm.step(0.05, now=now["t"])
        assert s3.visible is False and s3.state == "idle"

        # Error state shows briefly with fade, then hides automatically.
        sm.apply_daemon_event("error", {"error": "ASR timeout"}, now=now["t"])
        assert sm.state() == "error" and sm.is_visible() is True
        now["t"] += overlay.ERROR_HIDE_DELAY_S - 0.1
        s_fade = sm.step(0.05, now=now["t"])
        assert 0.0 < s_fade.alpha < 1.0
        now["t"] += 0.2
        s_done = sm.step(0.05, now=now["t"])
        assert s_done.visible is False and s_done.state == "idle"

    def test_non_darwin_degrades_to_noop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        hud = overlay.build_default_overlay()
        assert isinstance(hud, overlay.NoOpOverlay)
        hud.set_state("recording", "test")
        hud.set_level(0.5)
        hud.close()


# ---------------------------------------------------------------------------
# 2. Start/stop cue audio playback & bundle packaging
# ---------------------------------------------------------------------------


class TestMacSoundCues:
    def test_resolve_cue_path_source_and_bundle_modes(self, tmp_path: Path) -> None:
        # Source tree resolution finds real repository assets.
        assert sound.resolve_cue_path("on", bundle_path="", repo_root=REPO_ROOT) == REPO_ROOT / "assets" / "wake-on.mp3"
        assert (
            sound.resolve_cue_path("off", bundle_path="", repo_root=REPO_ROOT) == REPO_ROOT / "assets" / "wake-off.mp3"
        )

        # Bundle resolution takes precedence over source checkout.
        bundle = tmp_path / "Recordian.app"
        sounds_dir = bundle / "Contents" / "Resources" / "sounds"
        sounds_dir.mkdir(parents=True)
        bundled_on = sounds_dir / "wake-on.mp3"
        bundled_on.write_bytes(b"ID3bundle")
        assert sound.resolve_cue_path("on", bundle_path=bundle, repo_root=REPO_ROOT) == bundled_on

        # Missing cue / missing file returns None cleanly.
        assert sound.resolve_cue_path("unknown", bundle_path="", repo_root=tmp_path) is None
        assert sound.resolve_cue_path("on", bundle_path="", repo_root=tmp_path) is None

    def test_bundle_includes_sound_assets_and_fails_closed_when_missing(self, tmp_path: Path) -> None:
        copied = app_bundle.build_sound_assets(tmp_path / "out", assets_dir=REPO_ROOT / "assets")
        assert set(copied) == {"wake-on.mp3", "wake-off.mp3"}
        assert copied["wake-on.mp3"].is_file() and copied["wake-off.mp3"].is_file()

        # Negative test: missing wake-off.mp3 MUST raise BundleBuildError.
        incomplete = tmp_path / "bad-assets"
        incomplete.mkdir()
        (incomplete / "wake-on.mp3").write_bytes(b"ok")
        with pytest.raises(app_bundle.BundleBuildError, match="wake-off.mp3"):
            app_bundle.build_sound_assets(tmp_path / "out2", assets_dir=incomplete)

        # Full assemble_app_bundle copies both files into Contents/Resources/sounds.
        fake_venv = tmp_path / "venv" / "bin"
        fake_venv.mkdir(parents=True)
        venv_py = fake_venv / "python"
        venv_py.symlink_to(Path(sys.executable).resolve())
        out_app = tmp_path / "Recordian.app"
        app_bundle.assemble_app_bundle(
            output_app=out_app,
            repo_root=REPO_ROOT,
            venv_python=venv_py,
            working_dir=tmp_path,
            sign=False,
        )
        assert (out_app / "Contents" / "Resources" / "sounds" / "wake-on.mp3").is_file()
        assert (out_app / "Contents" / "Resources" / "sounds" / "wake-off.mp3").is_file()

    def test_sound_player_degrades_gracefully_and_reaps_afplay(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # Non-darwin returns False safely.
        monkeypatch.setattr(sound.sys, "platform", "linux")
        assert sound.SoundPlayer().play("on", repo_root=REPO_ROOT) is False

        # Darwin with missing asset returns False safely.
        monkeypatch.setattr(sound.sys, "platform", "darwin")
        assert sound.SoundPlayer().play("on", bundle_path="", repo_root=tmp_path) is False

        # NSSound path works and retains active sound.
        played: list[str] = []

        class _FakeNSSound:
            @classmethod
            def alloc(cls):
                return cls()

            def initWithContentsOfFile_byReference_(self, path: str, _by_ref: bool):
                self._path = path
                return self

            def play(self) -> bool:
                played.append(self._path)
                return True

            def isPlaying(self) -> bool:
                return True

        p_ns = sound.SoundPlayer(appkit=SimpleNamespace(NSSound=_FakeNSSound))
        assert p_ns.play("on", bundle_path="", repo_root=REPO_ROOT) is True
        assert played and played[0].endswith("wake-on.mp3")

        # NSSound failure falls back to non-blocking afplay and reaps.
        class _BoomNSSound:
            @classmethod
            def alloc(cls):
                return cls()

            def initWithContentsOfFile_byReference_(self, _path: str, _by_ref: bool):
                raise RuntimeError("audio device busy")

        spawned: list[list[str]] = []
        waited: list[bool] = []

        class _FakeProc:
            def poll(self):
                return 0

            def wait(self, timeout=None):
                waited.append(True)
                return 0

        monkeypatch.setattr(sound.shutil, "which", lambda cmd: "/usr/bin/afplay" if cmd == "afplay" else None)
        monkeypatch.setattr(sound.subprocess, "Popen", lambda cmd, **_k: spawned.append(cmd) or _FakeProc())
        p_af = sound.SoundPlayer(appkit=SimpleNamespace(NSSound=_BoomNSSound))
        assert p_af.play("off", bundle_path="", repo_root=REPO_ROOT) is True
        assert spawned and spawned[0][0] == "/usr/bin/afplay" and spawned[0][1].endswith("wake-off.mp3")
        p_af.close()


# ---------------------------------------------------------------------------
# 3. 1:1 Omarchy top menu + atomic patch + busy reload guard
# ---------------------------------------------------------------------------


def _build_delegate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cfg_data: dict, perms: status_app.PermissionSnapshot):
    cfg_path = tmp_path / "hotkey.json"
    cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")

    events: list[str] = []

    class _FakeNSObject:
        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        def performSelectorOnMainThread_withObject_waitUntilDone_(self, sel, obj, _wait):
            getattr(self, sel.replace(":", "_"))(obj)

    class _FakeMenu:
        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        def setDelegate_(self, _d):
            return None

        def removeAllItems(self):
            return None

        def addItem_(self, _i):
            return None

    class _FakeItem(_FakeMenu):
        @staticmethod
        def separatorItem():
            return _FakeItem()

        def initWithTitle_action_keyEquivalent_(self, *_a):
            return self

        def setTarget_(self, _t):
            return None

        def setEnabled_(self, _e):
            return None

        def setSubmenu_(self, _s):
            return None

        def setState_(self, _s):
            return None

        def setRepresentedObject_(self, _o):
            return None

    sm = status_app.StatusStateMachine(permissions=perms)
    running = {"val": perms.recording_ready}
    controller = SimpleNamespace(
        is_running=lambda: running["val"],
        start=lambda: (running.__setitem__("val", True), events.append("start"))[1] or True,
        stop=lambda: (running.__setitem__("val", False), events.append("stop"))[1],
        reload=lambda *, permissions_granted: events.append(f"reload:{permissions_granted}") or True,
    )
    appkit = status_app._AppKitModules(
        appkit=SimpleNamespace(NSMenu=_FakeMenu, NSMenuItem=_FakeItem, NSControlStateValueOn=1, NSControlStateValueOff=0),
        foundation=SimpleNamespace(NSObject=_FakeNSObject),
        objc=SimpleNamespace(super=super),
    )
    sound_calls: list[str] = []
    fake_sound = SimpleNamespace(play=lambda cue, **_k: sound_calls.append(cue) or True, close=lambda: None)
    fake_hud = overlay.NoOpOverlay()

    handle = status_app.create_menu_delegate(
        appkit=appkit,
        state_machine=sm,
        controller=controller,
        status_item=SimpleNamespace(button=lambda: None, menu=lambda: _FakeMenu()),
        loaded_images={},
        config_path=cfg_path,
        log_path=tmp_path / "app.log",
        app=SimpleNamespace(terminate_=lambda *_a: events.append("terminate")),
        overlay_hud=fake_hud,
        sound_player=fake_sound,
    )
    monkeypatch.setattr(status_app, "probe_permissions", lambda: perms)
    return handle, sm, cfg_path, events, sound_calls, fake_hud


class TestMacMenuOmarchyParity:
    def test_ready_menu_clean_and_matches_omarchy_order(self) -> None:
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        summary = status_app.ConfigSummary(
            hotkey="<ctrl_r>",
            trigger_mode="ptt",
            enable_text_refine=False,
            refine_preset="intent",
        )
        items = status_app.build_menu_items(
            status=status_app.STATUS_READY,
            perms=perms,
            summary=summary,
            last_text="",
            backend_running=True,
            presets=["default", "intent", "formal", "meeting", "summary", "technical", "my_custom"],
        )
        top_titles = [item.title for item in items if item.kind != "separator"]
        assert top_titles == [
            "就绪 · 按住 右 Ctrl 说话",
            "暂停听写",
            "设置...",
            "复制上次文字",
            "确认上次文字（记入词库＋标金标）",
            "文字润色",
            "润色风格：意图整理",
            "权限与诊断",
            "退出",
        ]
        # No permission clutter at top level when ready.
        assert not any(item.action_id in {"open_accessibility", "open_input", "open_mic"} for item in items)
        # Without last_text, copy/confirm MUST be disabled.
        by_id = {item.action_id: item for item in items if item.kind == "action"}
        assert by_id["copy_last_text"].enabled is False
        assert by_id["confirm_last_text"].enabled is False
        # When enable_text_refine=False, preset submenu MUST be disabled.
        preset_menu = next(item for item in items if item.kind == "submenu" and item.title.startswith("润色风格："))
        assert preset_menu.enabled is False
        assert [c.title for c in preset_menu.children] == [
            "默认",
            "意图整理",
            "正式",
            "会议",
            "总结",
            "提示词",
            "my_custom",
        ]
        assert next(c for c in preset_menu.children if c.represented == "intent").checked is True

        # With last_text and refine enabled, copy/confirm and preset submenu become enabled.
        items_on = status_app.build_menu_items(
            status=status_app.STATUS_READY,
            perms=perms,
            summary=status_app.ConfigSummary(hotkey="<ctrl_r>", enable_text_refine=True, refine_preset="formal"),
            last_text="你好 Recordian",
            backend_running=False,
        )
        by_id_on = {item.action_id: item for item in items_on if item.kind == "action"}
        assert by_id_on["toggle_backend"].title == "开始听写"
        assert by_id_on["copy_last_text"].enabled is True
        assert by_id_on["confirm_last_text"].enabled is True
        assert next(item for item in items_on if item.kind == "submenu" and item.title.startswith("润色风格：")).enabled is True

    def test_atomic_config_patch_preserves_ctrl_r_and_defers_reload_while_busy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        handle, sm, cfg_path, events, sound_calls, hud = _build_delegate(
            monkeypatch,
            tmp_path,
            {
                "hotkey": "<ctrl_r>",
                "toggle_hotkey": "<alt_r>",
                "enable_text_refine": False,
                "refine_preset": "default",
                "enable_streaming_commit": True,
                "asr_api_key": "sk-keep-me",
            },
            perms,
        )

        # Idle toggle persists atomically and reloads immediately.
        handle.delegate.toggleTextRefine_(None)
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["enable_text_refine"] is True
        assert cfg["hotkey"] == "<ctrl_r>"
        assert cfg["enable_streaming_commit"] is True
        assert cfg["asr_api_key"] == "sk-keep-me"
        assert events == ["reload:True"]

        # Start recording: cue plays "on", overlay becomes visible, daemon is BUSY.
        events.clear()
        handle.on_daemon_event({"event": "recording_started"})
        assert sound_calls == ["on"]
        assert hud.is_visible() is True
        assert sm.status == status_app.STATUS_RECORDING

        # Negative fail-closed test: toggling refine OR preset while recording MUST NOT reload!
        handle.delegate.toggleTextRefine_(None)
        handle.delegate.selectPreset_(SimpleNamespace(representedObject=lambda: "formal"))
        assert events == []  # zero mid-dictation reload!
        assert handle.is_reload_pending() is True
        cfg_mid = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg_mid["enable_text_refine"] is False
        assert cfg_mid["hotkey"] == "<ctrl_r>"

        # Stop recording -> processing_started triggers "off" cue (armed once).
        handle.on_daemon_event({"event": "processing_started"})
        assert sound_calls == ["on", "off"]
        assert events == []  # still busy while transcribing!
        handle.on_daemon_event({"event": "processing_started"})
        assert sound_calls == ["on", "off"]  # no double chime!

        # Result returns to ready -> deferred reload flushes exactly once & captures last_text.
        handle.on_daemon_event({"event": "result", "result": {"text": "测试上屏文本"}})
        assert events == ["reload:True"]
        assert handle.is_reload_pending() is False
        assert sm.last_text == "测试上屏文本"

    def test_deferred_reload_runs_on_main_thread_and_retries_until_success(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """P1 regression: daemon thread must NEVER run controller.reload() synchronously."""
        import threading

        cfg_path = tmp_path / "hotkey.json"
        cfg_path.write_text(json.dumps({"hotkey": "<ctrl_r>", "enable_text_refine": False}), encoding="utf-8")
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        main_thread_id = threading.get_ident()
        queued: list[tuple[object, str, object]] = []
        reload_threads: list[int] = []
        reload_results = iter([False, True])

        class _QueuingNSObject:
            @classmethod
            def alloc(cls):
                return cls()

            def init(self):
                return self

            def performSelectorOnMainThread_withObject_waitUntilDone_(self, sel, obj, _wait):
                queued.append((self, sel, obj))

        class _FakeMenu:
            @classmethod
            def alloc(cls):
                return cls()

            def init(self):
                return self

            def setDelegate_(self, _d):
                return None

            def removeAllItems(self):
                return None

            def addItem_(self, _i):
                return None

        class _FakeItem(_FakeMenu):
            @staticmethod
            def separatorItem():
                return _FakeItem()

            def initWithTitle_action_keyEquivalent_(self, *_a):
                return self

            def setTarget_(self, _t):
                return None

            def setEnabled_(self, _e):
                return None

            def setSubmenu_(self, _s):
                return None

            def setState_(self, _s):
                return None

            def setRepresentedObject_(self, _o):
                return None

        def _fake_reload(*, permissions_granted: bool) -> bool:
            assert permissions_granted is True
            reload_threads.append(threading.get_ident())
            return next(reload_results)

        sm = status_app.StatusStateMachine(permissions=perms)
        controller = SimpleNamespace(
            is_running=lambda: True,
            start=lambda: True,
            stop=lambda: None,
            reload=_fake_reload,
        )
        appkit = status_app._AppKitModules(
            appkit=SimpleNamespace(NSMenu=_FakeMenu, NSMenuItem=_FakeItem, NSControlStateValueOn=1, NSControlStateValueOff=0),
            foundation=SimpleNamespace(NSObject=_QueuingNSObject),
            objc=SimpleNamespace(super=super),
        )
        handle = status_app.create_menu_delegate(
            appkit=appkit,
            state_machine=sm,
            controller=controller,
            status_item=SimpleNamespace(button=lambda: None, menu=lambda: _FakeMenu()),
            loaded_images={},
            config_path=cfg_path,
            log_path=tmp_path / "app.log",
            app=SimpleNamespace(terminate_=lambda *_a: None),
            overlay_hud=overlay.NoOpOverlay(),
            sound_player=SimpleNamespace(play=lambda *_a, **_k: True, close=lambda: None),
        )
        monkeypatch.setattr(status_app, "probe_permissions", lambda: perms)

        # Enter recording state and toggle refine -> deferred reload armed.
        handle.on_daemon_event({"event": "recording_started"})
        handle.delegate.toggleTextRefine_(None)
        assert handle.is_reload_pending() is True
        assert reload_threads == []
        queued.clear()

        # Simulate daemon thread emitting "result": MUST NOT call reload synchronously on daemon thread.
        def _daemon_emit() -> None:
            handle.on_daemon_event({"event": "result", "result": {"text": "后台结果"}})

        daemon = threading.Thread(target=_daemon_emit, name="fake-daemon")
        daemon.start()
        daemon.join(timeout=2.0)
        assert reload_threads == []
        assert handle.is_reload_pending() is True
        assert any(sel == "flushPendingReload:" for _t, sel, _o in queued)

        # First main-thread attempt returns False -> pending_reload MUST remain True (no silent drop).
        for target, sel, obj in list(queued):
            getattr(target, sel.replace(":", "_"))(obj)
        queued.clear()
        assert reload_threads == [main_thread_id]
        assert handle.is_reload_pending() is True

        # Subsequent main-thread pollTimer_ retry succeeds -> pending_reload clears cleanly.
        handle.delegate.pollTimer_(None)
        assert reload_threads == [main_thread_id, main_thread_id]
        assert handle.is_reload_pending() is False
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["enable_text_refine"] is True

    @pytest.mark.parametrize("terminal_event", ["error", "stopped"])
    def test_off_cue_plays_once_on_recording_error_or_stopped(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal_event: str
    ) -> None:
        """P2 regression: recording_started -> error/stopped must play off cue exactly once."""
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        handle, _sm, _cfg, _events, sound_calls, _hud = _build_delegate(
            monkeypatch, tmp_path, {"hotkey": "<ctrl_r>"}, perms
        )
        # Standalone terminal event without prior recording_started plays nothing.
        handle.on_daemon_event({"event": terminal_event, "error": "idle boom"})
        assert sound_calls == []

        handle.on_daemon_event({"event": "recording_started"})
        handle.on_daemon_event({"event": terminal_event, "error": "mic failed"})
        # Trailing stopped after error must NOT double-chime.
        handle.on_daemon_event({"event": "stopped"})
        assert sound_calls == ["on", "off"]

    def test_root_and_submenus_disable_autoenables_items(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """P1 regression: AppKit autoenablesItems defaults to True and overrides setEnabled_(False)."""
        cfg_path = tmp_path / "hotkey.json"
        cfg_path.write_text(json.dumps({"hotkey": "<ctrl_r>", "enable_text_refine": False}), encoding="utf-8")
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        created_menus: list[_RecordingMenu] = []

        class _RecordingMenu:
            def __init__(self) -> None:
                self.autoenables_items = True  # AppKit default YES
                self.items: list[_RecordingItem] = []
                created_menus.append(self)

            @classmethod
            def alloc(cls):
                return object.__new__(cls)

            def init(self):
                self.__init__()
                return self

            def setAutoenablesItems_(self, val: bool) -> None:
                self.autoenables_items = bool(val)

            def setDelegate_(self, _d) -> None:
                return None

            def removeAllItems(self) -> None:
                self.items.clear()

            def addItem_(self, item) -> None:
                self.items.append(item)

        class _RecordingItem:
            @classmethod
            def alloc(cls):
                return cls()

            @staticmethod
            def separatorItem():
                item = _RecordingItem()
                item.title = "---"
                item.submenu = None
                item.enabled = False
                return item

            def initWithTitle_action_keyEquivalent_(self, title, _action, _key):
                self.title = title
                self.submenu = None
                self.enabled = True
                return self

            def setTarget_(self, _t) -> None:
                return None

            def setEnabled_(self, val: bool) -> None:
                self.enabled = bool(val)

            def setSubmenu_(self, sub) -> None:
                self.submenu = sub

            def setState_(self, _s) -> None:
                return None

            def setRepresentedObject_(self, _o) -> None:
                return None

        class _FakeNSObject:
            @classmethod
            def alloc(cls):
                return cls()

            def init(self):
                return self

        holder: dict[str, object] = {"menu": None}
        status_item = SimpleNamespace(
            button=lambda: None,
            menu=lambda: holder["menu"],
            setMenu_=lambda m: holder.__setitem__("menu", m),
        )
        sm = status_app.StatusStateMachine(permissions=perms)
        controller = SimpleNamespace(
            is_running=lambda: True,
            start=lambda: True,
            stop=lambda: None,
            reload=lambda *, permissions_granted: True,
        )
        appkit = status_app._AppKitModules(
            appkit=SimpleNamespace(
                NSMenu=_RecordingMenu,
                NSMenuItem=_RecordingItem,
                NSControlStateValueOn=1,
                NSControlStateValueOff=0,
            ),
            foundation=SimpleNamespace(NSObject=_FakeNSObject),
            objc=SimpleNamespace(super=super),
        )
        handle = status_app.create_menu_delegate(
            appkit=appkit,
            state_machine=sm,
            controller=controller,
            status_item=status_item,
            loaded_images={},
            config_path=cfg_path,
            log_path=tmp_path / "app.log",
            app=SimpleNamespace(terminate_=lambda *_a: None),
            overlay_hud=overlay.NoOpOverlay(),
            sound_player=SimpleNamespace(play=lambda *_a, **_k: True, close=lambda: None),
        )
        monkeypatch.setattr(status_app, "probe_permissions", lambda: perms)

        handle.delegate.refreshUI_(None)

        root_menu = holder["menu"]
        assert isinstance(root_menu, _RecordingMenu)
        assert root_menu.autoenables_items is False
        submenus = {
            item.title: item.submenu
            for item in root_menu.items
            if item.submenu is not None
        }
        assert any(title.startswith("润色风格：") for title in submenus)
        assert "权限与诊断" in submenus
        assert all(m.autoenables_items is False for m in created_menus)

    def test_install_script_kickstart_logs_real_nonzero_exit_code(self, tmp_path: Path) -> None:
        """P2 regression: never invert launchctl kickstart with `!` (which masks $? as 0)."""
        import subprocess

        script = (REPO_ROOT / "scripts" / "macos" / "install_app.sh").read_text(encoding="utf-8")
        assert "if ! launchctl kickstart" not in script
        start = script.index('if [[ "${SKIP_LOAD}" -eq 0 ]]; then')
        end = script.index("\nfi\n", start) + len("\nfi\n")
        snippet = script[start:end]

        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_launchctl = fake_bin / "launchctl"
        fake_launchctl.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1" == "kickstart" ]]; then exit 37; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_launchctl.chmod(0o755)
        proc = subprocess.run(
            [
                "bash",
                "-c",
                'set -euo pipefail\nSKIP_LOAD=0\nUID_NUM=501\nLAUNCHAGENT_PLIST=/tmp/a.plist\n'
                'LAUNCHAGENT_LABEL=com.recordian.macos\n' + snippet,
            ],
            env={"PATH": f"{fake_bin}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0
        assert "exit code 37" in proc.stderr
        assert "exit code 0" not in proc.stderr

    def test_copy_and_confirm_last_text_actions(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        perms = status_app.PermissionSnapshot(True, True, "authorized")
        handle, _sm, cfg_path, _events, _sounds, _hud = _build_delegate(
            monkeypatch,
            tmp_path,
            {"hotkey": "<ctrl_r>", "auto_lexicon_db": str(tmp_path / "lex.db")},
            perms,
        )
        copied: list[str] = []
        confirmed: list[tuple[Path, str]] = []
        monkeypatch.setattr(status_app.commit, "write_clipboard_text", copied.append)
        monkeypatch.setattr(
            status_app,
            "confirm_last_text_lexicon_and_gold",
            lambda p, text: confirmed.append((Path(p), text)) or (1, "marked"),
        )

        # Empty last_text is a no-op.
        handle.delegate.copyLastText_(None)
        handle.delegate.confirmLastText_(None)
        assert copied == [] and confirmed == []

        handle.on_daemon_event({"event": "result", "result": {"text": "确认这段话"}})
        handle.delegate.copyLastText_(None)
        handle.delegate.confirmLastText_(None)
        assert copied == ["确认这段话"]
        assert confirmed == [(cfg_path, "确认这段话")]

    def test_confirm_last_text_writes_lexicon_and_gold_mark(self, tmp_path: Path) -> None:
        from recordian.auto_lexicon import AutoLexicon
        from recordian.eval_capture import append_eval_sample

        db_path = tmp_path / "auto_lexicon.db"
        capture_dir = tmp_path / "eval_samples"
        cfg_path = tmp_path / "hotkey.json"
        cfg_path.write_text(
            json.dumps({"auto_lexicon_db": str(db_path), "capture_eval_samples_path": str(capture_dir)}),
            encoding="utf-8",
        )
        wav = tmp_path / "sample.wav"
        wav.write_bytes(b"RIFF0000WAVE")
        append_eval_sample(
            output_dir=capture_dir,
            audio_path=wav,
            raw_asr_text="你好 Recordian",
            final_text="你好 Recordian",
            record_backend="avfoundation",
            source="ptt",
            transcribe_latency_ms=120.0,
        )
        learned, gold = status_app.confirm_last_text_lexicon_and_gold(cfg_path, "你好 Recordian")
        assert learned >= 1
        assert gold == "marked"
        lex = AutoLexicon(db_path=db_path, min_accepts=1)
        try:
            assert any("recordian" in term.lower() for term in lex.compose_hotwords([]))
        finally:
            lex.close()


# ---------------------------------------------------------------------------
# 4. Streaming commit & hotwords parity on macOS
# ---------------------------------------------------------------------------


class TestMacStreamingAndHotwordsParity:
    def test_avfoundation_monitor_stream_and_preview_only_streaming_committer(self) -> None:
        cmd = audio.build_avfoundation_record_cmd(
            ffmpeg_bin="/opt/homebrew/bin/ffmpeg",
            output_path=Path("/tmp/in.wav"),
            duration_s=None,
            sample_rate=16000,
            channels=1,
            input_device="default",
            record_format="wav",
            enable_monitor=True,
        )
        assert "asplit=2[record][monitor]" in " ".join(cmd)
        assert "pipe:1" in cmd and "pcm_f32le" in cmd

        # MacPasteboardCommitter has no IME preedit API -> streaming keeps it unchanged (preview-only).
        mac_committer = commit.MacPasteboardCommitter()
        resolved = linux_commit.resolve_streaming_committer(mac_committer)
        assert resolved is mac_committer

    def test_hotwords_and_replacement_apply_identically_on_darwin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        args = Namespace(
            hotword=["Recordian", "Omarchy"],
            hotword_replacement=["瑞克迪恩->Recordian", "欧玛奇->Omarchy"],
            enable_hotword_correction=True,
            hotword_correction_edits=1,
        )
        effective = compose_effective_hotwords(args)
        assert "Recordian" in effective and "Omarchy" in effective
        logs: list[dict] = []
        corrected = _apply_hotword_correction(
            "我在瑞克迪恩和欧玛奇上测试 recordian",
            args=args,
            hotwords=effective,
            on_state=logs.append,
        )
        assert corrected == "我在Recordian和Omarchy上测试 Recordian"
        assert any("hotword_corrected:" in str(e.get("message", "")) for e in logs)
