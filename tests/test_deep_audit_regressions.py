"""Deterministic L2 negative regression tests for end-to-end deep audit fixes.

Each test reproduces one confirmed root-cause defect across the Recordian
pipeline without real microphones, external networks, or timing luck:

1. HttpCloudProvider realtime auth propagation (/api/finish & /api/session)
   and streaming/JSON response resource & error handling.
2. QwenServiceASRProvider cancel-aware 429 retry, preview vs finish single-slot
   contention & thread-safe session isolation, malformed JSON guard, and
   bit-exact vectorized f32le_to_pcm16le conversion.
3. Recording controller cross-session wake auto-stop TOCTOU isolation,
   processing_thread ownership on cleanup, and non-poisoning busy cooldown.
4. OpenAIRealtimeSession cancel-vs-finish & sender-death deadlock recovery,
   plus bit-exact vectorized StreamingPCM16Resampler.
5. Hotword corrector accuracy: no 1-letter word deletion via cross-word fuzzy
   edits, multi-word ASCII hotwords inside English sentences, mixed-script
   case-insensitive explicit aliases, and safe apply_lexicon_replacements.
"""

from __future__ import annotations

import array
import json
import math
import queue
import struct
import threading
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Defect 1: HttpCloudProvider auth headers, stream close & malformed JSON
# ---------------------------------------------------------------------------


def test_http_cloud_realtime_finish_and_cancel_send_bearer_auth() -> None:
    pytest.importorskip("requests")
    from recordian.providers.http_cloud import HttpCloudProvider

    class _AuthCheckingSession:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str, dict[str, object]]] = []
            self.closed = 0

        def post(self, url: str, **kwargs):
            self.calls.append(("POST", url, kwargs))
            headers = kwargs.get("headers") or {}
            assert headers.get("Authorization") == "Bearer secret-lan-token", (
                f"missing/wrong Authorization on POST {url}: {headers!r}"
            )
            resp = SimpleNamespace(status_code=200, raise_for_status=lambda: None)
            if url.endswith("/api/start"):
                resp.json = lambda: {"session_id": "sid-1"}
            elif url.endswith("/api/chunk"):
                resp.json = lambda: {"text": "你好"}
            elif url.endswith("/api/finish"):
                resp.json = lambda: {"text": "你好世界", "model": "qwen3-asr-1.7b"}
            else:
                raise AssertionError(url)
            return resp

        def delete(self, url: str, **kwargs):
            self.calls.append(("DELETE", url, kwargs))
            headers = kwargs.get("headers") or {}
            assert headers.get("Authorization") == "Bearer secret-lan-token", (
                f"missing/wrong Authorization on DELETE {url}: {headers!r}"
            )
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"ok": True})

        def close(self) -> None:
            self.closed += 1

    provider = HttpCloudProvider(
        "http://127.0.0.1:8000/v1/audio/transcriptions",
        api_key="secret-lan-token",
        model_name="qwen3-asr-1.7b",
        realtime_endpoint="http://127.0.0.1:40002",
    )

    fake_finish_session = _AuthCheckingSession()
    with (
        patch(
            "requests.get",
            return_value=SimpleNamespace(
                status_code=200,
                raise_for_status=lambda: None,
                json=lambda: {"data": [{"id": "qwen3-asr-1.7b"}]},
            ),
        ),
        patch("requests.Session", return_value=fake_finish_session),
    ):
        session = provider.start_realtime_session(hotwords=[])
        session.push_audio(b"\x00\x00\x00\x00")
        result = session.finish()
        assert result.text == "你好世界"

    fake_cancel_session = _AuthCheckingSession()
    with patch("requests.Session", return_value=fake_cancel_session):
        session2 = provider.start_realtime_session(hotwords=[])
        session2.cancel()
        assert any(method == "DELETE" and url.endswith("/api/session") for method, url, _ in fake_cancel_session.calls)


def test_http_cloud_transcribe_stream_closes_response_and_normalizes_bad_json(tmp_path: Path) -> None:
    pytest.importorskip("requests")
    from recordian.audio import write_wav_mono_f32
    from recordian.providers.http_cloud import HttpCloudProvider

    wav_path = tmp_path / "clip.wav"
    write_wav_mono_f32(wav_path, [0.0] * 1600, sample_rate=16000)
    provider = HttpCloudProvider(
        "http://127.0.0.1:8000/v1/audio/transcriptions",
        model_name="Qwen3-ASR-0.6B",
        language="zh",
    )

    class _TrackCloseStreamResponse:
        status_code = 200

        def __init__(self, lines: list[bytes]) -> None:
            self._lines = lines
            self.closed = False

        def raise_for_status(self) -> None:
            return None

        def iter_lines(self, decode_unicode: bool = False):
            yield from self._lines

        def close(self) -> None:
            self.closed = True

    # Case 1: malformed JSON SSE chunk -> raises RuntimeError AND closes response
    bad_stream = _TrackCloseStreamResponse([b"data: {not-valid-json"])
    with (
        patch(
            "requests.get",
            return_value=SimpleNamespace(
                status_code=200, raise_for_status=lambda: None, json=lambda: {"data": [{"id": "Qwen3-ASR-0.6B"}]}
            ),
        ),
        patch("requests.post", return_value=bad_stream),
    ):
        with pytest.raises(RuntimeError, match="流式 ASR 响应"):
            list(provider.transcribe_file_stream(wav_path, hotwords=[]))
    assert bad_stream.closed is True

    # Case 2: early generator close -> response still closed
    early_stream = _TrackCloseStreamResponse(
        [
            b'data: {"choices":[{"delta":{"content":"<asr_text>hello"}}]}',
            b'data: {"choices":[{"delta":{"content":" world</asr_text>"},"finish_reason":"stop"}]}',
            b"data: [DONE]",
        ]
    )
    with patch("requests.post", return_value=early_stream):
        gen = provider.transcribe_file_stream(wav_path, hotwords=[])
        assert next(gen) == "hello"
        gen.close()
    assert early_stream.closed is True

    # Case 3: transcribe_file with non-JSON 200 body -> normalized RuntimeError (not JSONDecodeError)
    class _Html200Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self):
            raise json.JSONDecodeError("Expecting value", "<html>ok</html>", 0)

    with patch("requests.post", return_value=_Html200Response()):
        with pytest.raises(RuntimeError, match="JSON"):
            provider.transcribe_file(wav_path, hotwords=[])


# ---------------------------------------------------------------------------
# Defect 2: QwenServiceASRProvider cancel-aware 429, preview contention, JSON guard
# ---------------------------------------------------------------------------


def test_qwen_service_finish_aborts_immediately_on_cancel_during_429_retry() -> None:
    from recordian.providers.qwen_service_asr import QwenServiceASRProvider

    first_429_seen = threading.Event()

    class _BusySession:
        def __init__(self) -> None:
            self.calls = 0

        def post(self, url: str, *, json: dict, headers: dict, timeout: float):
            self.calls += 1
            first_429_seen.set()
            return SimpleNamespace(status_code=429, json=lambda: {"error": "model busy"})

    session = _BusySession()
    cancel_ev = threading.Event()
    provider = QwenServiceASRProvider(
        endpoint="http://127.0.0.1:8323",
        token_file="",
        timeout_s=3.0,
        preview_interval_s=999.0,  # disable preview for this test
        http_session=session,
    )
    rt = provider.start_realtime_session(hotwords=[], cancel_event=cancel_ev)
    rt.push_audio(b"\x00\x00\x00\x00" * 1600)

    def _cancel_after_first_429() -> None:
        assert first_429_seen.wait(timeout=2.0)
        rt.cancel()

    canceller = threading.Thread(target=_cancel_after_first_429, daemon=True)
    canceller.start()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="cancelled"):
        rt.finish()
    elapsed = time.monotonic() - t0
    canceller.join(timeout=2.0)

    # Must abort promptly instead of looping 429 retries for the full timeout_s.
    assert elapsed < 0.8, f"finish() ignored cancel during 429 retry (took {elapsed:.2f}s)"


def test_qwen_service_preview_stops_429_retries_once_finish_starts() -> None:
    from recordian.providers.qwen_service_asr import QwenServiceASRProvider

    preview_hit_429 = threading.Event()
    lock = threading.Lock()
    preview_posts_after_finish = 0
    finish_started = threading.Event()

    class _ContentionSession:
        def post(self, url: str, *, json: dict, headers: dict, timeout: float):
            nonlocal preview_posts_after_finish
            is_preview = threading.current_thread().name == "qwen-service-preview"
            if is_preview:
                if finish_started.is_set():
                    with lock:
                        preview_posts_after_finish += 1
                preview_hit_429.set()
                return SimpleNamespace(status_code=429, json=lambda: {"error": "model busy"})
            finish_started.set()
            # Give a broken preview loop enough time to fire extra 429 retries if it didn't abort.
            time.sleep(0.35)
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"text": "最终结果", "detected_language": "Chinese", "model": "m", "decode_elapsed_s": 0.1},
            )

    provider = QwenServiceASRProvider(
        endpoint="http://127.0.0.1:8323",
        token_file="",
        timeout_s=10.0,
        preview_interval_s=0.0,
        preview_min_new_s=0.05,
        preview_timeout_s=10.0,
        http_session=_ContentionSession(),
    )
    rt = provider.start_realtime_session(hotwords=[])
    rt.push_audio(b"\x00\x00\x00\x00" * 3200)
    assert preview_hit_429.wait(timeout=2.0), "preview thread did not start"

    result = rt.finish()
    assert result.text == "最终结果"
    if rt._preview_thread is not None:
        rt._preview_thread.join(timeout=1.0)
        assert not rt._preview_thread.is_alive(), "preview thread still retrying after finish()"
    assert preview_posts_after_finish == 0, (
        f"preview thread kept hammering single-slot server ({preview_posts_after_finish} times) after finish()"
    )


def test_qwen_service_malformed_json_200_raises_runtime_error(tmp_path: Path) -> None:
    import wave

    from recordian.providers.qwen_service_asr import QwenServiceASRProvider

    wav_path = tmp_path / "clip.wav"
    with wave.open(str(wav_path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\x00\x00" * 1600)

    class _BadJsonSession:
        def post(self, url: str, *, json: dict, headers: dict, timeout: float):
            def _bad_json():
                raise ValueError("not json")

            return SimpleNamespace(status_code=200, json=_bad_json)

    provider = QwenServiceASRProvider(
        endpoint="http://127.0.0.1:8323",
        token_file="",
        http_session=_BadJsonSession(),
    )
    with pytest.raises(RuntimeError, match="malformed"):
        provider.transcribe_file(wav_path, hotwords=[])


# ---------------------------------------------------------------------------
# Defect 3: Recording controller TOCTOU wake stop, thread clobber, busy cooldown
# ---------------------------------------------------------------------------


def _make_minimal_ptt_args(tmp_path: Path, *, cooldown_ms: int = 0) -> Namespace:
    return Namespace(
        cooldown_ms=cooldown_ms,
        record_backend="ffmpeg-pulse",
        commit_backend="none",
        asr_provider="http-cloud",
        asr_endpoint="http://127.0.0.1:8000/v1/audio/transcriptions",
        asr_api_key="",
        asr_timeout_s=5.0,
        asr_realtime_endpoint="",
        asr_context="",
        asr_context_preset="",
        model="Qwen/Qwen3-ASR-0.6B",
        qwen_model="",
        qwen_language="Chinese",
        qwen_max_new_tokens=1024,
        sample_rate=16000,
        channels=1,
        input_device="default",
        record_format="wav",
        enable_auto_lexicon=False,
        enable_text_refine=False,
        enable_streaming_commit=False,
        enable_hotword_correction=False,
        enable_semif_correction=False,
        auto_hard_enter=False,
        warmup=False,
        debug_diagnostics=False,
        hotword=[],
        hotword_replacement=[],
        config_path=str(tmp_path / "hotkey.json"),
        remote_paste_url="",
        remote_paste_mode="local",
        remote_paste_token="",
        remote_paste_timeout_s=5.0,
        capture_refine_samples=False,
        capture_eval_samples=False,
    )


def test_stale_wake_monitor_auto_stop_cannot_kill_newer_recording_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from recordian import recording_controller as rc

    captured_stop_fns: list = []
    started_handles: list = []
    stopped_handles: list = []

    class _FakeProvider:
        provider_name = "fake"
        capabilities = SimpleNamespace(
            supports_hotwords=False,
            supports_context=False,
            supports_language_hint=False,
            supports_file_streaming=False,
            supports_realtime=False,
        )

        def transcribe_file(self, wav_path: Path, *, hotwords: list[str]):
            return SimpleNamespace(text="ok", detected_language="zh")

    class _FakeCommitter:
        backend_name = "none"

        def commit(self, text: str):
            return SimpleNamespace(backend="none", committed=True, detail="ok")

    def _fake_start_record(**kwargs):
        handle = SimpleNamespace(id=len(started_handles) + 1)
        started_handles.append(handle)
        return handle

    def _fake_stop_record(handle, *, recorder_backend: str, timeout_s: float = 2.0):
        stopped_handles.append(handle)

    def _fake_wake_monitor(ctx):
        captured_stop_fns.append(ctx.stop_recording)
        return threading.Thread(target=lambda: None, daemon=True)

    monkeypatch.setattr(rc, "ensure_ffmpeg_available", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(rc, "choose_record_backend", lambda req, ff: "ffmpeg-pulse")
    monkeypatch.setattr(rc, "resolve_committer", lambda backend: _FakeCommitter())
    monkeypatch.setattr(rc, "create_provider", lambda args: _FakeProvider())
    monkeypatch.setattr(rc, "get_focused_window_id", lambda: None)
    monkeypatch.setattr(rc, "begin_output_mute", lambda: None)
    monkeypatch.setattr(rc, "start_record_process", _fake_start_record)
    monkeypatch.setattr(rc, "stop_record_process", _fake_stop_record)
    monkeypatch.setattr(rc, "start_wake_session_monitor", _fake_wake_monitor)

    results_done = threading.Event()
    results: list[dict[str, object]] = []

    def _on_result(payload: dict[str, object]) -> None:
        results.append(payload)
        results_done.set()

    start_rec, stop_rec, exit_daemon, _ = rc.build_ptt_hotkey_handlers(
        args=_make_minimal_ptt_args(tmp_path),
        on_result=_on_result,
        on_error=lambda p: None,
        on_busy=lambda p: None,
        on_state=lambda p: None,
    )

    # Session 1 starts (voice_wake) and captures its monitor's stop_recording callback.
    assert start_rec("voice_wake") is True
    assert len(captured_stop_fns) == 1
    stale_session1_stop = captured_stop_fns[0]

    # Session 1 stops manually and finishes postprocessing.
    assert stop_rec() is True
    assert results_done.wait(timeout=3.0)
    # Wait briefly for Session 1's lock release.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if start_rec("hotkey"):
            break
        time.sleep(0.01)
    assert len(started_handles) == 2, "Session 2 failed to start"
    session2_handle = started_handles[1]

    # Now Session 1's delayed wake auto-stop callback fires!
    # It MUST NOT stop Session 2's active recording!
    assert stale_session1_stop() is False
    assert session2_handle not in stopped_handles, "Stale Session 1 wake auto-stop killed Session 2!"

    # Clean up Session 2.
    exit_daemon()
    assert session2_handle in stopped_handles


def test_session1_deferred_result_cleanup_does_not_clobber_session2_processing_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from recordian import recording_controller as rc

    session1_in_on_result = threading.Event()
    release_session1_on_result = threading.Event()
    session2_transcribe_started = threading.Event()
    release_session2_transcribe = threading.Event()
    transcribe_count = 0

    class _FakeProvider:
        provider_name = "fake"
        capabilities = SimpleNamespace(
            supports_hotwords=False,
            supports_context=False,
            supports_language_hint=False,
            supports_file_streaming=False,
            supports_realtime=False,
        )

        def transcribe_file(self, wav_path: Path, *, hotwords: list[str]):
            nonlocal transcribe_count
            transcribe_count += 1
            if transcribe_count == 2:
                session2_transcribe_started.set()
                assert release_session2_transcribe.wait(timeout=5.0)
            return SimpleNamespace(text=f"turn-{transcribe_count}", detected_language="zh")

    class _FakeCommitter:
        backend_name = "none"

        def commit(self, text: str):
            return SimpleNamespace(backend="none", committed=True, detail="ok")

    monkeypatch.setattr(rc, "ensure_ffmpeg_available", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(rc, "choose_record_backend", lambda req, ff: "ffmpeg-pulse")
    monkeypatch.setattr(rc, "resolve_committer", lambda backend: _FakeCommitter())
    monkeypatch.setattr(rc, "create_provider", lambda args: _FakeProvider())
    monkeypatch.setattr(rc, "get_focused_window_id", lambda: None)
    monkeypatch.setattr(rc, "begin_output_mute", lambda: None)
    monkeypatch.setattr(rc, "start_record_process", lambda **kw: SimpleNamespace(id=object()))
    monkeypatch.setattr(rc, "stop_record_process", lambda h, **kw: None)
    monkeypatch.setattr(rc, "start_wake_session_monitor", lambda ctx: threading.Thread(target=lambda: None))

    seen_texts: list[str] = []

    def _on_result(payload: dict[str, object]) -> None:
        text = str(payload["result"]["text"])  # type: ignore[index]
        seen_texts.append(text)
        if text == "turn-1":
            session1_in_on_result.set()
            assert release_session1_on_result.wait(timeout=5.0)

    start_rec, stop_rec, exit_daemon, _ = rc.build_ptt_hotkey_handlers(
        args=_make_minimal_ptt_args(tmp_path),
        on_result=_on_result,
        on_error=lambda p: None,
        on_busy=lambda p: None,
        on_state=lambda p: None,
    )

    # Run Session 1 until it releases lock and pauses inside on_result.
    assert start_rec("hotkey") is True
    assert stop_rec() is True
    assert session1_in_on_result.wait(timeout=3.0)

    # Start & stop Session 2 while Session 1 is still inside on_result.
    assert start_rec("hotkey") is True
    assert stop_rec() is True
    assert session2_transcribe_started.wait(timeout=3.0)

    # Let Session 1 finish its on_result + finally block.
    release_session1_on_result.set()
    time.sleep(0.05)

    # Now call exit_daemon() in a thread; it MUST wait for Session 2's processing_thread!
    exit_finished = threading.Event()

    def _do_exit() -> None:
        exit_daemon()
        exit_finished.set()

    exit_thread = threading.Thread(target=_do_exit, daemon=True)
    exit_thread.start()

    # While Session 2 is still transcribing, exit_daemon must NOT have returned early.
    assert not exit_finished.wait(timeout=0.15), "Session 1 clobbered Session 2's processing_thread!"

    release_session2_transcribe.set()
    assert exit_finished.wait(timeout=3.0)
    assert "turn-2" in seen_texts


def test_busy_rejection_does_not_poison_cooldown_for_next_press(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from recordian import recording_controller as rc

    transcribe_entered = threading.Event()
    allow_transcribe_done = threading.Event()

    class _FakeProvider:
        provider_name = "fake"
        capabilities = SimpleNamespace(
            supports_hotwords=False,
            supports_context=False,
            supports_language_hint=False,
            supports_file_streaming=False,
            supports_realtime=False,
        )

        def transcribe_file(self, wav_path: Path, *, hotwords: list[str]):
            transcribe_entered.set()
            assert allow_transcribe_done.wait(timeout=5.0)
            return SimpleNamespace(text="ok", detected_language="zh")

    class _FakeCommitter:
        backend_name = "none"

        def commit(self, text: str):
            return SimpleNamespace(backend="none", committed=True, detail="ok")

    monkeypatch.setattr(rc, "ensure_ffmpeg_available", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(rc, "choose_record_backend", lambda req, ff: "ffmpeg-pulse")
    monkeypatch.setattr(rc, "resolve_committer", lambda backend: _FakeCommitter())
    monkeypatch.setattr(rc, "create_provider", lambda args: _FakeProvider())
    monkeypatch.setattr(rc, "get_focused_window_id", lambda: None)
    monkeypatch.setattr(rc, "begin_output_mute", lambda: None)
    monkeypatch.setattr(rc, "start_record_process", lambda **kw: SimpleNamespace(id=object()))
    monkeypatch.setattr(rc, "stop_record_process", lambda h, **kw: None)
    monkeypatch.setattr(rc, "start_wake_session_monitor", lambda ctx: threading.Thread(target=lambda: None))

    busy_events: list[dict[str, object]] = []
    result_done = threading.Event()

    start_rec, stop_rec, exit_daemon, _ = rc.build_ptt_hotkey_handlers(
        args=_make_minimal_ptt_args(tmp_path, cooldown_ms=500),
        on_result=lambda p: result_done.set(),
        on_error=lambda p: None,
        on_busy=busy_events.append,
        on_state=lambda p: None,
    )

    assert start_rec("hotkey") is True
    assert stop_rec() is True
    assert transcribe_entered.wait(timeout=3.0)

    # Wait past the initial cooldown while Session 1 is still processing.
    time.sleep(0.55)
    # Press hotkey while still busy -> rejected as busy.
    assert start_rec("hotkey") is False
    assert len(busy_events) == 1

    # Session 1 now completes immediately.
    allow_transcribe_done.set()
    assert result_done.wait(timeout=3.0)

    # The busy rejection must NOT have reset last_trigger, so a legitimate press now succeeds immediately.
    started_second = False
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        if start_rec("hotkey"):
            started_second = True
            break
        time.sleep(0.01)
    assert started_second is True, "Busy rejection poisoned cooldown_s and blocked the next valid press"
    exit_daemon()


# ---------------------------------------------------------------------------
# Defect 4: OpenAIRealtimeSession cancel-vs-finish & sender-death deadlock
# ---------------------------------------------------------------------------


def test_openai_realtime_cancel_during_finish_raises_cancelled_not_protocol_error() -> None:
    from recordian.providers.openai_realtime_asr import OpenAIRealtimeASRProvider

    commit_sent = threading.Event()

    class _HangingCommitWs:
        def __init__(self) -> None:
            self.incoming: queue.Queue[str] = queue.Queue()
            self.incoming.put(json.dumps({"type": "session.created", "session": {"type": "transcription"}}))
            self.closed = False

        def settimeout(self, value: float) -> None:
            pass

        def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg.get("type") == "session.update":
                self.incoming.put(json.dumps({"type": "session.updated", "session": {}}))
            elif msg.get("type") == "input_audio_buffer.commit":
                commit_sent.set()

        def recv(self) -> str:
            return self.incoming.get(timeout=5.0)

        def close(self) -> None:
            self.closed = True
            self.incoming.put("")

    ws = _HangingCommitWs()
    ws_mod = SimpleNamespace(create_connection=lambda url, **kw: ws)
    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://127.0.0.1:42100/v1/realtime",
        timeout_s=3.0,
        ws_module=ws_mod,
    )
    sess = provider.start_realtime_session(hotwords=[])
    sess.push_audio(struct.pack("<1600f", *([0.1] * 1600)))

    def _cancel_after_commit() -> None:
        assert commit_sent.wait(timeout=2.0)
        sess.cancel()

    t = threading.Thread(target=_cancel_after_commit, daemon=True)
    t.start()
    with pytest.raises(RuntimeError, match="cancelled"):
        sess.finish()
    t.join(timeout=2.0)


def test_openai_realtime_finish_unblocks_immediately_when_cancelled_with_full_queue() -> None:
    from recordian.providers.openai_realtime_asr import OpenAIRealtimeASRProvider

    send_blocked = threading.Event()
    release_send = threading.Event()

    class _BlockedSocketWs:
        def __init__(self) -> None:
            self.incoming: queue.Queue[str] = queue.Queue()
            self.incoming.put(json.dumps({"type": "session.created", "session": {"type": "transcription"}}))
            self.closed = False

        def settimeout(self, value: float) -> None:
            pass

        def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg.get("type") == "session.update":
                self.incoming.put(json.dumps({"type": "session.updated", "session": {}}))
            elif msg.get("type") == "input_audio_buffer.append":
                send_blocked.set()
                # Simulate a half-open TCP socket whose send() stalls even after close() without shutdown.
                release_send.wait(timeout=5.0)

        def recv(self) -> str:
            return self.incoming.get(timeout=0.2)

        def close(self) -> None:
            self.closed = True
            self.incoming.put("")

    ws = _BlockedSocketWs()
    ws_mod = SimpleNamespace(create_connection=lambda url, **kw: ws)
    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://127.0.0.1:42100/v1/realtime",
        timeout_s=3.0,
        ws_module=ws_mod,
    )
    sess = provider.start_realtime_session(hotwords=[])
    frame = b"\x01\x00" * 160
    # Push first frame so sender blocks inside ws.send(), then completely fill _send_queue.
    sess.push_pcm16(frame)
    assert send_blocked.wait(timeout=2.0)
    for _ in range(70):
        sess.push_pcm16(frame)

    def _cancel_while_finish_enqueues() -> None:
        time.sleep(0.05)
        sess.cancel()

    t = threading.Thread(target=_cancel_while_finish_enqueues, daemon=True)
    t.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            sess.finish()
    finally:
        release_send.set()
        t.join(timeout=2.0)
    elapsed = time.monotonic() - t0

    # Must abort immediately on cancel instead of hanging timeout_s on queue.Full!
    assert elapsed < 0.8, f"finish() hung on full send queue after cancel() ({elapsed:.2f}s)"


# ---------------------------------------------------------------------------
# Defect 5: Hotword corrector accuracy (FP 1-letter deletion, FN multiword, mixed-script)
# ---------------------------------------------------------------------------


def test_hotword_fuzzy_does_not_delete_standalone_one_letter_english_words() -> None:
    from recordian.hotword_corrector import correct_hotwords

    for text, hw, expected in [
        ("a claude", "Claude", "a Claude"),
        ("a docker", "Docker", "a Docker"),
        ("a python", "Python", "a Python"),
        ("I design", "Design", "I Design"),
        ("这是 a claude 测试", "Claude", "这是 a Claude 测试"),
        ("用 a github 仓库", "GitHub", "用 a GitHub 仓库"),
    ]:
        corrected, _changes = correct_hotwords(text, [hw], max_ascii_edits=1)
        assert corrected == expected, f"Fuzzy edit corrupted standalone word: {text!r} -> {corrected!r}"


def test_multiword_ascii_hotwords_match_inside_english_sentences() -> None:
    from recordian.hotword_corrector import correct_hotwords

    corrected, changes = correct_hotwords(
        "please open claude code and try vibe coding with qwen asr today",
        ["Claude Code", "Vibe Coding", "Qwen ASR"],
        max_ascii_edits=0,
    )
    assert corrected == "please open Claude Code and try Vibe Coding with Qwen ASR today"
    assert ("claude code", "Claude Code") in changes
    assert ("vibe coding", "Vibe Coding") in changes
    assert ("qwen asr", "Qwen ASR") in changes

    # Protected spans (backticks, URLs, negation) inside English sentences must still stay protected.
    protected_text = "do not touch `claude code` or https://example.com/claude-code, use claude code"
    corrected2, _ = correct_hotwords(protected_text, ["Claude Code"], max_ascii_edits=0)
    assert "`claude code`" in corrected2
    assert "https://example.com/claude-code" in corrected2
    assert corrected2.endswith("use Claude Code")


def test_mixed_script_explicit_replacement_is_ascii_case_insensitive() -> None:
    from recordian.hotword_corrector import correct_hotwords

    corrected, changes = correct_hotwords(
        "打开 Claw的C 和 QWEN的ASR 试试",
        ["Claude Code", "Qwen ASR"],
        replacements=[("claw的c", "Claude Code"), ("qwen的asr", "Qwen ASR")],
    )
    assert corrected == "打开 Claude Code 和 Qwen ASR 试试"
    assert ("Claw的C", "Claude Code") in changes
    assert ("QWEN的ASR", "Qwen ASR") in changes


def test_apply_lexicon_replacements_respects_underscore_and_backslash_in_dst() -> None:
    from recordian.hotword_corrector import apply_lexicon_replacements

    # Must not match inside snake_case identifiers.
    out1, ch1 = apply_lexicon_replacements("my_cat_var and cat", [("cat", "dog")])
    assert out1 == "my_cat_var and dog"
    assert ch1 == [("cat", "dog")]

    # Backslash sequences in replacement dst must be literal, never regex backreferences.
    out2, ch2 = apply_lexicon_replacements("open pathvar now", [("pathvar", r"C:\1\test")])
    assert out2 == r"open C:\1\test now"
    assert ch2 == [("pathvar", r"C:\1\test")]


def test_multiword_match_is_not_clobbered_by_single_word_hotword() -> None:
    from recordian.hotword_corrector import correct_hotwords

    corrected, _changes = correct_hotwords("try VIBE CODING now", ["vibe coding", "Vibe"], max_ascii_edits=0)
    assert corrected == "try vibe coding now"


def test_vectorized_audio_converters_match_stdlib_bit_for_bit(monkeypatch: pytest.MonkeyPatch) -> None:
    import recordian.providers.openai_realtime_asr as oai_mod
    from recordian.providers.qwen_service_asr import _f32le_to_pcm16le_stdlib, f32le_to_pcm16le

    edge_floats = [0.0, -0.0, 0.5, -0.5, 1.0, -1.0, 1.5, -1.5, float("nan"), float("inf"), float("-inf")]
    wave_floats = [math.sin(2.0 * math.pi * 440.0 * i / 16000.0) * 0.85 for i in range(400)]
    raw_f32 = struct.pack(f"<{len(edge_floats) + len(wave_floats)}f", *(edge_floats + wave_floats))

    # Qwen service f32le_to_pcm16le: numpy fast path == stdlib path bit-for-bit.
    assert f32le_to_pcm16le(raw_f32) == _f32le_to_pcm16le_stdlib(raw_f32)

    # OpenAI realtime resampler: numpy fast path == stdlib path bit-for-bit (mono + stereo).
    for src_rate, channels in ((16000, 1), (48000, 2), (24000, 2)):
        raw = array.array("f", wave_floats).tobytes()
        r_np = oai_mod.StreamingPCM16Resampler(src_rate, 24000, channels=channels)
        out_np = r_np.push_f32le(raw[:137]) + r_np.push_f32le(raw[137:]) + r_np.flush()

        monkeypatch.setattr(oai_mod, "_np", None)
        r_py = oai_mod.StreamingPCM16Resampler(src_rate, 24000, channels=channels)
        out_py = r_py.push_f32le(raw[:137]) + r_py.push_f32le(raw[137:]) + r_py.flush()
        monkeypatch.undo()

        assert out_np == out_py, f"resampler parity mismatch for rate={src_rate} ch={channels}"
