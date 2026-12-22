"""macOS-native dictation: AVFoundation capture, pasteboard commit, osascript notify, context and self-check."""

from __future__ import annotations

import ctypes
import os
import plistlib
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian import linux_commit, linux_dictate, linux_notify, runtime_config
from recordian.hotkey_dictate import build_ptt_hotkey_handlers
from recordian.lexicon.context import DesktopContext, DesktopContextCache
from recordian.macos import audio, cli, commit, context, launchagent, menubar, notify, objc_runtime, permissions

IS_DARWIN = sys.platform == "darwin"


class TestAvfoundationCapture:
    def test_record_cmd_is_16k_mono_default_mic_wav(self) -> None:
        cmd = audio.build_avfoundation_record_cmd(
            ffmpeg_bin="ffmpeg",
            output_path=Path("/tmp/a.wav"),
            duration_s=2.5,
            sample_rate=16000,
            channels=1,
            input_device="default",
            record_format="wav",
        )
        assert cmd[0] == "ffmpeg" and cmd[cmd.index("-loglevel") + 1] == "error" and "-y" in cmd
        assert cmd[cmd.index("-f") + 1] == "avfoundation"
        assert cmd[cmd.index("-i") + 1] == ":0"
        assert ("-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "/tmp/a.wav") == tuple(cmd[-7:])
        assert cmd[cmd.index("-t") + 1] == "2.500"

    def test_input_device_index_selection_and_rejection(self) -> None:
        assert audio.resolve_input_device("") == ":0"
        assert audio.resolve_input_device("2") == ":2"
        assert audio.resolve_input_device(":2") == ":2"
        with pytest.raises(RuntimeError, match="输入设备"):
            audio.resolve_input_device("MacBook Pro")

    def test_ogg_and_monitor_branches(self) -> None:
        common = {
            "ffmpeg_bin": "ffmpeg",
            "output_path": Path("/tmp/a"),
            "duration_s": None,
            "sample_rate": 16000,
            "channels": 1,
            "input_device": "default",
        }
        ogg = audio.build_avfoundation_record_cmd(record_format="ogg", **common)
        at = ogg.index("libopus")
        assert tuple(ogg[at : at + 4]) == ("libopus", "-b:a", "24k", "/tmp/a")
        wav = audio.build_avfoundation_record_cmd(record_format="wav", enable_monitor=True, **common)
        assert "pipe:1" in wav and wav.count("-map") == 2
        with pytest.raises(ValueError):
            audio.build_avfoundation_record_cmd(record_format="mp3", **common)

    def test_list_devices_parses_only_audio_section(self) -> None:
        listing = """[AVFoundation indev] AVFoundation video devices:
[AVFoundation indev] [0] FaceTime高清相机  [uid:47B4]
[AVFoundation indev] AVFoundation audio devices:
[AVFoundation indev] [0] MacBook Pro麦克风  [uid:BuiltInMicrophoneDevice]
[AVFoundation indev] [1] USB Audio  [uid:X]
"""
        assert audio.parse_avfoundation_devices(listing) == [(0, "MacBook Pro麦克风"), (1, "USB Audio")]

    @pytest.mark.parametrize("status", ["denied", "restricted"])
    def test_choose_backend_reports_mic_permission_before_recording(
        self, monkeypatch: pytest.MonkeyPatch, status: str
    ) -> None:
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: status)
        with pytest.raises(RuntimeError, match="麦克风权限未授予"):
            audio.choose_record_backend("ffmpeg")

    def test_choose_backend_reports_missing_ffmpeg_and_missing_mic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "authorized")
        with pytest.raises(RuntimeError, match="ffmpeg"):
            audio.choose_record_backend(None)
        monkeypatch.setattr(audio, "list_audio_devices", lambda _: [])
        with pytest.raises(RuntimeError, match="未检测到麦克风"):
            audio.choose_record_backend("ffmpeg")
        monkeypatch.setattr(audio, "list_audio_devices", lambda _: [(0, "mic")])
        assert audio.choose_record_backend("ffmpeg") == "avfoundation"


class TestDarwinBackendRouting:
    """Pure-Python routing: pinned to darwin by pinning the platform, so it runs on Linux CI too."""

    def test_auto_record_backend_routes_to_avfoundation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(linux_dictate, "choose_record_backend", linux_dictate.choose_record_backend)
        monkeypatch.setattr(audio, "list_audio_devices", lambda _: [(0, "mic")])
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "authorized")
        assert linux_dictate.choose_record_backend("auto", "ffmpeg") == "avfoundation"
        assert linux_dictate.choose_record_backend("avfoundation", "ffmpeg") == "avfoundation"
        with pytest.raises(RuntimeError, match="pulse"):
            linux_dictate.choose_record_backend("ffmpeg-pulse", "/nonexistent/ffmpeg")

    def test_auto_commit_and_notify_route_to_native_backends(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        # osascript is faked so the routing never depends on a local notify-send or osascript.
        monkeypatch.setattr("recordian.linux_notify.which", lambda _cmd: "/usr/bin/osascript")
        for name in ("auto", "auto-fallback", "macos-pasteboard"):
            assert linux_commit.resolve_committer(name).backend_name == "macos-pasteboard"
        assert linux_commit.resolve_committer("none").backend_name == "none"
        assert isinstance(linux_notify.resolve_notifier("auto"), notify.OSAScriptNotifier)
        assert linux_notify.resolve_notifier("osascript").backend_name == "osascript"
        assert linux_notify.resolve_notifier("none").backend_name == "none"

    def test_start_record_process_uses_avfoundation_cmd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, object] = {}

        class _Proc:
            stdout = None

            def __init__(self, cmd, **kwargs) -> None:
                captured["cmd"] = cmd

            def poll(self) -> int:
                return 0

            def send_signal(self, _sig: int) -> None:
                return None

        monkeypatch.setattr(linux_dictate.subprocess, "Popen", _Proc)
        monkeypatch.setattr(linux_dictate, "_record_stderr_sink", lambda: None)
        args = Namespace(sample_rate=16000, channels=1, input_device="default", record_format="wav")
        linux_dictate.start_record_process(
            args=args,
            ffmpeg_bin="/opt/ffmpeg",
            recorder_backend="avfoundation",
            output_path=Path("/tmp/a.wav"),
            duration_s=1.0,
        )
        cmd = captured["cmd"]
        assert cmd[0] == "/opt/ffmpeg" and cmd[cmd.index("-f") + 1] == "avfoundation"

    def test_avfoundation_always_records_pcm_even_when_ogg_is_configured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-2: run_dictate_once names the capture input.wav, so the codec must be PCM whatever the config says.
        captured: dict[str, object] = {}

        class _Proc:
            stdout = None

            def __init__(self, cmd, **kwargs) -> None:
                captured["cmd"] = cmd

            def poll(self) -> int:
                return 0

        monkeypatch.setattr(linux_dictate.subprocess, "Popen", _Proc)
        # The fake process is registered for atexit cleanup; keep that registry clean.
        monkeypatch.setattr(linux_dictate, "_ACTIVE_PROCESSES", [])
        monkeypatch.setattr(linux_dictate, "_record_stderr_sink", lambda: None)
        args = Namespace(sample_rate=16000, channels=1, input_device="default", record_format="ogg")
        linux_dictate.start_record_process(
            args=args,
            ffmpeg_bin="/opt/ffmpeg",
            recorder_backend="avfoundation",
            output_path=Path("/tmp/input.wav"),
            duration_s=1.0,
        )
        cmd = list(captured["cmd"])
        assert "pcm_s16le" in cmd and "libopus" not in cmd and cmd[-1] == "/tmp/input.wav"
        with pytest.raises(ValueError):
            audio.build_avfoundation_record_cmd(
                ffmpeg_bin="ffmpeg",
                output_path=Path("/tmp/a.ogg"),
                duration_s=None,
                sample_rate=16000,
                channels=1,
                input_device="default",
                record_format="mp3",
            )

    def test_parser_defaults_are_right_option_and_right_command(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        from recordian.arg_parser import build_parser

        args = build_parser().parse_args(["--no-load-command".replace("command", "config")])
        assert (args.hotkey, args.toggle_hotkey, args.record_format) == ("<alt_r>", "<cmd_r>", "wav")
        assert args.record_backend == "auto" and args.commit_backend == "auto"

    def test_config_values_survive_normalization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        config = runtime_config.normalize_runtime_config(
            {"record_backend": "avfoundation", "commit_backend": "macos-pasteboard", "notify_backend": "osascript"}
        )
        assert (config["record_backend"], config["commit_backend"], config["notify_backend"]) == (
            "avfoundation",
            "macos-pasteboard",
            "osascript",
        )


class TestPttDaemonRecordPath:
    """P1-1 regression: the daemon hotkey path (recording_controller) must route the same way as
    run_dictate_once - avfoundation with an ogg config still records a .wav input with pcm_s16le."""

    @staticmethod
    def _ptt_args() -> Namespace:
        return Namespace(
            cooldown_ms=0,
            record_backend="avfoundation",
            commit_backend="stdout",
            enable_auto_lexicon=False,
            debug_diagnostics=False,
            enable_text_refine=False,
            warmup=False,
            record_format="ogg",
            input_device="default",
            channels=1,
            sample_rate=16000,
            wake_use_semantic_gate=False,
            wake_owner_verify=False,
            hotword=[],
            auto_hard_enter=False,
            enable_streaming_refine=False,
        )

    def test_avfoundation_with_ogg_config_writes_wav_on_ptt_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr("recordian.recording_controller.ensure_ffmpeg_available", lambda: "/opt/ffmpeg")
        monkeypatch.setattr("recordian.recording_controller.choose_record_backend", lambda _r, _f: "avfoundation")
        monkeypatch.setattr("recordian.recording_controller.resolve_committer", lambda _b: SimpleNamespace(backend_name="stdout"))
        monkeypatch.setattr("recordian.recording_controller.create_provider", lambda _a: SimpleNamespace())
        monkeypatch.setattr("recordian.recording_controller.get_focused_window_id", lambda: None)
        monkeypatch.setattr("recordian.recording_controller.start_wake_session_monitor", lambda _c: SimpleNamespace())
        monkeypatch.setattr("recordian.recording_controller._start_realtime_asr_worker", lambda **_k: None)
        monkeypatch.setattr("recordian.recording_controller.run_postprocess_pipeline", lambda _c: None)

        captured: dict[str, object] = {}

        class _Proc:
            stdout = None
            # runtime typing: production code casts subprocess.Popen[Any] while this fake is in place.
            __class_getitem__ = classmethod(lambda cls, _item: cls)

            def __init__(self, cmd, **kwargs) -> None:
                captured["cmd"] = cmd

            def poll(self) -> int:
                return 0

        monkeypatch.setattr(linux_dictate.subprocess, "Popen", _Proc)
        monkeypatch.setattr(linux_dictate, "_ACTIVE_PROCESSES", [])
        monkeypatch.setattr(linux_dictate, "_record_stderr_sink", lambda: None)

        def _record_through_real(**kwargs) -> object:
            captured["output_path"] = str(kwargs["output_path"])
            return linux_dictate.start_record_process(**kwargs)

        monkeypatch.setattr("recordian.recording_controller.start_record_process", _record_through_real)
        monkeypatch.setattr("recordian.recording_controller.stop_record_process", lambda *_a, **_k: None)

        events: list[dict] = []
        start, _stop, exit_daemon, _stop_event = build_ptt_hotkey_handlers(
            args=self._ptt_args(),
            on_result=events.append,
            on_error=events.append,
            on_busy=events.append,
            on_state=events.append,
            timer_factory=lambda _d, _c: SimpleNamespace(start=lambda: None, cancel=lambda: None),
        )
        try:
            assert start() is True
        finally:
            exit_daemon()
        assert captured["output_path"].endswith(".wav"), captured["output_path"]
        cmd = list(captured["cmd"])
        assert "pcm_s16le" in cmd and "libopus" not in cmd
        assert not any(str(part).endswith(".ogg") for part in cmd), cmd
        # enable_monitor adds a pipe:1 tail; the real capture target must still be the .wav path.
        assert cmd.count(captured["output_path"]) == 1, cmd
        started = [e for e in events if e.get("event") == "recording_started"]
        assert started and started[0]["record_backend"] == "avfoundation"


class TestPasteboardCommit:
    def test_commit_restores_clipboard_losslessly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)  # text-only path (no AppKit)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)  # never consult the real clipboard
        board = {"text": "原文 👍 line1\nline2 "}
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: board["text"])

        def _write(text: str) -> None:
            board["text"] = text

        monkeypatch.setattr(commit, "write_clipboard_text", _write)
        monkeypatch.setattr(commit, "press_command_v", lambda: None)
        monkeypatch.setattr(commit.time, "sleep", lambda _: None)
        result = commit.MacPasteboardCommitter().commit("听写结果")
        assert result.committed and result.backend == "macos-pasteboard"
        assert "clipboard_restored" in result.detail
        assert board["text"] == "原文 👍 line1\nline2 "

    def test_commit_keeps_clipboard_copied_by_another_app(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)  # text-only path (no AppKit)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)  # never consult the real clipboard
        readings = iter(["before", "copied elsewhere"])
        writes: list[str] = []
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: next(readings))
        monkeypatch.setattr(commit, "write_clipboard_text", writes.append)
        monkeypatch.setattr(commit, "press_command_v", lambda: None)
        monkeypatch.setattr(commit.time, "sleep", lambda _: None)
        result = commit.MacPasteboardCommitter().commit("听写")
        assert "clipboard_kept_external_change" in result.detail
        assert writes == ["听写"]

    def test_clipboard_is_restored_when_paste_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)  # text-only path (no AppKit)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)  # never consult the real clipboard
        board = {"text": "keep"}
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: board["text"])
        monkeypatch.setattr(commit, "write_clipboard_text", lambda text: board.__setitem__("text", text))

        def _boom() -> None:
            raise commit.CommitError("no accessibility")

        monkeypatch.setattr(commit, "press_command_v", _boom)
        with pytest.raises(commit.CommitError):
            commit.paste_with_clipboard_restore("x")
        assert board["text"] == "keep"

    def test_empty_text_and_paste_failure_report_not_committed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        committer = commit.MacPasteboardCommitter()
        assert committer.commit("").detail == "empty"

        def _boom(text: str) -> str:
            raise OSError("pbcopy failed")

        monkeypatch.setattr(commit, "paste_with_clipboard_restore", _boom)
        result = committer.commit("x")
        assert not result.committed and "pbcopy failed" in result.detail

    def test_cmd_v_and_enter_go_through_coregraphics(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(commit, "accessibility_trusted", lambda: True)
        posted: list[tuple[int, bool, int]] = []
        fake = SimpleNamespace(CGEventPost=lambda tap, event: None)
        released: list[object] = []

        def _post(cg, cf, key, down, *, flags=0) -> None:
            posted.append((key, down, flags))

        monkeypatch.setattr(commit, "_load_core_graphics", lambda: (fake, SimpleNamespace(CFRelease=released.append)))
        monkeypatch.setattr(commit, "_post_key", _post)
        commit.press_command_v()
        assert [(k, d) for k, d, _ in posted] == [(55, True), (9, True), (9, False), (55, False)]
        assert all(f == commit._COMMAND_FLAG for _, _, f in posted)
        posted.clear()
        result = commit.MacPasteboardCommitter().send_enter()
        assert result.committed and posted == [(36, True, 0), (36, False, 0)]

    def test_paste_without_accessibility_is_a_clear_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(commit, "accessibility_trusted", lambda: False)
        with pytest.raises(commit.CommitError, match="辅助功能权限"):
            commit.press_command_v()


class TestPasteboardSnapshot:
    def test_refuses_to_destroy_non_text_clipboard_without_appkit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        writes: list[str] = []
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: False)
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: "ORIGINAL IMAGE")
        monkeypatch.setattr(commit, "write_clipboard_text", writes.append)
        with pytest.raises(commit.NonTextClipboardWithoutSnapshot, match="已取消上屏"):
            commit.paste_with_clipboard_restore("x")
        assert writes == []  # nothing was written, so the clipboard still holds the original

    def test_refuses_when_clipboard_is_unreadable_without_appkit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        writes: list[str] = []
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: None)
        monkeypatch.setattr(commit, "write_clipboard_text", writes.append)
        with pytest.raises(commit.NonTextClipboardWithoutSnapshot):
            commit.paste_with_clipboard_restore("x")
        assert writes == []

    def test_paste_exception_still_restores_and_never_writes_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-3 regression: written_count lived inside the try, and a None read reached pbcopy.
        writes: list[str] = []

        def _write(text: str) -> None:
            assert isinstance(text, str)
            writes.append(text)

        def _boom() -> None:
            raise OSError("no key event")

        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)
        monkeypatch.setattr(commit, "write_clipboard_text", _write)
        monkeypatch.setattr(commit, "press_command_v", _boom)
        readings = iter(["original", "dictated", "original"])
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: next(readings))
        with pytest.raises(OSError):
            commit.paste_with_clipboard_restore("dictated")
        assert writes == ["dictated", "original"]

        # The clipboard no longer holds our text when the restore runs: leave the newer content alone.
        writes.clear()
        readings = iter(["original", "copied elsewhere"])
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: next(readings))
        with pytest.raises(OSError):
            commit.paste_with_clipboard_restore("dictated")
        assert writes == ["dictated"]

    def test_restore_with_snapshot_even_when_visible_text_is_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-4A: the original carried HTML next to the same plain text; pbcopy dropped the HTML.
        rich = [[("public.utf8-plain-text", b"same"), ("public.html", b"<b>same</b>")]]
        restored: list[object] = []
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: rich)
        monkeypatch.setattr(commit, "pasteboard_change_count", lambda: 7)
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: "same")
        monkeypatch.setattr(commit, "write_clipboard_text", lambda _text: None)
        monkeypatch.setattr(commit, "press_command_v", lambda: None)
        monkeypatch.setattr(commit.time, "sleep", lambda _s: None)
        monkeypatch.setattr(commit, "_restore_pasteboard", lambda snap: restored.append(snap) or True)
        assert commit.paste_with_clipboard_restore("same") == "clipboard_restored"
        assert restored == [rich]

    def test_text_only_path_still_reports_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        writes: list[str] = []
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: None)
        monkeypatch.setattr(commit, "clipboard_holds_plain_text", lambda: True)
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: "same")
        monkeypatch.setattr(commit, "write_clipboard_text", writes.append)
        monkeypatch.setattr(commit, "press_command_v", lambda: None)
        monkeypatch.setattr(commit.time, "sleep", lambda _s: None)
        assert commit.paste_with_clipboard_restore("same") == "clipboard_unchanged"
        assert writes == ["same"]

    def test_exact_restore_uses_change_count_not_content(self, monkeypatch: pytest.MonkeyPatch) -> None:
        image = [[("public.png", b"\x89PNG\r\n\x1a\n" + bytes(256))]]
        counts = iter([11, 11])
        restored: list[object] = []
        monkeypatch.setattr(commit, "snapshot_pasteboard", lambda: image)
        monkeypatch.setattr(commit, "pasteboard_change_count", lambda: next(counts, 11))
        monkeypatch.setattr(commit, "_restore_pasteboard", lambda snap: restored.append(snap) or True)
        monkeypatch.setattr(commit, "read_clipboard_text", lambda: "")
        monkeypatch.setattr(commit, "write_clipboard_text", lambda _text: None)
        monkeypatch.setattr(commit, "press_command_v", lambda: None)
        monkeypatch.setattr(commit.time, "sleep", lambda _s: None)
        assert commit.paste_with_clipboard_restore("dictated") == "clipboard_restored"
        assert restored == [image]

    @pytest.mark.skipif(not IS_DARWIN, reason="real NSPasteboard")
    def test_real_pasteboard_round_trip_restores_binary_and_survives_release(self) -> None:
        pytest.importorskip("AppKit")
        import gc

        from AppKit import NSPasteboard, NSPasteboardItem

        user_clipboard = commit.snapshot_pasteboard()
        try:
            item = NSPasteboardItem.alloc().init()
            png = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
            assert item.setData_forType_(png, "public.png")
            board = NSPasteboard.generalPasteboard()
            board.clearContents()
            assert board.writeObjects_([item])
            del item, board
            expected = commit.snapshot_pasteboard()
            assert expected == [[("public.png", png)]]
            assert commit._restore_pasteboard(expected)
            gc.collect()  # the retained items must outlive the restoring frame
            assert commit.snapshot_pasteboard() == expected
        finally:
            if user_clipboard is not None:
                commit._restore_pasteboard(user_clipboard)


class TestOsaScriptNotify:
    @pytest.mark.parametrize(
        "payload",
        [chr(115) + 'ay "hi"', 'x" & (do shell script "id") & "', "a\\b" + chr(10) + "line2"],
    )
    def test_title_and_body_travel_as_argv_never_as_script(self, payload: str) -> None:
        cmd = notify.build_osascript_cmd("Recordian", payload)
        assert cmd[-3:] == ["--", "Recordian", payload]
        assert cmd[2:9:2] == [
            "on run argv",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "return",
            "end run",
        ]

    def test_notifier_reports_osascript_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            notify.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stderr="boom")
        )
        with pytest.raises(notify.NotifyError, match="boom"):
            notify.OSAScriptNotifier().notify(notify.Notification("t", "b"))
        monkeypatch.setattr(notify.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stderr=""))
        notify.OSAScriptNotifier().notify(notify.Notification("t", "b"))


class TestContextAndPermissions:
    def test_darwin_context_probe_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(context, "frontmost_app_name", lambda: "Code")
        assert context.probe_darwin_window() == DesktopContext(app_class="Code")

        def _boom() -> str:
            raise OSError("no window server")

        monkeypatch.setattr(context, "frontmost_app_name", _boom)
        assert context.probe_darwin_window() == DesktopContext()

    def test_context_cache_uses_darwin_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(context, "frontmost_app_name", lambda: "Safari")
        assert DesktopContextCache().current().app_class == "Safari"
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(
            "recordian.lexicon.context.probe_hyprland_window", lambda **_: DesktopContext(app_class="hypr")
        )
        assert DesktopContextCache().current().app_class == "hypr"

    def test_plain_text_probe_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-5: an unreadable pasteboard must never be treated as safe to overwrite.
        monkeypatch.setattr(commit.ctypes, "CDLL", lambda _path: (_ for _ in ()).throw(OSError("no libobjc")))
        assert commit.clipboard_holds_plain_text() is False
        monkeypatch.setattr(commit.ctypes, "CDLL", lambda _path: None)
        monkeypatch.setattr(commit.objc_runtime, "get_class", lambda _name: None)
        assert commit.clipboard_holds_plain_text() is False

    def test_objc_runtime_never_restyles_the_shared_message_send(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-5: signatures are bound per CFUNCTYPE, so concurrent callers cannot race on one attribute.
        # Loader, cast and CFUNCTYPE are faked so the binding logic runs unchanged on hosts without libobjc.
        class _FuncPtr:
            def __init__(self, name: str) -> None:
                self.name = name
                self.restype = ctypes.c_int  # ctypes' default; it must survive every call below
                self.argtypes = None

        pointer = _FuncPtr("objc_msgSend")
        loaded: list[str] = []
        library = SimpleNamespace(
            objc_msgSend=pointer,
            objc_getClass=_FuncPtr("objc_getClass"),
            sel_registerName=_FuncPtr("sel_registerName"),
        )
        signatures: list[tuple[object, ...]] = []
        calls: list[tuple[str, tuple[object, ...]]] = []

        def _cfunctype(restype, *argtypes):
            signature = (restype, *argtypes)
            signatures.append(signature)

            def _bound(address):
                def _call(*args):
                    calls.append((address, args))
                    return None if restype is objc_runtime.OBJECT else 0  # NULL, as CFUNCTYPE yields it

                return _call

            return _bound

        monkeypatch.setattr(ctypes, "CDLL", lambda path: loaded.append(path) or library)
        monkeypatch.setattr(ctypes, "cast", lambda func, _type: SimpleNamespace(value=func.name))
        monkeypatch.setattr(ctypes, "CFUNCTYPE", _cfunctype)
        monkeypatch.setattr(objc_runtime, "_BOUND", {})

        assert objc_runtime.send(0, b"anything", (ctypes.c_void_p, 0)) is None
        assert objc_runtime.send_integer(0, b"count") == 0
        assert pointer.restype is ctypes.c_int and pointer.argtypes is None
        signature = (objc_runtime.OBJECT, objc_runtime.OBJECT)
        bound = objc_runtime._bind("objc_msgSend", objc_runtime.OBJECT, signature)
        assert callable(bound) and objc_runtime._bind("objc_msgSend", objc_runtime.OBJECT, signature) is bound
        # objc_msgSend with an argument, sel_registerName, then the 2-argument send for each return type:
        # four distinct signatures, each bound exactly once (the explicit _bind below is a cache hit).
        assert signatures == [
            (objc_runtime.OBJECT, objc_runtime.OBJECT, objc_runtime.OBJECT, ctypes.c_void_p),
            (objc_runtime.OBJECT, ctypes.c_char_p),
            (objc_runtime.INTEGER, objc_runtime.OBJECT, objc_runtime.OBJECT),
            (objc_runtime.OBJECT, objc_runtime.OBJECT, objc_runtime.OBJECT),
        ]
        # Binding makes no native call. Each send then resolves its selector (NULL here) and is
        # invoked once with that NULL selector; an object result of NULL comes back as None while an
        # integer result of 0 comes back as 0.
        assert calls == [
            ("sel_registerName", (b"anything",)),
            ("objc_msgSend", (0, None, 0)),
            ("sel_registerName", (b"count",)),
            ("objc_msgSend", (0, None)),
        ]
        assert loaded and set(loaded) == {"/usr/lib/libobjc.dylib"}
        assert pointer.restype is ctypes.c_int and pointer.argtypes is None

    @pytest.mark.skipif(not IS_DARWIN, reason="libobjc calls need macOS")
    def test_objc_runtime_threads_do_not_crash(self) -> None:
        import threading

        results: list[object] = []
        errors: list[BaseException] = []

        def _worker(kind: str) -> None:
            try:
                for _ in range(2000):
                    string = objc_runtime.send(objc_runtime.get_class(b"NSString"), b"stringWithUTF8String:", (ctypes.c_char_p, b"x"))
                    if kind == "int":
                        results.append(objc_runtime.send_integer(string, b"length"))
                    else:
                        results.append(objc_runtime.send(string, b"uppercaseString"))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        # Two return-ABIs x 8 threads interleave the same selector with different signatures.
        threads = [threading.Thread(target=_worker, args=(kind,)) for kind in ("int", "object") for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors and len(results) == 16 * 2000

    def test_context_probe_survives_null_pointers(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The framework loader is faked, so the NULL handling runs unchanged on hosts without AppKit.
        loaded: list[str] = []
        monkeypatch.setattr(context.ctypes, "CDLL", lambda path: loaded.append(path))
        monkeypatch.setattr(
            context.objc_runtime,
            "_bind",
            lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("a NULL probe must not reach libobjc")),
        )
        monkeypatch.setattr(context.objc_runtime, "get_class", lambda _name: 0)
        assert context.frontmost_app_name() == ""
        assert loaded == ["/System/Library/Frameworks/AppKit.framework/AppKit"]
        monkeypatch.setattr(context.objc_runtime, "get_class", lambda _name: 1)
        monkeypatch.setattr(context.objc_runtime, "send", lambda *_a, **_k: None)
        assert context.frontmost_app_name() == ""

    def test_settings_urls_and_allowlist(self, monkeypatch: pytest.MonkeyPatch) -> None:
        opened: list[str] = []
        monkeypatch.setattr(permissions.subprocess, "run", lambda cmd, **k: opened.append(cmd) or SimpleNamespace(returncode=0))
        assert permissions.open_privacy_settings("mic") is True
        assert opened == [["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"]]
        assert permissions.PRIVACY_SETTINGS_URLS["input"].endswith("Privacy_ListenEvent")
        with pytest.raises(ValueError):
            permissions.open_privacy_settings("x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent; rm -rf /")
        assert len(opened) == 1

    def test_endpoint_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import urllib.error

        monkeypatch.setattr(
            permissions.urllib.request,
            "urlopen",
            lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("refused")),
        )
        assert permissions.probe_endpoint("http://asr:1/")[0] is False
        assert permissions.probe_endpoint("")[2] == "empty endpoint"
        reached: list[str] = []

        class _Response:
            status = 200

            def __init__(self, url: str, **kwargs: object) -> None:
                reached.append(url)

            def __enter__(self) -> _Response:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

        monkeypatch.setattr(permissions.urllib.request, "urlopen", _Response)
        assert permissions.probe_endpoint("http://asr:1/") == (True, 200, "ok")
        assert reached == ["http://asr:1/v1/models"]


class TestMacosCli:
    def test_check_reports_every_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/" + name)
        monkeypatch.setattr(cli, "microphone_authorization_status", lambda: "denied")
        monkeypatch.setattr(cli, "accessibility_trusted", lambda: False)
        monkeypatch.setattr(cli, "input_monitoring_trusted", lambda: True)
        monkeypatch.setattr(cli, "list_audio_devices", lambda _: [(0, "mic")])
        monkeypatch.setattr(cli.launchagent, "status", lambda: "not installed")
        monkeypatch.setattr(cli, "probe_endpoint", lambda url, **k: (True, 200, "ok"))
        ok, lines = cli.run_check(asr_endpoint="http://asr:42100")
        assert ok is False
        assert "[FAIL] 麦克风 (Microphone): denied" in lines
        assert "[FAIL] 辅助功能 (Accessibility)" in lines[3]
        assert "[PASS] 输入监控 (Input Monitoring): 已授权" in lines[4]
        assert any(line.startswith("[PASS] ASR 连通性") for line in lines)
        assert cli.run_check(asr_endpoint="")[-1][-2].startswith("[SKIP] ASR")

    def test_cli_dispatch(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        assert cli.build_parser().parse_args(["--check"]).check is True
        assert cli.build_parser().parse_args([]).command is None
        monkeypatch.setattr(cli, "list_audio_devices", lambda _: [(0, "mic"), (1, "usb")])
        monkeypatch.setattr(cli, "resolve_ffmpeg_binary", lambda: "/usr/bin/ffmpeg")
        assert cli.main(["devices"]) == 0
        monkeypatch.setattr(cli, "open_privacy_settings", lambda kind: kind == "mic")
        assert cli.main(["--open", "mic"]) == 0 and cli.main(["--open", "input"]) == 1

    def test_run_refuses_to_start_without_recorder(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        def _boom(ffmpeg) -> str:
            raise RuntimeError("未检测到麦克风设备")

        monkeypatch.setattr(cli, "choose_record_backend", _boom)
        monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/ffmpeg")
        assert cli.main(["run"]) == 1
        assert "未检测到麦克风设备" in capsys.readouterr().err

    def test_run_forwards_daemon_flags(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # P1-6: the daemon owns --asr-endpoint; the wrapper must forward, never consume or reject it.
        seen: list[list[str]] = []
        monkeypatch.setattr(cli.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
        monkeypatch.setattr(cli, "choose_record_backend", lambda _ffmpeg: "avfoundation")
        monkeypatch.setattr(sys, "argv", ["recordian-macos"])
        monkeypatch.setattr("recordian.hotkey_dictate.main", lambda: seen.append(sys.argv[1:]))
        endpoint = "http://asr.invalid:8000/v1/audio/transcriptions"
        assert cli.main(["run", "--asr-provider", "http-cloud", "--asr-endpoint", endpoint, "--hotkey", "<alt_r>"]) == 0
        assert cli.main(["--asr-provider", "http-cloud", "--hotkey", "<cmd_r>"]) == 0  # no subcommand = run
        assert cli.main(["--asr-endpoint", endpoint]) == 0  # consumed before the subcommand, handed back
        assert cli.main(["run", "--asr-endpoint", endpoint]) == 0
        assert seen == [
            ["--asr-provider", "http-cloud", "--asr-endpoint", endpoint, "--hotkey", "<alt_r>"],
            ["--asr-provider", "http-cloud", "--hotkey", "<cmd_r>"],
            ["--asr-endpoint", endpoint],
            ["--asr-endpoint", endpoint],
        ]

    def test_check_keeps_its_own_endpoint(self, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
        endpoints: list[str] = []
        monkeypatch.setattr(cli, "run_check", lambda *, asr_endpoint: endpoints.append(asr_endpoint) or (True, []))
        assert cli.main(["check", "--asr-endpoint", "http://a"]) == 0
        assert cli.main(["--check", "--asr-endpoint", "http://b"]) == 0
        assert endpoints == ["http://a", "http://b"]

    def test_stop_daemon_reaps_terminates_and_kills_on_timeout(self) -> None:
        # P1-7: an unreaped daemon stays a zombie and keeps hotkey-dictate.lock.
        import subprocess

        assert menubar.stop_daemon(None) == "already_exited"
        exited = subprocess.Popen([sys.executable, "-c", "pass"])
        exited.wait()
        assert menubar.stop_daemon(exited) == "already_exited"

        def _daemon(ignore_term: str) -> subprocess.Popen[bytes]:
            # Trailing command keeps sh from exec-ing sleep, which would drop the trap.
            daemon = subprocess.Popen(["/bin/sh", "-c", f"trap '{ignore_term}' TERM; sleep 60 || :"])
            time.sleep(0.5)  # let the trap be installed before the signal arrives
            return daemon

        polite = _daemon('-')
        try:
            assert menubar.stop_daemon(polite) == "terminated"
            assert polite.poll() is not None  # reaped by wait()
        finally:
            menubar.stop_daemon(polite)
        stubborn = _daemon('')
        try:
            started = time.perf_counter()
            assert menubar.stop_daemon(stubborn) == "killed"
            assert stubborn.poll() is not None and time.perf_counter() - started >= 3.0
        finally:
            menubar.stop_daemon(stubborn)

    def test_launchagent_plist(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        # launchctl must stay mocked: a real bootstrap registers the agent in the user's GUI session.
        calls: list[list[str]] = []
        monkeypatch.setattr(launchagent.subprocess, "run", lambda cmd, **k: calls.append(cmd) or SimpleNamespace(returncode=0, stderr="", stdout="state = running\n"))
        monkeypatch.setattr(launchagent.Path, "home", lambda: tmp_path)
        path = launchagent.install(["run"])
        plist = plistlib.loads(path.read_bytes())
        assert plist["Label"] == launchagent.LABEL and plist["RunAtLoad"] is True
        assert plist["ProgramArguments"][-1] == "run"
        assert calls[-1][:3] == ["launchctl", "bootstrap", f"gui/{os.getuid()}"]
        assert launchagent.status() == "installed, loaded, state=running"
        assert any("removed" in m for m in launchagent.uninstall())
        assert any(cmd[1] == "bootout" for cmd in calls)
        assert launchagent.status() == "not installed"

def test_menubar_degrades_without_rumps(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def _no_rumps(name, *args, **kwargs):
        if name == "rumps":
            raise ImportError
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_rumps)
    assert __import__("recordian.macos.menubar", fromlist=["x"]).build_app() is None
    assert cli.main(["menubar"]) == 1


def test_entry_point_registered() -> None:
    text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert 'recordian-macos = "recordian.macos.cli:main"' in text
    assert subprocess.run([sys.executable, "-m", "recordian.macos.cli", "--help"], capture_output=True).returncode == 0


class TestFfmpegResolutionMinimalPath:
    """LaunchServices minimal-PATH fallback: ffmpeg must be found (or clearly reported missing)."""

    def test_fallback_hits_homebrew_candidate_when_path_minimal(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake = tmp_path / "opt" / "homebrew" / "bin" / "ffmpeg"
        fake.parent.mkdir(parents=True)
        fake.write_text("#!/bin/sh\n", encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setattr(audio.shutil, "which", lambda _name: None)
        monkeypatch.setattr(audio, "FFMPEG_FALLBACK_CANDIDATES", (str(fake),))
        assert audio.resolve_ffmpeg_binary() == str(fake)

    def test_fallback_skips_non_executable_candidate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        fake = tmp_path / "opt" / "homebrew" / "bin" / "ffmpeg"
        fake.parent.mkdir(parents=True)
        fake.write_text("not executable", encoding="utf-8")
        fake.chmod(0o644)
        monkeypatch.setattr(audio.shutil, "which", lambda _name: None)
        monkeypatch.setattr(audio, "FFMPEG_FALLBACK_CANDIDATES", (str(fake),))
        assert audio.resolve_ffmpeg_binary() is None

    def test_missing_ffmpeg_reports_ffmpeg_not_no_mic(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """负测：ffmpeg 缺失必须报「未找到 ffmpeg」，绝不伪装成「未检测到麦克风设备」。"""
        monkeypatch.setattr(audio, "resolve_ffmpeg_binary", lambda: None)
        monkeypatch.setattr(cli, "resolve_ffmpeg_binary", lambda: None)
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "authorized")
        with pytest.raises(RuntimeError, match="未找到 ffmpeg"):
            audio.choose_record_backend(None)
        with pytest.raises(RuntimeError) as excinfo:
            cli.choose_record_backend(cli.resolve_ffmpeg_binary())
        assert "未检测到麦克风" not in str(excinfo.value)

    def test_choose_backend_uses_resolved_fallback_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        def _fake_list(ffmpeg_bin: str) -> list[tuple[int, str]]:
            calls.append(ffmpeg_bin)
            return [(0, "mic")]

        monkeypatch.setattr(audio, "resolve_ffmpeg_binary", lambda: "/opt/homebrew/bin/ffmpeg")
        monkeypatch.setattr(audio, "list_audio_devices", _fake_list)
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "authorized")
        assert audio.choose_record_backend(audio.resolve_ffmpeg_binary()) == "avfoundation"
        assert calls == ["/opt/homebrew/bin/ffmpeg"]


class TestMicrophonePermissionRequest:
    """主动 requestAccessForMediaType：非 macOS / 防重入 / 回调状态映射。"""

    @pytest.fixture(autouse=True)
    def _reset_mic_in_flight_guard(self):
        with permissions._mic_request_lock:
            permissions._mic_request_in_flight = False
        try:
            yield
        finally:
            with permissions._mic_request_lock:
                permissions._mic_request_in_flight = False

    def test_non_darwin_returns_false_without_crash(self) -> None:
        if sys.platform == "darwin":
            pytest.skip("negative test targets non-macOS CI")
        assert permissions.request_microphone_permission() == permissions.MIC_REQUEST_UNAVAILABLE

    def test_in_flight_guard_blocks_stacked_prompts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(permissions.sys, "platform", "darwin")
        fake_module = SimpleNamespace()
        calls: list[object] = []

        class _Device:
            @staticmethod
            def requestAccessForMediaType_completionHandler_(media: str, handler: object) -> None:
                calls.append((media, handler))

        fake_module.AVCaptureDevice = _Device
        monkeypatch.setitem(sys.modules, "AVFoundation", fake_module)
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "not_determined")

        seen: list[str] = []
        assert permissions.request_microphone_permission(seen.append) == permissions.MIC_REQUEST_REQUESTED
        # 防重入：in-flight 期间第二次请求返回 in_progress，绝不无限连弹。
        assert permissions.request_microphone_permission(seen.append) == permissions.MIC_REQUEST_IN_PROGRESS
        assert len(calls) == 1
        assert calls[0][0] == "soun"
        # 模拟用户点「允许」：completion handler 回带 authorized，并释放 in-flight 锁。
        handler = calls[0][1]
        monkeypatch.setattr(permissions, "microphone_authorization_status", lambda: "authorized")
        handler(True)  # type: ignore[operator]
        assert seen == ["authorized"]
        assert permissions.request_microphone_permission(seen.append) == permissions.MIC_REQUEST_REQUESTED
        # 收尾：完成最后一次请求的回调，释放 in-flight 锁，避免污染后续用例。
        calls[0][1](True)  # type: ignore[operator]

    def test_prompt_exception_fails_closed_and_releases_guard(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(permissions.sys, "platform", "darwin")

        class _BoomDevice:
            @staticmethod
            def requestAccessForMediaType_completionHandler_(_media: str, _handler: object) -> None:
                raise RuntimeError("AVFoundation exploded")

        class _OkDevice:
            @staticmethod
            def requestAccessForMediaType_completionHandler_(_media: str, _handler: object) -> None:
                return None

        monkeypatch.setitem(sys.modules, "AVFoundation", SimpleNamespace(AVCaptureDevice=_BoomDevice))
        assert permissions.request_microphone_permission() == permissions.MIC_REQUEST_UNAVAILABLE
        # 异常后 in-flight 锁已释放：换正常实现可立即再弹，绝不永久卡死。
        monkeypatch.setitem(sys.modules, "AVFoundation", SimpleNamespace(AVCaptureDevice=_OkDevice))
        assert permissions.request_microphone_permission() == permissions.MIC_REQUEST_REQUESTED
