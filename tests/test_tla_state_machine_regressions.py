"""Regression tests reproducing every TLC-verified state-machine counterexample.

Each test maps 1-to-1 to a formal invariant violation caught by TLC in
``formal/tla/*.tla`` (with ``FixEnabled = FALSE``) and proved absent across
the full reachable state space (with ``FixEnabled = TRUE``).
"""

from __future__ import annotations

import argparse
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian.agent_entry import AgentHub
from recordian.agent_response_overlay import AgentResponseOverlay
from recordian.continuous_dictation import run_continuous_dictation
from recordian.linux_commit import CommitResult, CompositionRefusedError
from recordian.linux_dictate import RecordProcessHandle
from recordian.providers.base import ASRProviderCapabilities, ASRResult
from recordian.providers.confucius_asr import ConfuciusProtocolError, ConfuciusRealtimeSession
from recordian.realtime_asr import _RealtimeASRWorkerHandle, _start_realtime_asr_worker
from recordian.recording_controller import build_ptt_hotkey_handlers
from recordian.streaming_correction import StreamingHotwordCorrector
from recordian.tray_app import TrayApp, UiState
from recordian.tray_speaker_wizard import open_speaker_enrollment_wizard
from recordian.waveform_renderer import desired_tick_interval_seconds

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _DummyProvider:
    provider_name = "confucius-asr"

    def capabilities(self) -> ASRProviderCapabilities:
        return ASRProviderCapabilities(realtime_streaming=True, streaming=True)

    def transcribe_file(self, wav_path: Path, *, hotwords: list[str]) -> ASRResult:
        return ASRResult(text="测试", model_name="confucius-asr")


class _DummyCommitter:
    backend_name = "stdout"

    def commit(self, text: str) -> CommitResult:
        return CommitResult(backend="stdout", committed=True, detail="ok", outcome="committed")


def _base_args() -> argparse.Namespace:
    return argparse.Namespace(
        cooldown_ms=0,
        record_backend="ffmpeg-pulse",
        commit_backend="stdout",
        enable_auto_lexicon=False,
        debug_diagnostics=False,
        enable_text_refine=False,
        warmup=False,
        record_format="wav",
        input_device="default",
        channels=1,
        sample_rate=16000,
        wake_use_semantic_gate=False,
        wake_owner_verify=False,
        hotword=[],
        auto_hard_enter=False,
        enable_streaming_refine=False,
        enable_streaming_commit=True,
        enable_semif_correction=False,
        asr_timeout_s=2.0,
    )


def _patch_controller_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("recordian.recording_controller.ensure_ffmpeg_available", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        "recordian.recording_controller.choose_record_backend", lambda requested, ffmpeg_bin: "ffmpeg-pulse"
    )
    monkeypatch.setattr("recordian.recording_controller.resolve_committer", lambda backend: _DummyCommitter())
    monkeypatch.setattr("recordian.recording_controller.create_provider", lambda args: _DummyProvider())
    monkeypatch.setattr("recordian.recording_controller.get_focused_window_id", lambda: None)
    monkeypatch.setattr("recordian.recording_controller.start_wake_session_monitor", lambda context: SimpleNamespace())


# ---------------------------------------------------------------------------
# Model 1: RecordingController.tla
# ---------------------------------------------------------------------------


def test_stop_record_process_failure_cancels_realtime_worker_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V1.2: stop_record_process + temp_dir.cleanup error must cancel worker and release lock."""
    _patch_controller_deps(monkeypatch)

    cancel_session_calls = 0
    cancel_comp_calls = 0

    class _FakeCompSession:
        def cancel(self) -> None:
            nonlocal cancel_comp_calls
            cancel_comp_calls += 1

    thread = threading.Thread(target=lambda: None, daemon=True)
    thread.start()
    worker = _RealtimeASRWorkerHandle(thread=thread, cancel_event=threading.Event())
    worker.composition_session = _FakeCompSession()

    def _cancel_session() -> None:
        nonlocal cancel_session_calls
        cancel_session_calls += 1

    worker.cancel_session = _cancel_session

    def _fake_start_record_process(**kwargs: object) -> RecordProcessHandle:
        kwargs["output_path"].write_bytes(b"")  # type: ignore[union-attr]
        return RecordProcessHandle(process=SimpleNamespace(poll=lambda: 0), monitor_stream=io.BytesIO(b""))

    class _FailingTempDir:
        def __class_getitem__(cls, item: object) -> type[_FailingTempDir]:
            return cls

        def __init__(self, *args: object, **kwargs: object) -> None:
            self._real = Path("/tmp/rec-t-failing-td")
            self._real.mkdir(parents=True, exist_ok=True)
            self.name = str(self._real)

        def cleanup(self) -> None:
            raise OSError("simulated busy temp dir")

    stop_should_fail = {"flag": True}

    def _fake_stop_record_process(*args: object, **kwargs: object) -> None:
        if stop_should_fail["flag"]:
            raise RuntimeError("ffmpeg stop failed")

    monkeypatch.setattr("recordian.recording_controller.start_record_process", _fake_start_record_process)
    monkeypatch.setattr("recordian.recording_controller.stop_record_process", _fake_stop_record_process)
    monkeypatch.setattr("recordian.recording_controller.TemporaryDirectory", _FailingTempDir)
    monkeypatch.setattr("recordian.recording_controller._start_realtime_asr_worker", lambda **kwargs: worker)

    errors: list[dict[str, object]] = []
    start, stop, _exit, _stop_event = build_ptt_hotkey_handlers(
        args=_base_args(),
        on_result=lambda p: None,
        on_error=errors.append,
        on_busy=lambda p: None,
        on_state=lambda p: None,
    )

    assert start() is True
    assert stop() is False
    assert worker.cancel_event.is_set() is True
    assert cancel_session_calls == 1
    assert cancel_comp_calls == 1
    assert any("ffmpeg stop failed" in str(e.get("error", "")) for e in errors)

    # Lock must NOT be deadlocked after stop_record_process + temp_dir.cleanup errors.
    stop_should_fail["flag"] = False
    assert start() is True


def test_start_abort_after_spawn_before_publish_releases_lock_and_mute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V1.2: failure after start_record_process & mute before publish must release everything."""
    _patch_controller_deps(monkeypatch)

    mute_ended = {"count": 0}
    stopped_handles: list[object] = []

    class _FakeLease:
        def end(self) -> None:
            mute_ended["count"] += 1

    def _fake_start_record_process(**kwargs: object) -> RecordProcessHandle:
        kwargs["output_path"].write_bytes(b"")  # type: ignore[union-attr]
        return RecordProcessHandle(process=SimpleNamespace(poll=lambda: 0), monitor_stream=io.BytesIO(b""))

    perf_calls = {"n": 0}

    def _flaky_perf_counter() -> float:
        perf_calls["n"] += 1
        if perf_calls["n"] == 1:
            raise RuntimeError("injected failure right before state publish")
        return 1.0

    monkeypatch.setattr("recordian.recording_controller.begin_output_mute", lambda: _FakeLease())
    monkeypatch.setattr("recordian.recording_controller.start_record_process", _fake_start_record_process)
    monkeypatch.setattr(
        "recordian.recording_controller.stop_record_process",
        lambda handle, **kwargs: stopped_handles.append(handle),
    )
    monkeypatch.setattr("recordian.recording_controller.time.perf_counter", _flaky_perf_counter)

    start, _stop, _exit, _stop_event = build_ptt_hotkey_handlers(
        args=_base_args(),
        on_result=lambda p: None,
        on_error=lambda p: None,
        on_busy=lambda p: None,
        on_state=lambda p: None,
    )

    with pytest.raises(RuntimeError, match="injected failure"):
        start()

    assert mute_ended["count"] == 1
    assert len(stopped_handles) == 1
    # Lock must be free for the next recording.
    assert start() is True


def test_lock_released_before_on_result_eliminates_voice_wake_busy_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V1.3: calling start() synchronously inside on_result must NOT hit busy lock."""
    _patch_controller_deps(monkeypatch)

    def _fake_start_record_process(**kwargs: object) -> RecordProcessHandle:
        kwargs["output_path"].write_bytes(b"")  # type: ignore[union-attr]
        return RecordProcessHandle(process=SimpleNamespace(poll=lambda: 0), monitor_stream=io.BytesIO(b""))

    monkeypatch.setattr("recordian.recording_controller.start_record_process", _fake_start_record_process)
    monkeypatch.setattr("recordian.recording_controller.stop_record_process", lambda *a, **k: None)
    monkeypatch.setattr("recordian.recording_controller._start_realtime_asr_worker", lambda **kwargs: None)

    def _fake_pipeline(ctx) -> None:  # noqa: ANN001
        ctx.on_result({"event": "result", "result": {"text": "ok", "commit": {"outcome": "committed"}}})

    monkeypatch.setattr("recordian.recording_controller.run_postprocess_pipeline", _fake_pipeline)

    busy_events: list[dict[str, object]] = []
    restart_ok = {"value": None}
    done = threading.Event()
    start_ref: dict[str, object] = {}

    def _on_result(payload: dict[str, object]) -> None:
        if restart_ok["value"] is None:
            restart_ok["value"] = start_ref["fn"]("voice_wake")  # type: ignore[operator]
            done.set()

    start, stop, exit_fn, _stop_event = build_ptt_hotkey_handlers(
        args=_base_args(),
        on_result=_on_result,
        on_error=lambda p: None,
        on_busy=busy_events.append,
        on_state=lambda p: None,
    )
    start_ref["fn"] = start

    assert start() is True
    assert stop() is True
    assert done.wait(timeout=2.0) is True
    assert restart_ok["value"] is True
    assert busy_events == []
    exit_fn()


def test_unmute_failure_during_stop_does_not_clobber_status_before_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V1.1b: _restore_output failure on stop must not emit error before processing_started."""
    _patch_controller_deps(monkeypatch)

    class _FailingUnmuteLease:
        def end(self) -> None:
            raise RuntimeError("pactl failed")

    def _fake_start_record_process(**kwargs: object) -> RecordProcessHandle:
        kwargs["output_path"].write_bytes(b"")  # type: ignore[union-attr]
        return RecordProcessHandle(process=SimpleNamespace(poll=lambda: 0), monitor_stream=io.BytesIO(b""))

    monkeypatch.setattr("recordian.recording_controller.begin_output_mute", lambda: _FailingUnmuteLease())
    monkeypatch.setattr("recordian.recording_controller.start_record_process", _fake_start_record_process)
    monkeypatch.setattr("recordian.recording_controller.stop_record_process", lambda *a, **k: None)
    monkeypatch.setattr("recordian.recording_controller._start_realtime_asr_worker", lambda **kwargs: None)

    def _fake_pipeline(ctx) -> None:  # noqa: ANN001
        ctx.on_result({"event": "result", "result": {"text": "ok"}})

    monkeypatch.setattr("recordian.recording_controller.run_postprocess_pipeline", _fake_pipeline)

    timeline: list[str] = []
    error_seen = threading.Event()

    def _record(ev: dict[str, object]) -> None:
        kind = str(ev.get("event", ""))
        timeline.append(kind)
        if kind == "error":
            error_seen.set()

    start, stop, exit_fn, _stop_event = build_ptt_hotkey_handlers(
        args=_base_args(),
        on_result=_record,
        on_error=_record,
        on_busy=_record,
        on_state=_record,
    )

    assert start() is True
    assert stop() is True
    assert error_seen.wait(timeout=2.0) is True
    exit_fn()

    assert timeline.index("processing_started") < timeline.index("result") < timeline.index("error")


# ---------------------------------------------------------------------------
# Model 2: RealtimeCommitLifecycle.tla
# ---------------------------------------------------------------------------


def test_realtime_asr_cancel_after_composition_refusal_keeps_suppressed_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V2.1: cancel_event after CompositionRefusedError must keep outcome == commit_info['outcome']."""

    refused_seen = threading.Event()
    allow_drain = threading.Event()

    class _RefusingCommitter:
        backend_name = "fcitx"
        supports_composition = True

        def begin_composition(self) -> object:
            refused_seen.set()
            raise CompositionRefusedError("user preedit active")

    class _FakeASRSession:
        elapsed_ms = 5.0

        def push_audio(self, raw: bytes) -> dict[str, str]:
            return {"text": "部分"}

        def finish(self) -> ASRResult:
            return ASRResult(text="部分", model_name="confucius-asr")

        def cancel(self) -> None:
            pass

    class _FakeStreamingProvider:
        provider_name = "confucius-asr"

        def supports_realtime_transcription(self) -> bool:
            return True

        def capabilities(self) -> ASRProviderCapabilities:
            return ASRProviderCapabilities(realtime_streaming=True, streaming=True)

        def start_realtime_session(self, **kwargs: object) -> _FakeASRSession:
            return _FakeASRSession()

    # Wait until main thread sets cancel_event after refusal is observed, then return EOF.
    class _ChunkStream:
        def __init__(self) -> None:
            self._count = 0

        def read(self, n: int) -> bytes:
            self._count += 1
            if self._count == 1:
                allow_drain.wait(timeout=2.0)
                return b"\x00" * n
            return b""

        def close(self) -> None:
            pass

    def _fake_open_comp(_committer: object) -> object:
        refused_seen.set()
        raise CompositionRefusedError("user preedit active")

    monkeypatch.setattr("recordian.linux_commit.open_composition_session", _fake_open_comp)
    monkeypatch.setattr("recordian.realtime_asr.open_monitor_stream_reader", lambda _h: _ChunkStream())

    handle = RecordProcessHandle(process=SimpleNamespace(poll=lambda: None), monitor_stream=None)
    worker = _start_realtime_asr_worker(
        args=_base_args(),
        record_handle=handle,
        provider=_FakeStreamingProvider(),
        committer=_RefusingCommitter(),
        enable_local_commit=True,
        auto_hard_enter=False,
        resolve_hotwords=lambda: [],
        normalize_final_text=lambda s: s,
        on_state=lambda e: None,
        on_capture_fatal=None,
    )
    assert worker is not None
    assert refused_seen.wait(timeout=2.0) is True
    # Deterministically fire cancel_event AFTER CompositionRefusedError was recorded.
    worker.cancel_event.set()
    allow_drain.set()
    worker.thread.join(timeout=2.0)

    assert worker.composition_refused is True
    assert worker.commit_info is not None
    assert worker.outcome == "suppressed"
    assert worker.commit_info["outcome"] == "suppressed"


def test_continuous_dictation_uncertain_commit_not_downgraded_by_cancel_event() -> None:
    """TLC V2.2: uncertain commit outcome must NOT be downgraded to cancelled when cancel_event is set."""
    cancel_event = threading.Event()

    class _UncertainSession:
        active = True
        supports_segments = True
        supports_buffered_continuous = False
        stale_reason = ""

        def update_preedit(self, text: str) -> CommitResult:
            return CommitResult(backend="fcitx", committed=False, detail="ok", outcome="preedit")

        def commit(self, text: str) -> CommitResult:
            # Controller timeout fires concurrently with an uncertain final CommitSession reply.
            cancel_event.set()
            return CommitResult(backend="fcitx", committed=False, detail="dbus_timeout", outcome="uncertain")

        def commit_segment(self, text: str) -> CommitResult:
            # Controller timeout fires concurrently with an uncertain DBus reply.
            cancel_event.set()
            return CommitResult(backend="fcitx", committed=False, detail="dbus_timeout", outcome="uncertain")

        def cancel(self) -> CommitResult:
            self.active = False
            return CommitResult(backend="fcitx", committed=False, detail="cancelled", outcome="cancelled")

    class _FakeASRSession:
        elapsed_ms = 10.0

        def push_audio(self, raw: bytes) -> dict[str, str]:
            # Emit a completed sentence to trigger segment boundary commit.
            return {"text": "你好世界。"}

        def finish(self) -> ASRResult:
            return ASRResult(text="你好世界。", model_name="confucius-asr")

        def cancel(self) -> None:
            pass

    class _FakeProvider:
        provider_name = "confucius-asr"

        def start_realtime_session(self, **kwargs: object) -> _FakeASRSession:
            return _FakeASRSession()

    class _FakeMonitorReader:
        def __init__(self) -> None:
            self._sent = 0

        def read(self, n: int) -> bytes:
            self._sent += 1
            # Feed enough samples to trigger segmentation flush.
            if self._sent <= 3:
                return b"\x00" * n
            return b""

        def close(self) -> None:
            pass

    worker = SimpleNamespace(
        cancel_event=cancel_event,
        cancel_session=lambda: None,
        composition_session=None,
        composition_started=False,
        composition_active=False,
        session_stale=False,
        segments_committed=0,
        outcome="",
        error="",
        final_text="",
        commit_info=None,
        transcript_path="",
    )

    class _NoopCorrector:
        def submit(self, text: str) -> str:
            return text

        def poll(self, text: str) -> str:
            return text

        def finish(self, text: str) -> str:
            return text

        def cancel(self) -> None:
            pass

        def close(self) -> None:
            pass

    run_continuous_dictation(
        worker=worker,
        session=_UncertainSession(),
        provider=_FakeProvider(),
        reader=_FakeMonitorReader(),
        cancel_event=cancel_event,
        args=_base_args(),
        chunk_bytes=1024,
        sample_rate=16000,
        channels=1,
        build_corrector=lambda ctx: _NoopCorrector(),
        resolve_hotwords=lambda: [],
        normalize_final_text=lambda s: s,
        on_state=lambda e: None,
        on_capture_fatal=None,
        refine_enabled=False,
        auto_hard_enter=False,
        streaming_committer=_DummyCommitter(),
    )

    assert worker.outcome == "uncertain"
    assert worker.commit_info is not None
    assert worker.commit_info["outcome"] == "uncertain"
    assert worker.commit_info["incomplete"] is True
    assert "你好世界" in str(worker.commit_info.get("recovery_text", ""))
    if worker.transcript_path:
        Path(worker.transcript_path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Model 3: ConfuciusWireProtocol.tla
# ---------------------------------------------------------------------------


def test_confucius_push_audio_rejects_after_server_midstream_close() -> None:
    """TLC V3.1: push_audio must fail fast once server sends a mid-stream CLOSE frame."""
    import json
    import queue as q_mod
    import struct

    class _Frame:
        def __init__(self, opcode: int, data: bytes | str) -> None:
            self.opcode = opcode
            self.data = data

    class _FakeWS:
        def __init__(self) -> None:
            self.inbox: q_mod.Queue[tuple[int, _Frame]] = q_mod.Queue()
            self.inbox.put((0x1, _Frame(0x1, json.dumps({"status": "connected"}))))
            self.closed = False

        def send(self, data: str) -> None:
            pass

        def send_binary(self, data: bytes) -> None:
            pass

        def recv_data_frame(self, control_frame: bool = True) -> tuple[int, _Frame]:
            return self.inbox.get(timeout=0.5)

        def close(self, timeout: float | None = None) -> None:
            self.closed = True

        def shutdown(self) -> None:
            self.closed = True

    ws = _FakeWS()
    ws_mod = SimpleNamespace(create_connection=lambda url, timeout=5.0: ws)
    session = ConfuciusRealtimeSession(
        ws_url="ws://127.0.0.1:8321/asr_stream_api_v1",
        api_key=None,
        language="zhen",
        system_prompt="",
        timeout_s=2.0,
        use_vad=True,
        ws_module=ws_mod,
    )
    session.start()

    # Server sends mid-stream CLOSE 1008 (backpressure) before client sends EOS.
    ws.inbox.put((0x8, _Frame(0x8, struct.pack("!H", 1008) + b"server backpressure")))
    assert session._done.wait(timeout=2.0) is True

    # Next push_audio must immediately fail with ConfuciusProtocolError instead of queueing.
    with pytest.raises(ConfuciusProtocolError, match="1008"):
        session.push_audio(b"\x00\x00\x00\x00")

    # finish() also surfaces the exact 1008 protocol error cleanly.
    with pytest.raises(ConfuciusProtocolError, match="1008"):
        session.finish()
    session.cancel()


# ---------------------------------------------------------------------------
# Model 4: StreamingCorrection.tla
# ---------------------------------------------------------------------------


def test_streaming_corrector_judge_exception_keeps_worker_alive_and_wakes_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLC V4.1: unexpected exception inside _judge must not kill worker or strand finish()."""
    corrector = StreamingHotwordCorrector(
        ["Recordian", "北冥引擎"],
        endpoint="http://127.0.0.1:1",
        timeout_s=1.0,
        enabled=True,
        provider="jev",
        jev_argv=("true",),
        contextual_aliases=[{"heard": "背名", "word": "北冥", "meaning": "引擎"}],
    )
    calls = {"n": 0}

    def _flaky_judge(job, session, endpoint, timeout_s) -> str:  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("unexpected judge crash")
        return job.deterministic.replace("背名", "北冥")

    monkeypatch.setattr(corrector, "_judge", _flaky_judge)
    # Force a job that needs judgment on the first call, then recover on the second.
    monkeypatch.setattr(
        corrector,
        "_prepare",
        lambda text: (text, {"surface": "背名", "start": 0, "end": 2, "candidates": ["北冥"]}, []),
    )

    try:
        t0 = time.monotonic()
        res1 = corrector.finish("背名测试")
        elapsed = time.monotonic() - t0
        assert res1 == "背名测试"
        # Must wake immediately (not hang for the 1.0s finish timeout).
        assert elapsed < 0.4
        assert corrector._inflight is None
        assert corrector._thread is not None and corrector._thread.is_alive()

        # Subsequent call still works cleanly because the worker survived.
        res2 = corrector.finish("背名第二次")
        assert res2 == "北冥第二次"
    finally:
        corrector.close()


# ---------------------------------------------------------------------------
# Model 5: TrayBackendAgentUI.tla
# ---------------------------------------------------------------------------


def test_tray_app_superseded_stop_and_exit_do_not_clobber_restarted_backend() -> None:
    """TLC V5.1: stale stopped/backend_exited during restart must not clobber starting/recording."""

    class _FakeOverlay:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def set_state(self, state: str, detail: str = "") -> None:
            self.calls.append((state, detail))

    app = TrayApp.__new__(TrayApp)
    app.state = UiState(backend_running=True, status="starting", detail="Starting backend...")
    app.overlay = _FakeOverlay()
    app._backend_alive = lambda: True
    app._update_tray_menu = lambda: None
    app._log_runtime = lambda msg: None
    app._schedule_off_cue_from_overlay = lambda s, d: None
    app._schedule_backend_restart = lambda reason: (_ for _ in ()).throw(AssertionError("should not restart"))
    app.agent_overlay = None

    app._handle_event({"event": "stopped"})
    app._handle_event({"event": "backend_exited", "code": -15, "intentional": True})

    assert app.state.status == "starting"
    assert app.state.detail == "Starting backend..."
    assert app.overlay.calls == []

    # Same guarantee during live recording.
    app.state.status = "recording"
    app.state.detail = "Recording..."
    app._handle_event({"event": "backend_exited", "code": -15, "intentional": True})
    assert app.state.status == "recording"
    assert app.overlay.calls == []


def test_agent_hub_observe_ignores_phase_events_without_active_capture(tmp_path: Path) -> None:
    """TLC V5.5: observe(recording_started/processing_started) with capture=None keeps phase idle."""
    import json
    import sys

    agents_path = tmp_path / "agents.json"
    agents_path.write_text(
        json.dumps(
            {
                "default_agent": "a1",
                "instances": [
                    {
                        "id": "a1",
                        "name": "Hermes",
                        "kind": "hermes",
                        "executable": sys.executable,
                        "workspace": str(tmp_path),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    hub = AgentHub(agents_path, tmp_path / "tasks.json")
    assert hub.capture is None
    assert hub.phase == "idle"

    hub.observe({"event": "recording_started"})
    hub.observe({"event": "processing_started"})
    hub.observe({"event": "realtime_asr_partial", "text": "stray"})

    assert hub.phase == "idle"
    assert hub.preview == ""

    cap = hub.begin_capture("agent_hotkey")
    hub.observe({"event": "recording_started"})
    assert hub.phase == "recording"
    hub.end_capture(cap)
    assert hub.phase == "idle"


def test_agent_response_overlay_dismissed_task_never_resurrects_and_drag_preserved() -> None:
    """TLC V5.2: Task B must not resurrect dismissed Task A or reset user-dragged position."""
    place_calls = {"n": 0}
    deiconify_calls = {"n": 0}

    class _FakeText:
        def yview(self) -> tuple[float, float]:
            return (0.0, 1.0)

        def configure(self, **kwargs: object) -> None:
            pass

        def delete(self, *args: object) -> None:
            pass

        def insert(self, *args: object) -> None:
            pass

        def see(self, *args: object) -> None:
            pass

        def yview_moveto(self, pos: float) -> None:
            pass

    class _FakeWindow:
        def __init__(self) -> None:
            self.visible = True
            self.geometries: list[str] = []

        def winfo_x(self) -> int:
            return 200

        def winfo_y(self) -> int:
            return 120

        def winfo_viewable(self) -> bool:
            return self.visible

        def geometry(self, val: str) -> None:
            self.geometries.append(val)

        def withdraw(self) -> None:
            self.visible = False

        def deiconify(self) -> None:
            deiconify_calls["n"] += 1
            self.visible = True

        def attributes(self, *args: object) -> None:
            pass

    card = AgentResponseOverlay.__new__(AgentResponseOverlay)
    card.root = SimpleNamespace(after=lambda ms, fn: "job", after_cancel=lambda j: None)
    card.window = _FakeWindow()
    card.heading = SimpleNamespace(configure=lambda **kw: None)
    card.body = _FakeText()
    card.task_id = ""
    card.current_status = ""
    card.dismissed_id = ""
    card._dismissed_ids = {}
    card._user_moved = False
    card.last_body = ""
    card.hide_job = None
    card._drag_origin = None
    card._resize_origin = None
    card._place = lambda: place_calls.__setitem__("n", place_calls["n"] + 1)
    card._place_with_compositor = lambda: None

    # Show Task A, user drags window, then dismisses Task A.
    card.show_task({"id": "task-A", "status": "running", "reply": "A1"}, "Hermes")
    assert place_calls["n"] == 1

    card._begin_drag(SimpleNamespace(x_root=10, y_root=10))
    card._drag(SimpleNamespace(x_root=50, y_root=40))
    card._end_interaction()
    assert card._user_moved is True

    card._dismiss()
    assert card.window.visible is False

    # Task B starts streaming -> must show WITHOUT resetting user-dragged position.
    card.show_task({"id": "task-B", "status": "running", "reply": "B1"}, "Claude")
    assert card.task_id == "task-B"
    assert card.window.visible is True
    assert place_calls["n"] == 1  # NOT re-placed!

    # Late chunk for dismissed Task A arrives -> must NOT resurrect or clobber Task B.
    card.show_task({"id": "task-A", "status": "running", "reply": "A2"}, "Hermes")
    assert card.task_id == "task-B"
    assert card.last_body == "B1"


def test_waveform_desired_tick_interval_stops_spinning_when_hidden() -> None:
    """TLC V5.3: hidden overlay in error/processing state must drop back to idle tick rate."""
    assert (
        desired_tick_interval_seconds(
            state="error",
            hide_deadline=None,
            active_tick_s=1.0 / 60.0,
            idle_tick_s=1.0 / 12.0,
            visible=False,
        )
        == 1.0 / 12.0
    )
    assert (
        desired_tick_interval_seconds(
            state="processing",
            hide_deadline=None,
            active_tick_s=1.0 / 60.0,
            idle_tick_s=1.0 / 12.0,
            visible=False,
        )
        == 1.0 / 12.0
    )
    assert (
        desired_tick_interval_seconds(
            state="error",
            hide_deadline=None,
            active_tick_s=1.0 / 60.0,
            idle_tick_s=1.0 / 12.0,
            visible=True,
        )
        == 1.0 / 60.0
    )


def test_speaker_wizard_surfaces_mic_error_and_discards_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TLC V5.4: mic errors are shown to the user and Cancel during recording discards audio."""
    import sys

    class _Widget:
        def __init__(self, text: str = "", label: str = "") -> None:
            self.text = text
            self.label = label
            self.visible = True
            self.sensitive = True
            self.destroyed = False
            self._handlers: dict[int, object] = {}
            self._next_hid = 1

        def set_text(self, value: str) -> None:
            self.text = value

        def set_label(self, value: str) -> None:
            self.label = value

        def set_visible(self, value: bool) -> None:
            self.visible = value

        def set_sensitive(self, value: bool) -> None:
            self.sensitive = value

        def set_markup(self, value: str) -> None:
            self.text = value

        def set_line_wrap(self, *args: object) -> None:
            pass

        def set_xalign(self, *args: object) -> None:
            pass

        def set_border_width(self, *args: object) -> None:
            pass

        def set_default_size(self, *args: object) -> None:
            pass

        def set_position(self, *args: object) -> None:
            pass

        def pack_start(self, *args: object) -> None:
            pass

        def pack_end(self, *args: object) -> None:
            pass

        def add(self, *args: object) -> None:
            pass

        def show(self) -> None:
            self.visible = True

        def hide(self) -> None:
            self.visible = False

        def show_all(self) -> None:
            self.visible = True

        def destroy(self) -> None:
            self.destroyed = True

        def get_content_area(self) -> _Widget:
            return self

        def get_buffer(self) -> _Widget:
            return self

        def connect(self, signal: str, callback: object) -> int:
            hid = self._next_hid
            self._next_hid += 1
            self._handlers[hid] = (signal, callback)
            return hid

        def disconnect(self, hid: int) -> None:
            self._handlers.pop(hid, None)

        def click(self) -> None:
            for sig, cb in list(self._handlers.values()):
                if sig == "clicked":
                    cb()  # type: ignore[operator]

        def __getattr__(self, name: str) -> object:
            return lambda *args, **kwargs: None

    created_labels: list[_Widget] = []
    created_buttons: list[_Widget] = []
    created_dialogs: list[_Widget] = []

    class _FakeGtk:
        Orientation = SimpleNamespace(VERTICAL=1, HORIZONTAL=0)
        WindowPosition = SimpleNamespace(CENTER=1)
        PolicyType = SimpleNamespace(NEVER=0, AUTOMATIC=1)
        WrapMode = SimpleNamespace(WORD_CHAR=3, WORD=2)

        @staticmethod
        def Dialog(**kwargs: object) -> _Widget:
            d = _Widget()
            created_dialogs.append(d)
            return d

        @staticmethod
        def Box(**kwargs: object) -> _Widget:
            return _Widget()

        @staticmethod
        def ScrolledWindow(**kwargs: object) -> _Widget:
            return _Widget()

        @staticmethod
        def TextView(**kwargs: object) -> _Widget:
            return _Widget()

        @staticmethod
        def Label(label: str = "") -> _Widget:
            lbl = _Widget(text=label)
            created_labels.append(lbl)
            return lbl

        @staticmethod
        def Frame(label: str = "") -> _Widget:
            return _Widget(label=label)

        @staticmethod
        def Button(label: str = "") -> _Widget:
            btn = _Widget(label=label)
            created_buttons.append(btn)
            return btn

    config_path = tmp_path / "hotkey.json"
    config_path.write_text("{}", encoding="utf-8")

    app = SimpleNamespace(
        _gtk=_FakeGtk,
        _glib=SimpleNamespace(idle_add=lambda fn: fn()),
        config_path=config_path,
        state=SimpleNamespace(status="idle"),
        backend=SimpleNamespace(restart=lambda: None),
        root=SimpleNamespace(after=lambda ms, fn: fn()),
        _invalidate_config_cache=lambda: None,
        _update_tray_menu=lambda: None,
    )

    # Inject a failing sounddevice module to verify mic error surfacing.
    class _FailingInputStream:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> object:
            raise OSError("No microphone device")

        def __exit__(self, *exc: object) -> None:
            pass

    monkeypatch.setitem(
        sys.modules,
        "recordian.native_settings",
        SimpleNamespace(apply_settings_style=lambda w: None, styled=lambda w, *a: w),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(InputStream=_FailingInputStream))

    open_speaker_enrollment_wizard(app)  # type: ignore[arg-type]
    # Buttons created in order: btn_record, btn_cancel, btn_next
    btn_record, btn_cancel, btn_next = created_buttons[0], created_buttons[1], created_buttons[2]
    # Move from welcome step (0) to sample 1 step (1).
    btn_next.click()

    # Start recording -> worker raises OSError -> stop recording must surface real mic error!
    btn_record.click()
    time.sleep(0.05)
    btn_record.click()

    assert any("No microphone device" in lbl.text for lbl in created_labels)

    # Now test Cancel while recording discards audio cleanly without touching destroyed labels.
    stream_entered = threading.Event()

    class _BlockingInputStream:
        def __init__(self, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _BlockingInputStream:
            stream_entered.set()
            return self

        def __exit__(self, *exc: object) -> None:
            pass

        def read(self, n: int) -> tuple[object, bool]:
            import numpy as np

            time.sleep(0.01)
            return np.zeros((n, 1), dtype=np.float32), False

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(InputStream=_BlockingInputStream))
    btn_record.click()
    assert stream_entered.wait(timeout=1.0) is True
    btn_cancel.click()
    assert created_dialogs[0].destroyed is True
