import argparse
import json
from pathlib import Path
from types import SimpleNamespace

from recordian.postprocess_pipeline import PostprocessPipelineContext, run_postprocess_pipeline
from recordian.providers import ASRProviderCapabilities


def _base_context(
    tmp_path: Path,
) -> tuple[Path, list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    audio_path = tmp_path / "input.wav"
    audio_path.write_bytes(b"wav")
    state_events: list[dict[str, object]] = []
    result_events: list[dict[str, object]] = []
    error_events: list[dict[str, object]] = []
    return audio_path, state_events, result_events, error_events


def test_run_postprocess_pipeline_short_circuits_owner_rejection(tmp_path: Path) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _FailProvider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            raise AssertionError("owner gate reject should bypass ASR")

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=321.0,
        owner_filter_enabled=True,
        owner_seen=False,
        owner_last_score=0.42,
        state={},
        provider=_FailProvider(),
        refiner=None,
        committer=SimpleNamespace(backend_name="stdout"),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: text.strip(),
        resolve_hotwords=lambda: ["Recordian"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert result_events
    payload = result_events[0]["result"]
    assert payload["text"] == ""
    assert payload["commit"]["detail"] == "owner_gate_rejected_no_owner_speech"
    assert "voice_owner_gate_rejected" in str(state_events[0]["message"])


def test_run_postprocess_pipeline_runs_asr_refine_commit_and_lexicon(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        provider_name = "mock-asr"
        capabilities = ASRProviderCapabilities(supports_hotwords=True, supports_context=True)

        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            assert hotwords == ["Recordian", "Docker"]
            return SimpleNamespace(text="嗯DockerDocker", detected_language="en")

    class _Refiner:
        prompt_template = "请整理文本：{text}"

        def refine(self, text: str) -> str:
            assert text == "嗯Docker"
            return "整理后的 Docker"

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    class _AutoLexicon:
        def __init__(self) -> None:
            self.learned: list[str] = []
            self.sources: list[str | None] = []

        def observe_accepted(self, text: str, source: str | None = None) -> list[str]:
            self.learned.append(text)
            self.sources.append(source)
            return ["Docker"]

    auto_lexicon = _AutoLexicon()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=True,
            enable_streaming_refine=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=456.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 77},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=_Committer(),
        auto_lexicon=auto_lexicon,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: "嗯Docker" if text == "嗯DockerDocker" else str(text).strip(),
        resolve_hotwords=lambda: ["Recordian", "Docker"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert result_events
    payload = result_events[0]["result"]
    assert payload["text"] == "整理后的 Docker"
    assert payload["detected_language"] == "en"
    assert payload["asr_provider"] == "mock-asr"
    assert payload["asr_path"] == "oneshot"
    assert payload["asr_capabilities"] == "hotwords,context"
    assert payload["commit"]["committed"] is True
    assert payload["commit"]["detail"] == "committed:整理后的 Docker"
    assert auto_lexicon.learned == ["整理后的 Docker"]
    # Provenance contract: the refiner changed the text, so the observation
    # is labeled "refined" — never a source-less legacy accept.
    assert auto_lexicon.sources == ["refined"]
    assert context.committer.target_window_id == 77
    assert any(event.get("event") == "log" and "ASR 原始输出" in str(event.get("message")) for event in state_events)
    assert any(
        event.get("event") == "log"
        and "diag finalize" in str(event.get("message"))
        and "asr_provider=mock-asr" in str(event.get("message"))
        and "detected_language=en" in str(event.get("message"))
        for event in state_events
    )


def test_run_postprocess_pipeline_captures_refine_samples_jsonl(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)
    capture_path = tmp_path / "refine-samples.jsonl"

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="嗯，原始 识别 文本")

    class _Refiner:
        prompt_template = "请整理文本：{text}"
        model_name = "mock-refiner"

        def refine(self, text: str) -> str:
            assert text == "嗯，原始 识别 文本"
            return "整理后的文本"

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=True,
            enable_streaming_refine=False,
            capture_refine_samples=True,
            capture_refine_samples_path=str(capture_path),
            refine_preset="default",
            refine_provider="local",
            enable_streaming_commit=False,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=222.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert capture_path.exists()
    lines = capture_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["raw_asr_text"] == "嗯，原始 识别 文本"
    assert payload["final_text"] == "整理后的文本"
    assert payload["refine_applied"] is True
    assert payload["refine_changed"] is True
    assert payload["refine_model"] == "mock-refiner"
    assert payload["refine_enabled"] is False
    assert payload["refiner_ready"] is True
    assert any("diag refine_sample_captured=" in str(event.get("message", "")) for event in state_events)


def test_run_postprocess_pipeline_logs_when_refine_enabled_without_refiner(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)
    capture_path = tmp_path / "refine-samples.jsonl"

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="嗯 测试 测试")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_text_refine=True,
            enable_streaming_refine=False,
            capture_refine_samples=True,
            capture_refine_samples_path=str(capture_path),
            refine_preset="intent",
            refine_provider="cloud",
            enable_streaming_commit=False,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=222.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert any("text_refine_enabled_but_unavailable" in str(event.get("message", "")) for event in state_events)
    payload = json.loads(capture_path.read_text(encoding="utf-8").strip())
    assert payload["refine_applied"] is False
    assert payload["refine_enabled"] is True
    assert payload["refiner_ready"] is False


def test_run_postprocess_pipeline_corrects_prefetched_text_before_oneshot_commit(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            raise AssertionError("prefetched ASR text should skip re-transcription")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=False,
            enable_remote_paste=False,
            enable_hotword_correction=True,
            asr_context="CodeX -> Codex",
            hotword=["Codex"],
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=456.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 77},
        provider=_Provider(),
        refiner=None,
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: ["Codex"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
        prefetched_asr_text="回去开 CodeX",
        prefetched_detected_language="zh",
        prefetched_transcribe_latency_ms=123.0,
        prefetched_commit_info=None,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert committer.calls == ["回去开 Codex"]
    payload = result_events[0]["result"]
    assert payload["text"] == "回去开 Codex"
    assert payload["asr_path"] == "prefetched"
    assert any("hotword_corrected" in str(event.get("message", "")) for event in state_events)


def test_run_postprocess_pipeline_reuses_prefetched_asr_text_and_commit(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            raise AssertionError("prefetched ASR text should skip re-transcription")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            raise AssertionError("prefetched realtime commit should skip local recommit")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=456.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 77},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
        prefetched_asr_text="实时识别成功",
        prefetched_detected_language="zh",
        prefetched_transcribe_latency_ms=123.0,
        prefetched_commit_info={"backend": "xdotool", "committed": True, "detail": "realtime_chunks:3"},
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["text"] == "实时识别成功"
    assert payload["detected_language"] == "zh"
    assert payload["asr_path"] == "prefetched"
    assert payload["transcribe_latency_ms"] == 123.0
    assert payload["commit"]["detail"] == "realtime_chunks:3"


def test_run_postprocess_pipeline_skips_local_refine_recommit_when_realtime_commit_exists(
    tmp_path: Path, monkeypatch
) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            raise AssertionError("prefetched ASR text should skip re-transcription")

    class _Refiner:
        prompt_template = "请整理文本：{text}"

        def refine_stream(self, text: str):
            raise AssertionError("prefetched realtime commit should suppress refine local recommit")

        def refine(self, text: str) -> str:
            return "整理后的文本"

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            raise AssertionError("local recommit should be skipped")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=456.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 77},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
        prefetched_asr_text="嗯，实时预稿",
        prefetched_transcribe_latency_ms=123.0,
        prefetched_commit_info={"backend": "xdotool", "committed": True, "detail": "realtime_chunks:4"},
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["text"] == "整理后的文本"
    assert payload["commit"]["detail"] == "realtime_chunks:4"


def test_run_postprocess_pipeline_waits_before_hard_enter_for_clipboard_paste(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="测试文本")

    class _Committer:
        backend_name = "xdotool-clipboard"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="xdotool-clipboard", committed=True, detail="paste:ctrl+v")

    delays: list[float] = []

    class _EnterResult:
        committed = True
        detail = "hard_enter_sent"

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr("recordian.postprocess_pipeline.time.sleep", lambda value: delays.append(value))
    monkeypatch.setattr("recordian.postprocess_pipeline.send_hard_enter", lambda committer: _EnterResult())

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=True,
            debug_diagnostics=False,
            enable_streaming_refine=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert delays
    assert delays[0] > 0.0


def test_run_postprocess_pipeline_streams_asr_commit_when_enabled(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file_stream(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            yield "你"
            yield "好"

    class _Committer:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    # New safe contract: legacy (non-composition) backends get preview-only
    # streaming and exactly ONE final commit — no per-keystroke typing.
    assert committer.calls == ["你好"]
    assert result_events[0]["result"]["text"] == "你好"
    assert any(event.get("event") == "stream_partial" for event in state_events)


def test_empty_file_stream_falls_back_to_oneshot_commit(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file_stream(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            if False:
                yield ""
            return
            yield ""

        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="整句还在")

    class _Committer:
        backend_name = "fcitx"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="fcitx", committed=True, detail="committed")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )
    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
            enable_hotword_correction=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
        prefetched_commit_info={"backend": "fcitx", "committed": False, "detail": "realtime_complete"},
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert committer.calls == ["整句还在"]
    assert result_events[0]["result"]["asr_path"] == "oneshot"
    assert result_events[0]["result"]["commit"]["committed"] is True


def test_run_postprocess_pipeline_streams_asr_commit_with_normalized_growth(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file_stream(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            yield "Docker"
            yield "DockerDocker"

    class _Committer:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: "Docker" if text == "DockerDocker" else str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert committer.calls == ["Docker"]
    assert result_events[0]["result"]["text"] == "Docker"


def test_run_postprocess_pipeline_streams_asr_commit_uses_streaming_committer_override(
    tmp_path: Path, monkeypatch
) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file_stream(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            yield "你"
            yield "好"

    class _OriginalCommitter:
        backend_name = "xdotool-clipboard"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            raise AssertionError("original clipboard committer should not handle streaming chunks")

    class _FastCommitter:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    original_committer = _OriginalCommitter()
    fast_committer = _FastCommitter()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.resolve_streaming_committer",
        lambda committer: fast_committer,
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=original_committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert original_committer.calls == []
    # Override committer is used, but the legacy key-stream is gone: a
    # single final commit instead of per-chunk synthetic typing.
    assert original_committer.calls == []
    assert fast_committer.calls == ["你好"]
    assert result_events[0]["result"]["text"] == "你好"


def test_run_postprocess_pipeline_streams_refine_commit_when_enabled(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="嗯，原始文本")

    class _Refiner:
        prompt_template = "请整理文本：{text}"

        def refine_stream(self, text: str):
            yield "整理"
            yield "完成"

    class _Committer:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    # Refine streaming previews via state events; the commit happens
    # exactly once with the full refined text.
    assert committer.calls == ["整理完成"]
    assert result_events[0]["result"]["text"] == "整理完成"
    assert any(event.get("event") == "refine_stream_chunk" for event in state_events)


def test_run_postprocess_pipeline_streams_refine_commit_applies_postprocess_rule(tmp_path: Path, monkeypatch) -> None:
    """P2-2 fix: streaming refine finalizes through the preset's deterministic
    @postprocess cleanup (zh-stutter-lite), not just the non-streaming path."""
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="嗯，原始文本")

    class _Refiner:
        prompt_template = "请整理文本：{text}"
        last_refine_skipped = True  # stale flag from a previous utterance

        def refine_stream(self, text: str):
            yield "我"
            yield "我"
            yield "想"

    class _Committer:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    committer = _Committer()
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule="zh-stutter-lite",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    # The refine stream stuttered ("我我" → "我"); the @postprocess rule now
    # applies at streaming finalization too, and the commit sees the
    # cleaned text exactly once.
    assert committer.calls == ["我想"]
    assert result_events[0]["result"]["text"] == "我想"
    assert any(event.get("event") == "refine_stream_chunk" for event in state_events)
    # The diagnostic marker is set consistently for the streaming path too.
    assert context.refiner.last_refine_skipped is False


def test_run_postprocess_pipeline_records_remote_paste_result(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="跨电脑文本")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {
            "enabled": True,
            "attempted": True,
            "sent": True,
            "host": "192.168.5.111",
            "detail": "ok",
        },
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_remote_paste=True,
            remote_paste_host="192.168.5.111",
            remote_paste_port=24872,
            remote_paste_timeout_s=3.0,
            deskflow_log_path="",
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["commit"]["committed"] is True
    assert payload["commit"]["remote_paste"]["sent"] is True


def test_run_postprocess_pipeline_routes_to_remote_only_when_deskflow_screen_matches(
    tmp_path: Path, monkeypatch
) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)
    state_path = tmp_path / "active_screen.json"
    state_path.write_text(
        json.dumps({"screen": "remote-screen", "server_name": "server-screen", "updated_at": "2026-03-15T00:00:00Z"}),
        encoding="utf-8",
    )

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="远端专用文本")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            raise AssertionError("remote-only route should skip local commit")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {
            "enabled": True,
            "attempted": True,
            "sent": True,
            "host": "192.168.5.111",
            "detail": "ok",
            "routing_mode": "remote-only",
        },
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_remote_paste=True,
            remote_paste_host="192.168.5.111",
            remote_paste_port=24872,
            remote_paste_timeout_s=3.0,
            remote_paste_follow_deskflow_active_screen=True,
            deskflow_active_screen_path=str(state_path),
            deskflow_log_path="",
            remote_paste_screen_name="remote-screen",
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["commit"]["backend"] == "remote-paste"
    assert payload["commit"]["committed"] is True
    assert payload["commit"]["detail"] == "ok"
    assert payload["commit"]["remote_paste"]["routing_mode"] == "remote-only"


def test_run_postprocess_pipeline_applies_hotword_correction_before_commit(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        provider_name = "mock-asr"

        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="把 Githup 的 CodeX 配置看一下", detected_language="zh")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_hotword_correction=True,
            hotword_correction_edits=1,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=100.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: ["github", "Codex"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["text"] == "把 github 的 Codex 配置看一下"
    assert any(
        event.get("event") == "log" and "hotword_corrected" in str(event.get("message")) for event in state_events
    )


def test_run_postprocess_pipeline_hotword_correction_can_be_disabled(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        provider_name = "mock-asr"

        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="把 Githup 的配置看一下", detected_language="zh")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_hotword_correction=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=100.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={},
        provider=_Provider(),
        refiner=None,
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="none",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: ["github"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    payload = result_events[0]["result"]
    assert payload["text"] == "把 Githup 的配置看一下"


def test_run_refinement_skips_llm_for_long_text() -> None:
    from recordian.postprocess_pipeline import _run_refinement

    refine_calls: list[str] = []

    class _Refiner:
        prompt_template = None

        def refine(self, text: str) -> str:  # noqa: ANN001
            refine_calls.append(str(text))
            raise AssertionError("long text should never reach the LLM refiner")

    state_events: list[dict[str, object]] = []
    args = argparse.Namespace(
        refine_max_len_llm=50,
        enable_streaming_refine=False,
        debug_diagnostics=False,
        config_path="",
    )
    long_text = "要要要把这个功能做出来并且测试通过，然后我们就发布上线。然后然后我们再复查一遍。" * 5
    assert len(long_text) > 50

    refiner = _Refiner()
    text, latency_ms = _run_refinement(
        args=args,
        refiner=refiner,
        text=long_text,
        effective_hotwords=[],
        refine_postprocess_rule="zh-stutter-lite",
        on_state=state_events.append,
    )

    assert refine_calls == []
    assert latency_ms == 0.0
    assert refiner.last_refine_skipped is True
    assert "要把这个功能做出来" in text
    assert len(text) < len(long_text)
    assert any("refine_skip_long_text" in str(event.get("message", "")) for event in state_events)


def test_run_refinement_still_refines_short_text_below_threshold() -> None:
    from recordian.postprocess_pipeline import _run_refinement

    refine_calls: list[str] = []

    class _Refiner:
        prompt_template = None

        def refine(self, text: str) -> str:  # noqa: ANN001
            refine_calls.append(str(text))
            return "整理后的短文"

    state_events: list[dict[str, object]] = []
    args = argparse.Namespace(
        refine_max_len_llm=800,
        enable_streaming_refine=False,
        debug_diagnostics=False,
        config_path="",
    )
    short_text = "这个这个方案要测试通过"
    assert len(short_text) <= 800

    refiner = _Refiner()
    text, latency_ms = _run_refinement(
        args=args,
        refiner=refiner,
        text=short_text,
        effective_hotwords=[],
        refine_postprocess_rule="none",
        on_state=state_events.append,
    )

    assert refine_calls == [short_text]
    assert refiner.last_refine_skipped is False
    assert text == "整理后的短文"
    assert latency_ms >= 0.0


def test_should_skip_llm_refine_respects_threshold_and_off_value() -> None:
    from recordian.postprocess_pipeline import _should_skip_llm_refine

    args = argparse.Namespace(refine_max_len_llm=800)
    assert _should_skip_llm_refine(args, "短") is False
    assert _should_skip_llm_refine(args, "长" * 800) is False
    assert _should_skip_llm_refine(args, "长" * 801) is True

    off_args = argparse.Namespace(refine_max_len_llm=0)
    assert _should_skip_llm_refine(off_args, "长" * 5000) is False


def test_run_postprocess_pipeline_skips_llm_and_commits_cleaned_long_text(tmp_path: Path, monkeypatch) -> None:
    audio_path, state_events, result_events, error_events = _base_context(tmp_path)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            raw = "这个这个方案没问题，然后然后我们按这个执行，确保确保流程顺畅。" * 8
            return SimpleNamespace(text=raw, detected_language="zh")

    refine_calls: list[str] = []

    class _Refiner:
        prompt_template = None

        def refine(self, text: str) -> str:  # noqa: ANN001
            refine_calls.append(str(text))
            raise AssertionError("long text should skip LLM refine in the full pipeline")

    class _Committer:
        backend_name = "stdout"
        target_window_id = None

        def commit(self, text: str) -> SimpleNamespace:
            return SimpleNamespace(backend="stdout", committed=True, detail=f"committed:{text}")

    monkeypatch.setattr(
        "recordian.postprocess_pipeline.wav_mono_rms",
        lambda path: 0.2,
    )
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            config_path="",
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=False,
            enable_remote_paste=False,
            refine_max_len_llm=50,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=100.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={},
        provider=_Provider(),
        refiner=_Refiner(),
        committer=_Committer(),
        auto_lexicon=None,
        refine_postprocess_rule="zh-stutter-lite",
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: [],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert refine_calls == []
    payload = result_events[0]["result"]
    assert payload["text"]
    assert payload["refine_latency_ms"] == 0.0
    assert payload["commit"]["committed"] is True
    assert "确保流程顺畅" in payload["text"]
    assert "按这个执行" in payload["text"]
    assert len(payload["text"]) < 8 * len("这个这个方案没问题，然后然后我们按这个执行，确保确保流程顺畅。")
    assert any("refine_skip_long_text" in str(event.get("message", "")) for event in state_events)


# ---------------------------------------------------------------------------
# Refine triage: short + clean skips the LLM; anything else refines
# ---------------------------------------------------------------------------


def _triage_args() -> argparse.Namespace:
    return argparse.Namespace(
        refine_max_len_llm=0,
        enable_streaming_refine=False,
        debug_diagnostics=False,
        config_path="",
    )


class _RaisingRefiner:
    prompt_template = None

    def refine(self, text: str) -> str:  # noqa: ANN001
        raise AssertionError("triaged text should never reach the LLM refiner")


def test_count_dictation_fillers_only_counts_clear_patterns() -> None:
    from recordian.postprocess_pipeline import _count_dictation_fillers

    assert _count_dictation_fillers("把这个文件打开") == 0  # demonstrative, not filler
    assert _count_dictation_fillers("今天天气不错啊") == 0  # trailing particle, conservative
    assert _count_dictation_fillers("我们就是明天出发") == 0  # 就是 as emphasis, no pause
    assert _count_dictation_fillers("嗯，把这个文件打开") >= 1  # standalone hesitation
    assert _count_dictation_fillers("呃我想一下") >= 1  # clause-initial hesitation
    assert _count_dictation_fillers("这个这个方案要测试") >= 1  # word stutter
    assert _count_dictation_fillers("那个，我想想") >= 1  # filler word before a pause
    assert _count_dictation_fillers("嗯嗯，好的") >= 1  # stuttered filler sound


def test_run_refinement_triages_short_clean_text() -> None:
    from recordian.postprocess_pipeline import _run_refinement

    state_events: list[dict[str, object]] = []
    refiner = _RaisingRefiner()
    text, latency_ms = _run_refinement(
        args=_triage_args(),
        refiner=refiner,
        text="把配置文件打开看一下",
        effective_hotwords=[],
        refine_postprocess_rule="none",
        on_state=state_events.append,
    )
    assert text == "把配置文件打开看一下"
    assert latency_ms == 0.0
    assert refiner.last_refine_skipped is True
    assert any(event.get("event") == "refine_triaged_skip" for event in state_events)


def test_run_refinement_still_refines_short_text_with_fillers() -> None:
    from recordian.postprocess_pipeline import _run_refinement

    calls: list[str] = []

    class _Refiner:
        prompt_template = None

        def refine(self, text: str) -> str:  # noqa: ANN001
            calls.append(str(text))
            return "把文件打开"

    state_events: list[dict[str, object]] = []
    refiner = _Refiner()
    text, _ = _run_refinement(
        args=_triage_args(),
        refiner=refiner,
        text="嗯，把那个文件打开",
        effective_hotwords=[],
        refine_postprocess_rule="none",
        on_state=state_events.append,
    )
    assert calls == ["嗯，把那个文件打开"]
    assert text == "把文件打开"
    assert refiner.last_refine_skipped is False
    assert not any(event.get("event") == "refine_triaged_skip" for event in state_events)


def test_run_refinement_still_refines_long_clean_text() -> None:
    from recordian.postprocess_pipeline import _run_refinement

    calls: list[str] = []

    class _Refiner:
        prompt_template = None

        def refine(self, text: str) -> str:  # noqa: ANN001
            calls.append(str(text))
            return "整理后的长文"

    long_clean = "请把昨天会议里确认的三个接口参数和负责人名单一起整理成一份文档发给我确认后再同步给项目组全体成员"
    assert len(long_clean) >= 40
    refiner = _Refiner()
    text, _ = _run_refinement(
        args=_triage_args(),
        refiner=refiner,
        text=long_clean,
        effective_hotwords=[],
        refine_postprocess_rule="none",
        on_state=lambda event: None,
    )
    assert calls == [long_clean]
    assert text == "整理后的长文"
    assert refiner.last_refine_skipped is False


def test_refine_triage_only_applies_to_cleanup_presets() -> None:
    from recordian.postprocess_pipeline import _refine_triage_skips, _run_refinement

    short_clean = "把配置文件打开看一下"
    for cleanup_preset in ("", "default", "intent", "Default", "INTENT"):
        assert _refine_triage_skips(short_clean, preset_name=cleanup_preset) is True

    non_cleanup_presets = (
        "English",
        "Japanese",
        "Korean",
        "Arabic",
        "Indonesian",
        "Uyghur",
        "formal",
        "summary",
        "meeting",
        "technical",
        "code-comment",
        "Extended",
        "__custom__",
    )
    for preset in non_cleanup_presets:
        assert _refine_triage_skips(short_clean, preset_name=preset) is False

    class _PresetRefiner:
        prompt_template = "preset prompt: {text}"

        def __init__(self, preset: str) -> None:
            self.preset = preset
            self.calls: list[str] = []

        def refine(self, text: str) -> str:  # noqa: ANN001
            self.calls.append(str(text))
            return f"[{self.preset}] {text}"

    for preset in (
        "English",
        "Japanese",
        "formal",
        "summary",
        "meeting",
        "technical",
        "code-comment",
        "Extended",
    ):
        args = _triage_args()
        args.refine_preset = preset
        refiner = _PresetRefiner(preset)
        text, _ = _run_refinement(
            args=args,
            refiner=refiner,
            text=short_clean,
            effective_hotwords=[],
            refine_postprocess_rule="none",
            on_state=lambda event: None,
        )
        assert refiner.calls == [short_clean]
        assert text == f"[{preset}] {short_clean}"
        assert refiner.last_refine_skipped is False

    # Explicit custom prompt (--refine-prompt) must never be skipped by triage either.
    custom_calls: list[str] = []

    class _CustomPromptRefiner:
        prompt_template = "Translate to English: {text}"

        def refine(self, text: str) -> str:  # noqa: ANN001
            custom_calls.append(str(text))
            return "Open the config file"

    custom_args = _triage_args()
    custom_args.refine_preset = "intent"
    custom_args.refine_prompt = "Translate to English: {text}"
    custom_refiner = _CustomPromptRefiner()
    custom_out, _ = _run_refinement(
        args=custom_args,
        refiner=custom_refiner,
        text=short_clean,
        effective_hotwords=[],
        refine_postprocess_rule="none",
        on_state=lambda event: None,
    )
    assert custom_calls == [short_clean]
    assert custom_out == "Open the config file"
    assert custom_refiner.last_refine_skipped is False


def test_run_refinement_round_trip_hot_switch_with_cloned_args(tmp_path: Path) -> None:
    from recordian.postprocess_pipeline import _extract_refine_postprocess_rule, _run_refinement
    from recordian.preset_manager import PresetManager
    from recordian.providers.base_text_refiner import BaseTextRefiner

    config_path = tmp_path / "hotkey.json"
    config_path.write_text(json.dumps({"refine_preset": "intent"}), encoding="utf-8")

    raw_intent = PresetManager().load_preset("intent")
    startup_rule, cleaned_intent = _extract_refine_postprocess_rule(raw_intent)
    assert startup_rule == "zh-stutter-lite"

    class _TrackingRefiner(BaseTextRefiner):
        def __init__(self) -> None:
            super().__init__(prompt_template=cleaned_intent)
            self.active_preset = "intent"
            self.postprocess_rule = startup_rule
            self.seen_prompts: list[str] = []
            self.update_calls: list[str] = []
            self.next_output = "OK"

        @property
        def provider_name(self) -> str:
            return "tracking"

        def update_preset(self, preset_name: str) -> bool:
            self.update_calls.append(preset_name)
            return super().update_preset(preset_name)

        def refine(self, text: str) -> str:
            self.seen_prompts.append(str(self.prompt_template or ""))
            return self.next_output

    startup_args = argparse.Namespace(
        refine_preset="intent",
        config_path=str(config_path),
        refine_max_len_llm=0,
        enable_streaming_refine=False,
        debug_diagnostics=False,
    )
    refiner = _TrackingRefiner()

    # Turn 1: still on startup preset ("intent"), long filler text triggers LLM.
    events_1: list[dict[str, object]] = []
    clone_1 = argparse.Namespace(**vars(startup_args))
    refiner.next_output = "请帮我确认这个配置。"
    long_text = "嗯我就是想让你帮我看一下当前这个目录里面的几个配置文件有没有什么明显的语法错误或者遗漏项。"
    out_1, _ = _run_refinement(
        args=clone_1,
        refiner=refiner,
        text=long_text,
        effective_hotwords=["本体论", "Recordian"],
        refine_postprocess_rule=startup_rule,
        on_state=events_1.append,
    )
    assert out_1 == "请帮我确认这个配置。"
    assert refiner.update_calls == []
    assert clone_1.refine_preset == "intent"
    assert "<待整理口述>" in refiner.seen_prompts[-1]

    # Switch tray config to English; next turn clones startup_args (still "intent").
    config_path.write_text(json.dumps({"refine_preset": "English"}), encoding="utf-8")
    events_2: list[dict[str, object]] = []
    clone_2 = argparse.Namespace(**vars(startup_args))
    # Phrase triggers English translation + tests CJK vs ASCII hotword filtering + zh-stutter-lite bypass.
    refiner.next_output = "A check on Recordian ontology and CFLNX config."
    out_2, _ = _run_refinement(
        args=clone_2,
        refiner=refiner,
        text="检查一下 Recordian 的本体论和 CFLNX 配置",
        effective_hotwords=["本体论", "北冥引擎", "Recordian", "CFLNX"],
        refine_postprocess_rule=startup_rule,
        on_state=events_2.append,
    )
    assert out_2 == "A check on Recordian ontology and CFLNX config."
    assert refiner.last_refine_skipped is False
    assert refiner.update_calls == ["English"]
    assert refiner.active_preset == "English"
    assert refiner.postprocess_rule == "none"
    assert clone_2.refine_preset == "English"
    prompt_2 = refiner.seen_prompts[-1]
    assert "<待翻译口述>" in prompt_2
    assert "@postprocess:" not in prompt_2
    assert "Recordian" in prompt_2
    assert "CFLNX" in prompt_2
    assert "本体论" not in prompt_2
    assert "北冥引擎" not in prompt_2
    assert any("已切换到 English preset" in str(e.get("message", "")) for e in events_2)

    # Turn 3: still English, freshly cloned startup_args -> no redundant update_preset call.
    clone_3 = argparse.Namespace(**vars(startup_args))
    refiner.next_output = "Open config."
    out_3, _ = _run_refinement(
        args=clone_3,
        refiner=refiner,
        text="打开配置",
        effective_hotwords=[],
        refine_postprocess_rule=startup_rule,
        on_state=lambda event: None,
    )
    assert out_3 == "Open config."
    assert refiner.update_calls == ["English"]
    assert clone_3.refine_preset == "English"

    # Turn 4: switch back to startup preset ("intent") while clone_4 starts with "intent"!
    config_path.write_text(json.dumps({"refine_preset": "intent"}), encoding="utf-8")
    events_4: list[dict[str, object]] = []
    clone_4 = argparse.Namespace(**vars(startup_args))
    refiner.next_output = "今天不要翻译成英文，保持中文输出，谢谢配合。"
    out_4, _ = _run_refinement(
        args=clone_4,
        refiner=refiner,
        text="嗯今天就是说不要翻译成英文，然后保持中文输出，谢谢配合，我们再核对一遍所有参数。",
        effective_hotwords=[],
        refine_postprocess_rule=startup_rule,
        on_state=events_4.append,
    )
    assert out_4 == "今天不要翻译成英文，保持中文输出，谢谢配合。"
    assert refiner.update_calls == ["English", "intent"]
    assert refiner.active_preset == "intent"
    assert refiner.postprocess_rule == "zh-stutter-lite"
    assert clone_4.refine_preset == "intent"
    assert "@postprocess:" not in (refiner.prompt_template or "")
    assert "<待整理口述>" in refiner.seen_prompts[-1]
    assert "<待翻译口述>" not in refiner.seen_prompts[-1]
    assert any("已切换到 intent preset" in str(e.get("message", "")) for e in events_4)


def test_streaming_commit_does_not_triage_skip_after_hot_switch_to_english(tmp_path: Path, monkeypatch) -> None:
    from recordian.postprocess_pipeline import _extract_refine_postprocess_rule
    from recordian.preset_manager import PresetManager
    from recordian.providers.base_text_refiner import BaseTextRefiner

    audio_path, state_events, result_events, error_events = _base_context(tmp_path)
    config_path = tmp_path / "hotkey.json"
    config_path.write_text(json.dumps({"refine_preset": "English"}), encoding="utf-8")

    raw_intent = PresetManager().load_preset("intent")
    startup_rule, cleaned_intent = _extract_refine_postprocess_rule(raw_intent)

    class _Provider:
        def transcribe_file(self, audio_path: Path, hotwords: list[str]):  # noqa: ANN001
            return SimpleNamespace(text="把配置文件打开看一下")

    class _StreamRefiner(BaseTextRefiner):
        def __init__(self) -> None:
            super().__init__(prompt_template=cleaned_intent)
            self.active_preset = "intent"
            self.postprocess_rule = startup_rule

        @property
        def provider_name(self) -> str:
            return "stream-mock"

        def refine(self, text: str) -> str:
            return "Open the config file"

        def refine_stream(self, text: str):
            yield "Open "
            yield "the config file"

    class _Committer:
        backend_name = "xdotool"
        target_window_id = None

        def __init__(self) -> None:
            self.calls: list[str] = []

        def commit(self, text: str) -> SimpleNamespace:
            self.calls.append(text)
            return SimpleNamespace(backend="xdotool", committed=True, detail=f"typed:{text}")

    committer = _Committer()
    refiner = _StreamRefiner()
    monkeypatch.setattr("recordian.postprocess_pipeline.wav_mono_rms", lambda path: 0.2)
    monkeypatch.setattr(
        "recordian.postprocess_pipeline.send_remote_paste_from_args",
        lambda args, text, *, log=None: {"enabled": False},
    )

    context = PostprocessPipelineContext(
        args=argparse.Namespace(
            refine_preset="intent",
            config_path=str(config_path),
            auto_hard_enter=False,
            debug_diagnostics=False,
            enable_streaming_refine=False,
            enable_streaming_commit=True,
            enable_remote_paste=False,
        ),
        audio_path=audio_path,
        record_backend="ffmpeg-pulse",
        record_latency_ms=111.0,
        owner_filter_enabled=False,
        owner_seen=False,
        owner_last_score=-1.0,
        state={"target_window_id": 88},
        provider=_Provider(),
        refiner=refiner,
        committer=committer,
        auto_lexicon=None,
        refine_postprocess_rule=startup_rule,
        normalize_final_text=lambda text: str(text).strip(),
        resolve_hotwords=lambda: ["本体论", "Recordian"],
        on_state=state_events.append,
        on_result=result_events.append,
        on_error=error_events.append,
    )

    run_postprocess_pipeline(context)

    assert not error_events
    assert committer.calls == ["Open the config file"]
    assert result_events[0]["result"]["text"] == "Open the config file"
    assert refiner.active_preset == "English"
    assert refiner.postprocess_rule == "none"
    assert context.args.refine_preset == "English"
    assert any(event.get("event") == "refine_stream_chunk" for event in state_events)
    assert not any(event.get("event") == "refine_triaged_skip" for event in state_events)
