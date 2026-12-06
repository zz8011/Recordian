from __future__ import annotations

import array
import base64
import json
import math
import queue
import struct
import wave
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from recordian.hotword_corrector import _active_asr_endpoint
from recordian.linux_dictate import create_provider
from recordian.providers import OpenAIRealtimeASRProvider, provider_supports_realtime
from recordian.providers.openai_realtime_asr import (
    OpenAIRealtimeProtocolError,
    StreamingPCM16Resampler,
    resolve_openai_realtime_url,
    sanitize_ws_url,
)
from recordian.recommended_profile import openai_realtime_endpoint_problem, provider_endpoint_problem
from recordian.runtime_config import normalize_runtime_config
from recordian.settings_draft import SettingsDraft
from recordian.tray_diagnostics import collect_runtime_diagnostics


class _FakeWebSocket:
    def __init__(self, script=None, *, auto_respond: bool = True) -> None:
        self.script = list(script or [])
        self.auto_respond = auto_respond
        self.sent: list[dict[str, object]] = []
        self.incoming: queue.Queue[str | Exception] = queue.Queue()
        self.closed = False
        self.timeout: float | None = None
        if auto_respond and not self.script:
            self.incoming.put(
                json.dumps(
                    {
                        "type": "session.created",
                        "session": {"type": "transcription"},
                    }
                )
            )
        else:
            for item in self.script:
                self.incoming.put(item)

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        if not self.auto_respond:
            return
        mtype = msg.get("type")
        if mtype == "session.update":
            self.incoming.put(json.dumps({"type": "session.updated", "session": msg.get("session", {})}))
        elif mtype == "input_audio_buffer.commit":
            self.incoming.put(json.dumps({"type": "input_audio_buffer.committed", "item_id": "item_1"}))
            self.incoming.put(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "item_id": "item_1",
                        "delta": "你好",
                    }
                )
            )
            self.incoming.put(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "item_id": "item_1",
                        "delta": "世界",
                    }
                )
            )
            self.incoming.put(
                json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "item_1",
                        "transcript": "你好世界",
                        "language": "zh",
                    }
                )
            )

    def recv(self) -> str:
        item = self.incoming.get(timeout=self.timeout if self.timeout else 5.0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True
        self.incoming.put("")


class _FakeWsModule:
    def __init__(self, ws: _FakeWebSocket) -> None:
        self.ws = ws
        self.calls: list[tuple[str, dict[str, object]]] = []

    def create_connection(self, url: str, **kwargs: object) -> _FakeWebSocket:
        self.calls.append((url, dict(kwargs)))
        return self.ws


def _write_pcm16_wav(path: Path, samples: list[int], *, rate: int = 16000, channels: int = 1) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(array.array("h", samples).tobytes())


def test_resampler_16k_to_24k_chunk_continuity_and_exact_sample_count() -> None:
    floats = [math.sin(2.0 * math.pi * 440.0 * i / 16000.0) * 0.5 for i in range(400)]
    raw = struct.pack(f"<{len(floats)}f", *floats)

    single = StreamingPCM16Resampler(16000, 24000, channels=1)
    whole_out = single.push_f32le(raw) + single.flush()
    assert len(whole_out) == 600 * 2  # 400 * 24000 / 16000

    # Arbitrary odd-byte chunk splits (including splitting mid-f32le sample!)
    chunked = StreamingPCM16Resampler(16000, 24000, channels=1)
    parts: list[bytes] = []
    pos = 0
    for step in (7, 13, 31, 101, 255, len(raw)):
        end = min(len(raw), pos + step)
        parts.append(chunked.push_f32le(raw[pos:end]))
        pos = end
        if pos >= len(raw):
            break
    parts.append(chunked.flush())
    assert b"".join(parts) == whole_out


def test_resampler_fast_path_stereo_downmix_and_nan_clamping() -> None:
    # 24k -> 24k fast path with stereo downmix and NaN/Inf/out-of-range clamping
    r = StreamingPCM16Resampler(24000, 24000, channels=2)
    raw = struct.pack(
        "<6f",
        0.5,
        -0.5,  # avg 0.0
        2.0,
        2.0,  # clamped to +1.0 each -> 32767
        float("nan"),
        -2.0,  # 0.0 + (-1.0) -> -0.5 -> -16384
    )
    out = array.array("h")
    out.frombytes(r.push_f32le(raw) + r.flush())
    assert list(out) == [0, 32767, -16384]


def test_resolve_openai_realtime_url_and_sanitization() -> None:
    assert (
        resolve_openai_realtime_url("ws://192.168.5.111:42100", model_name="qwen3-asr-1.7b")
        == "ws://192.168.5.111:42100/v1/realtime?intent=transcription&model=qwen3-asr-1.7b"
    )
    assert (
        resolve_openai_realtime_url(
            "wss://user:secret@asr.example:8443/upstream/qwen3-asr/v1/realtime?intent=transcription",
            model_name="qwen3-asr-1.7b",
        )
        == "wss://user:secret@asr.example:8443/upstream/qwen3-asr/v1/realtime?intent=transcription&model=qwen3-asr-1.7b"
    )
    assert (
        sanitize_ws_url("wss://user:secret@asr.example:8443/v1/realtime?intent=transcription")
        == "wss://asr.example:8443/v1/realtime"
    )
    with pytest.raises(ValueError, match="ws"):
        resolve_openai_realtime_url("http://192.168.5.111:42100")
    with pytest.raises(ValueError, match="host"):
        resolve_openai_realtime_url("ws:///v1/realtime")


def test_openai_realtime_session_streaming_handshake_and_completion() -> None:
    ws = _FakeWebSocket()
    ws_mod = _FakeWsModule(ws)
    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100/v1/realtime",
        api_key="tok-secret",
        model_name="qwen3-asr-1.7b",
        language="auto",
        context="Recordian",
        ws_module=ws_mod,
    )
    assert provider.provider_name == "openai-realtime"
    assert provider_supports_realtime(provider) is True

    session = provider.start_realtime_session(hotwords=["OpenClaw"])
    assert ws_mod.calls[0][1]["header"] == ["Authorization: Bearer tok-secret"]

    # language="auto" omitted; Chinese -> "zh" checked separately below
    upd = ws.sent[0]
    assert upd["type"] == "session.update"
    tr_cfg = upd["session"]["audio"]["input"]["transcription"]  # type: ignore[index]
    assert tr_cfg["model"] == "qwen3-asr-1.7b"
    assert "language" not in tr_cfg
    assert "Recordian" in tr_cfg["prompt"]
    assert "OpenClaw" in tr_cfg["prompt"]

    # Push 0.1s 16k f32le -> resampled to 2400 pcm16 samples (4800 bytes)
    chunk_f32 = struct.pack("<1600f", *([0.1] * 1600))
    session.push_audio(chunk_f32)
    result = session.finish()

    assert result.text == "你好世界"
    assert result.detected_language == "zh"
    assert result.metadata["protocol"] == "openai-realtime"
    assert result.metadata["audio_bytes_24k"] == 4800

    appends = [m for m in ws.sent if m.get("type") == "input_audio_buffer.append"]
    assert len(appends) >= 1
    decoded = b"".join(base64.b64decode(m["audio"]) for m in appends)  # type: ignore[arg-type]
    assert len(decoded) == 4800
    assert ws.sent[-1]["type"] == "input_audio_buffer.commit"


def test_openai_realtime_session_maps_chinese_language_and_handles_empty_audio() -> None:
    ws = _FakeWebSocket()
    ws_mod = _FakeWsModule(ws)
    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100",
        language="Chinese",
        model_name="qwen3-asr-1.7b",
        ws_module=ws_mod,
    )
    session = provider.start_realtime_session(hotwords=[])
    assert ws.sent[0]["session"]["audio"]["input"]["transcription"]["language"] == "zh"  # type: ignore[index]
    # No audio pushed -> must close cleanly without sending input_audio_buffer.commit
    res = session.finish()
    assert res.text == ""
    assert not any(m.get("type") == "input_audio_buffer.commit" for m in ws.sent)
    assert ws.closed is True


def test_openai_realtime_session_fails_closed_on_server_error_or_eof() -> None:
    class _ErrorWs(_FakeWebSocket):
        def send(self, raw: str) -> None:
            msg = json.loads(raw)
            self.sent.append(msg)
            if msg.get("type") == "session.update":
                self.incoming.put(json.dumps({"type": "session.updated", "session": {}}))
            elif msg.get("type") == "input_audio_buffer.commit":
                self.incoming.put(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.delta",
                            "delta": "partial",
                        }
                    )
                )
                self.incoming.put(
                    json.dumps(
                        {
                            "type": "conversation.item.input_audio_transcription.failed",
                            "error": {"message": "decoder crashed"},
                        }
                    )
                )

    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100",
        ws_module=_FakeWsModule(_ErrorWs()),
    )
    sess = provider.start_realtime_session(hotwords=[])
    sess.push_audio(struct.pack("<1600f", *([0.05] * 1600)))
    with pytest.raises(OpenAIRealtimeProtocolError, match="decoder crashed"):
        sess.finish()

    # EOF before .completed after commit must fail closed instead of returning partial
    class _EofWs(_FakeWebSocket):
        def send(self, raw: str) -> None:
            msg = json.loads(raw)
            self.sent.append(msg)
            if msg.get("type") == "session.update":
                self.incoming.put(json.dumps({"type": "session.updated", "session": {}}))
            elif msg.get("type") == "input_audio_buffer.commit":
                self.incoming.put(
                    json.dumps({"type": "conversation.item.input_audio_transcription.delta", "delta": "partial"})
                )
                self.incoming.put("")

    provider2 = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100",
        ws_module=_FakeWsModule(_EofWs()),
    )
    sess2 = provider2.start_realtime_session(hotwords=[])
    sess2.push_audio(struct.pack("<1600f", *([0.05] * 1600)))
    with pytest.raises(OpenAIRealtimeProtocolError, match="without completed transcript"):
        sess2.finish()


def test_openai_realtime_transcribe_file_and_cancel_idempotency(tmp_path: Path) -> None:
    wav_path = tmp_path / "sample.wav"
    _write_pcm16_wav(wav_path, [1000, -1000] * 1600, rate=16000)

    ws = _FakeWebSocket()
    provider = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100",
        model_name="qwen3-asr-1.7b",
        ws_module=_FakeWsModule(ws),
    )
    res = provider.transcribe_file(wav_path, hotwords=["Recordian"])
    assert res.text == "你好世界"

    ws2 = _FakeWebSocket()
    provider2 = OpenAIRealtimeASRProvider(
        endpoint="ws://192.168.5.111:42100",
        ws_module=_FakeWsModule(ws2),
    )
    sess2 = provider2.start_realtime_session(hotwords=[])
    sess2.cancel()
    sess2.cancel()
    assert ws2.closed is True


def test_openai_realtime_config_factory_validation_privacy_and_diagnostics(tmp_path: Path) -> None:
    norm = normalize_runtime_config({"asr_provider": "openai-realtime"}, include_sound_defaults=False)
    assert norm["asr_provider"] == "openai-realtime"

    assert (
        openai_realtime_endpoint_problem("ws://192.168.5.111:42100/v1/realtime?intent=transcription&model=qwen3-asr-1.7b")
        is None
    )
    assert provider_endpoint_problem("openai-realtime", "http://192.168.5.111:42100", "") is not None

    defaults = {
        "asr_provider": "qwen-asr",
        "asr_realtime_endpoint": "",
        "qwen_model": "",
        "hotkey": "<ctrl_r>",
    }
    draft = SettingsDraft(
        {
            "asr_provider": "openai-realtime",
            "asr_realtime_endpoint": "ws://192.168.5.111:42100/v1/realtime",
            "qwen_model": "qwen3-asr-1.7b",
            "hotkey": "<ctrl_r>",
        },
        defaults,
    )
    assert draft.errors() == {}

    bad_draft = SettingsDraft(
        {
            "asr_provider": "openai-realtime",
            "asr_realtime_endpoint": "http://192.168.5.111:42100",
            "qwen_model": "",
            "hotkey": "<ctrl_r>",
        },
        defaults,
    )
    errs = bad_draft.errors()
    assert "asr_realtime_endpoint" in errs
    assert "qwen_model" in errs

    ns = Namespace(
        asr_provider="openai-realtime",
        asr_realtime_endpoint="ws://192.168.5.111:42100/v1/realtime",
        asr_api_key="",
        qwen_model="qwen3-asr-1.7b",
        qwen_language="auto",
        asr_timeout_s=30.0,
        asr_context="",
        asr_context_preset="",
        sample_rate=16000,
        channels=1,
        hotword=[],
        hotword_replacement=[],
    )
    provider = create_provider(ns)
    assert isinstance(provider, OpenAIRealtimeASRProvider)
    assert _active_asr_endpoint(SimpleNamespace(asr_provider="openai-realtime", asr_realtime_endpoint="ws://192.168.5.111:42100")) == (
        "openai-realtime",
        "ws://192.168.5.111:42100",
    )

    cfg_path = tmp_path / "hotkey.json"
    cfg_path.write_text("{}", encoding="utf-8")
    rows = collect_runtime_diagnostics(
        {
            "asr_provider": "openai-realtime",
            "asr_realtime_endpoint": "ws://user:secret@192.168.5.111:42100/v1/realtime?token=abc",
            "qwen_model": "qwen3-asr-1.7b",
        },
        config_path=cfg_path,
        backend_running=True,
        backend_pid=1234,
    )
    labels = {r["label"]: r for r in rows}
    assert labels["ASR 提供方"]["detail"] == "openai-realtime"
    assert labels["Realtime 地址"]["detail"] == "ws://192.168.5.111:42100/v1/realtime"
    assert labels["ASR 模型"]["detail"] == "qwen3-asr-1.7b"
